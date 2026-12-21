"""iOS 12.5.8 SSH ramdisk 会话：引导 + iproxy + SSH + 挂卷 + tar 落盘。

移植自 boot_ramdisk.sh / install_ios13.sh / run_rootfs_stream.sh / apfs_setrole.py 的 SSH 语义。

关键约束（全部踩过坑，务必保留）：
  - 端口 2222→22（iproxy）。密码 alpine。
  - 挂载点：s1→/mnt1(只读)、s4→/mnt6、s5→/mnt7。
  - **绝不挂载 s2（iOS12 加密 Data）**：ramdisk 下连只读挂载都会卡死并锁住整个容器，
    之后对 rdisk0s1 的写入全部 Resource busy，只能重启。
  - ramdisk 根只读，无 /tmp、ps、df、shasum、dirname；chown 不在 PATH（用 /usr/sbin/chown）。
  - 远端 tar 后面绝不接 | head：SIGPIPE 会把 tar 中途杀掉，导致 rootfs 不完整。
  - 设备端解包一律 tar --numeric-owner，否则属主会变成 501:20。
"""
import hashlib
import os
import plistlib
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

from . import decmpfs, log
from .tarutil import normalize_args, owner_args
from .tools import run, wait_mode
from .usbmux import LegacyUsbMuxd

SEP_FIRMWARE = "/mnt1/usr/standalone/firmware/sep-firmware.img4"
PREBOOT_MOUNT = "/mnt8"                          # 原机 Preboot 只读挂载点，同 donors._read_preboot
# 没有绑定系统时暂存 SEP 固件的 ramdisk 内存盘挂载点（依次找第一个存在且空闲的）；
# /mnt1、/mnt5–9 由安装、卷识别、Preboot、Hardware 占用，/mnt4 也是 llb 工具内存盘的位置
SEP_RAM_MOUNTS = ("/mnt3", "/mnt4", "/mnt2")

# ramdisk 上没有 logd / syslogd。SSHRD 的 restored_external 每来一个 SSH 连接就起一次 "/usr/local/bin/dropbear -i"
# （写死在它的二进制里），dropbear 默认走 syslog：libsystem 依次查 com.apple.system.logger 与 com.apple.logd，
# 查不到，launchd 就在控制台（-v）为每次查找打一行
#   "failed lookup: name = com.apple.logd, flags = 0x9, requestor = dropbear[pid], error = 3: No such process"，
# 安装、修补阶段每秒都有新连接，刷满屏幕。生成 ramdisk 时把这个路径换成包装脚本：真身改名，脚本带 -E
# （日志写 stderr，不再调 syslog，也就不查这两个服务），stderr 丢进 /dev/null（-i 模式下 stdin/stdout 是连接本身，
# 日志不能混进去；会话里命令的 stderr 走 dropbear 自己建的管道，不受影响）。快速通道的 dropbear 也走这个路径。
# 代价：dropbear 自己的报错（主机密钥读不了、参数不对之类的 fatal）也一起丢了。所以：
#   - 只有确认二进制支持 -E（帮助文字里有 DROPBEAR_E_MARK）才换包装；不支持就不换，ramdisk 照旧可用（只是刷屏）；
#   - 包装里先确认真身可执行才带 -E、吞 stderr；不可执行时退回不带 -E、不重定向的 exec，让报错照常可见；
#   - 要排查 SSH 连不上时，生成 ramdisk 前设 REFRACT_RAMDISK_QUIET=0（见 ramdisk_quiet()）：不换包装、
#     快速通道也不加 -E，dropbear 的日志照旧走 syslog（控制台会刷 failed lookup，但报错不会丢）。
DROPBEAR_PATH = "usr/local/bin/dropbear"
DROPBEAR_REAL = "usr/local/bin/dropbear.refract"
DROPBEAR_E_MARK = "Log to stderr"                        # dropbear 用法说明里 -E 那一行（svr-runopts.c）
DROPBEAR_WRAPPER = ("#!/bin/sh",
                    "# Refract: dropbear -E, stderr -> /dev/null (REFRACT_RAMDISK_QUIET=0 disables at build)",
                    f'[ -x /{DROPBEAR_REAL} ] && exec /{DROPBEAR_REAL} -E "$@" 2>/dev/null',
                    f'exec /{DROPBEAR_REAL} "$@"')
QUIET_DROPBEAR_STAMP = "refract-quiet-dropbear"          # sshrd.sh 换成功后写进 sshramdisk/（随镜像搬到设备目录）
# 只改 ssh.tar 这一支（Apple TV / T2 的 atvssh、t2ssh 不动）；Darwin 用 hdiutil 挂载后 gtar 解包，Linux 用 hfsplus
SSHRD_UNTAR_DARWIN = re.compile(r'^([ \t]*)"\$oscheck"/gtar -x --no-overwrite-dir -f sshtars/ssh\.tar\.gz -C /tmp/SSHRD/[ \t]*$',
                                re.M)
SSHRD_UNTAR_LINUX = re.compile(r'^([ \t]*)"\$oscheck"/hfsplus work/ramdisk\.dmg untar sshtars/ssh\.tar > /dev/null[ \t]*$',
                               re.M)


def ramdisk_quiet():
    """生成 ramdisk 时要不要换 dropbear 包装（默认要）。REFRACT_RAMDISK_QUIET=0 关掉：排查 SSH 问题时用，
    dropbear 的报错照旧进 syslog / 控制台，不被 -E 加 /dev/null 吞掉。"""
    return os.environ.get("REFRACT_RAMDISK_QUIET", "1").strip().lower() not in ("0", "false", "no", "off")


def quiet_dropbear(script):
    """在 sshrd.sh 解包 ssh.tar 之后插入"换 dropbear 包装脚本"的步骤。返回 (新脚本, 插入了几处)。

    sshrd.sh 整体在 set -e 下：判断都放在 if 条件里。先确认 dropbear 支持 -E（用法说明里有 DROPBEAR_E_MARK），
    不支持就整段跳过。Darwin 一支写包装失败就把真身挪回原位（ramdisk 照常可用，只是控制台照旧刷屏），
    不写标记；Linux 一支改名没成功（ls 里没有真身）同样不动。"""
    wrapper = "printf '%s\\n' " + " ".join(shlex.quote(line) for line in DROPBEAR_WRAPPER)
    stamp = f"echo {DROPBEAR_REAL} > sshramdisk/{QUIET_DROPBEAR_STAMP}"
    mark = shlex.quote(DROPBEAR_E_MARK)

    def darwin(m):
        ind, path, real = m.group(1), f"/tmp/SSHRD/{DROPBEAR_PATH}", f"/tmp/SSHRD/{DROPBEAR_REAL}"
        return (f"{m.group(0)}\n"
                f"{ind}# Refract：dropbear 不走 syslog（core/ramdisk.py quiet_dropbear）\n"
                f"{ind}if grep -q {mark} {path} && mv {path} {real}; then\n"
                f"{ind}    if {wrapper} > {path} && chmod 755 {path}; then {stamp}; else rm -f {path}; mv {real} {path}; fi\n"
                f"{ind}fi")

    def linux(m):
        ind, hfs = m.group(1), '"$oscheck"/hfsplus work/ramdisk.dmg'
        return (f"{m.group(0)}\n"
                f"{ind}# Refract：dropbear 不走 syslog（core/ramdisk.py quiet_dropbear）\n"
                f"{ind}if tar -xOf sshtars/ssh.tar {DROPBEAR_PATH} 2>/dev/null | grep -q {mark}; then\n"
                f"{ind}{wrapper} > work/refract-dropbear\n"
                f"{ind}{hfs} mv {DROPBEAR_PATH} {DROPBEAR_REAL} > /dev/null || true\n"
                f"{ind}if {hfs} ls {os.path.dirname(DROPBEAR_PATH)} | grep -q '{os.path.basename(DROPBEAR_REAL)}'; then\n"
                f"{ind}    {hfs} add work/refract-dropbear {DROPBEAR_PATH} > /dev/null\n"
                f"{ind}    {hfs} chmod 755 {DROPBEAR_PATH} > /dev/null\n"
                f"{ind}    {stamp}\n"
                f"{ind}else\n"
                f"{ind}    {hfs} mv {DROPBEAR_REAL} {DROPBEAR_PATH} > /dev/null 2>&1 || true\n"
                f"{ind}fi\n"
                f"{ind}fi")

    script, n_darwin = SSHRD_UNTAR_DARWIN.subn(darwin, script)
    script, n_linux = SSHRD_UNTAR_LINUX.subn(linux, script)
    return script, n_darwin + n_linux

RAMDISK_SEND = ["iBSS", "iBEC", "ramdisk", "devicetree", "trustcache", "kernelcache"]


# macOS 跑过后 rootless-init 给系统目录打了 restricted 标志，ramdisk 里改不了已有目录的属主/权限/时间：
# 内容照常写入，目录元数据本来就相同，这几类报错不算失败。个别 restricted 文件（如 fairplayd、lskdd）
# 连打开都不让，ramdisk 里也清不掉标志：这类文件逐个核对设备上已有的旧文件，大小与要写的一致才放过，
# 否则中止（见 _tar_batch / _check_unwritten），不让漏写的系统文件被当成成功
TAR_CANNOT_OPEN = re.compile(r"tar: (.*): Cannot open: Operation not permitted")
TAR_DIR_META = re.compile(r"tar: .*: (Cannot (utime|change ownership to|change mode to)|Cannot open: Operation not permitted)"
                          r"|tar: Error exit delayed from previous errors")


class Ramdisk:
    def __init__(self, ctx):
        self.ctx = ctx
        self.port = ctx.t.get("ramdisk_port", 2222)
        self.password = ctx.t.get("ramdisk_password", "alpine")
        self._proxy = None
        # Linux 需要用 LegacyKit 的 usbmuxd 替代系统 usbmuxd；macOS 上 start() 是 no-op。
        self._usbmux = LegacyUsbMuxd()
        # 快速通道（见「大块数据」一节）：设备端另起一个大接收窗口的 dropbear
        self.bulk_port = self.port + 100
        self._bulk_proxy = None
        self._bulk_ok = None      # None 未尝试；True 可用；False 起不来，改用普通 SSH
        self._bulk_lock = threading.Lock()
        self.device_ecid = None   # 设备 ECID（16 位小写十六进制），DFU 或 ramdisk 内读取
        self.last_unwritten = []  # 上一次流式写入里 tar 打不开（restricted）的文件
        self._ssh_base = [
            ctx.tool("sshpass"), "-p", self.password, "ssh",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10",
            "-p", str(self.port), "root@localhost",
        ]

    # ---- 设备状态 ----
    def dfu_wait(self):
        irecovery = self.ctx.tool("irecovery")
        log.log("等待设备进入 DFU（关机后按住 Home+电源）…")
        while True:
            r = run([irecovery, "-q"], check=False, timeout=10)
            if b"MODE: DFU" in (r.stdout or b""):
                return
            time.sleep(1)

    def pwn(self):
        irecovery = self.ctx.tool("irecovery")
        gaster = self.ctx.tool("gaster")
        q = run([irecovery, "-q"], check=False, timeout=10).stdout or b""
        if b"PWND" not in q:
            log.log("gaster pwn…")
            run([gaster, "pwn"], capture=False)
        log.log("gaster reset…")
        run([gaster, "reset"], capture=False, check=False)
        wait_mode(irecovery, "DFU", 10)

    # ---- 引导 ramdisk ----
    def ensure_images(self):
        """镜像缺失时现场生成 SSHRD 镜像（版本按设备，Linux 上替换 PlistBuddy 调用）。

        sshrd.sh 固定输出到它旁边的 sshramdisk/：先把那里已有的挪开，生成后搬进本设备目录（state/<设备>/sshramdisk）。"""
        rd_dir = self.ctx.t["ramdisk_dir"]
        required = ["iBSS", "iBEC", "ramdisk", "devicetree", "trustcache", "kernelcache"]

        def missing():
            return [name for name in required
                    if not os.path.isfile(os.path.join(rd_dir, f"{name}.img4"))]

        quiet_wanted = ramdisk_quiet()
        if not missing():
            stamped = os.path.isfile(os.path.join(rd_dir, QUIET_DROPBEAR_STAMP))
            if stamped and not quiet_wanted:
                log.warn("设了 REFRACT_RAMDISK_QUIET=0，但现有 SSH ramdisk 镜像里 dropbear 已换成安静包装（报错进 /dev/null）。"
                         f"要看到 dropbear 的报错，把 {rd_dir} 改名挪开，下次引导 ramdisk 时按原样重新生成")
            if not stamped and quiet_wanted:
                # 旧镜像照常用（重建要 DFU、要几分钟），只提示：控制台会继续刷 dropbear 的 failed lookup
                log.warn("SSH ramdisk 镜像是旧版生成的（dropbear 走 syslog，-v 控制台会刷 \"failed lookup ... "
                         f"requestor = dropbear\"）。不影响安装；想要安静的控制台，把 {rd_dir} 改名挪开，"
                         "下次引导 ramdisk 时会重新生成")
            return
        sshrd = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "SSHRD_Script")
        script = os.path.join(sshrd, "sshrd.sh")
        if not os.path.isfile(script):
            log.die(f"缺少 SSHRD 构建脚本: {script}")
        version = self.ctx.t["ramdisk_version"]
        log.log(f"SSH ramdisk 镜像不存在或不完整，正在生成 iOS {version} 镜像（需要网络和 DFU）…")
        default_dir = os.path.join(sshrd, "sshramdisk")
        parked = default_dir + ".parked"
        if os.path.exists(default_dir):
            os.rename(default_dir, parked)
        script_to_run = script
        with open(script, encoding="utf-8") as source:
            contents = original = source.read()
        if sys.platform.startswith("linux"):
            helper = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                  "tools", "sshrd_plist.py")
            replacement = f"{shlex.quote(sys.executable)} {shlex.quote(helper)}"
            contents = contents.replace("../Linux/PlistBuddy", replacement)
            contents = contents.replace("Linux/PlistBuddy", replacement)
        local = self._local_ipsw(version)
        if local:
            # 本机 IPSW 版本对得上时从本地解包，不再用 pzb 远程取（12.0 的 12rd 仍走网络）
            log.log(f"SSHRD 从本地 IPSW 取文件: {os.path.basename(local)}")
            contents = re.sub(r'\.\./"\$oscheck"/pzb -g (.+) "\$ipswurl"$',
                              lambda m: f"unzip -o -j -q {shlex.quote(local)} {m.group(1)}",
                              contents, flags=re.M)
        kernel_patch = self.ctx.t.get("ramdisk_kernel_patch")
        if kernel_patch:
            # KPloosh 之后、kerneldiff 之前给 ramdisk 内核加设备补丁（模块以 __main__ 原地改 raw）
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            contents = re.sub(r'^(.*KPlooshFinder work/kcache\.raw work/kcache\.patched)$',
                              lambda m: f"{m.group(1)}\ncd {shlex.quote(root)} && {shlex.quote(sys.executable)} -m "
                                        f"{kernel_patch} {shlex.quote(sshrd)}/work/kcache.patched; cd - >/dev/null",
                              contents, flags=re.M)
        if quiet_wanted:
            contents, quiet = quiet_dropbear(contents)
        else:
            quiet = True
            log.log("REFRACT_RAMDISK_QUIET=0：不换 dropbear 包装，日志照旧走 syslog（-v 控制台会刷 failed lookup）")
        if not quiet:
            log.warn("sshrd.sh 里没找到解包 ssh.tar 的那一行（SSHRD 脚本改版？），ramdisk 的 dropbear 仍走 syslog，"
                     "-v 控制台会刷 failed lookup")
        if contents != original:
            descriptor, script_to_run = tempfile.mkstemp(
                prefix=".sshrd-refract-", suffix=".sh", dir=os.path.dirname(script))
            with os.fdopen(descriptor, "w", encoding="utf-8") as patched:
                patched.write(contents)
        try:
            result = subprocess.run(["bash", script_to_run, version],
                                    cwd=os.path.dirname(script))
        finally:
            if script_to_run != script:
                os.unlink(script_to_run)
            if os.path.exists(default_dir):
                if os.path.exists(rd_dir):
                    shutil.rmtree(rd_dir)
                os.makedirs(os.path.dirname(rd_dir), exist_ok=True)
                shutil.move(default_dir, rd_dir)
            if os.path.exists(parked):
                os.rename(parked, default_dir)
        if result.returncode != 0:
            log.die(f"SSHRD 镜像生成失败，退出码 {result.returncode}")
        still_missing = missing()
        if still_missing:
            log.die("SSHRD 镜像生成后仍缺少: " +
                    ", ".join(f"{name}.img4" for name in still_missing))

    def _local_ipsw(self, version):
        """ipsw/ 下原机 IPSW 的版本等于 ramdisk 版本时返回其路径。"""
        name = self.ctx.t.get("source_profiles", {}).get(self.ctx.native, {}).get("ipsw")
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ipsw", name or "")
        if not name or not os.path.isfile(path):
            return None
        with zipfile.ZipFile(path) as archive:
            manifest = plistlib.loads(archive.read("BuildManifest.plist"))
        return path if manifest.get("ProductVersion") == version else None

    def boot(self):
        """发送 SSHRD 启动链（iBSS→iBEC→ramdisk→DT→TC→KC→bootx），然后起 iproxy。"""
        rd = self.ctx.t["ramdisk_dir"]
        self.ensure_images()
        rd_dir = self.ctx.local(rd)
        irecovery = self.ctx.tool("irecovery")

        def img(name):
            return os.path.join(rd_dir, f"{name}.img4")

        self._kill_stale_proxy()  # 密码在流程最前面一次问完
        self.dfu_ensure()
        self.device_ecid = self.read_ecid_dfu() or self.device_ecid
        from . import generation
        for attempt in range(3):
            try:
                self._send_chain(irecovery, img)
            except generation.IBootLost as e:
                # iBoot panic：设备自己回 DFU，从 pwn 开始重发
                if attempt == 2 or not wait_mode(irecovery, "DFU", 30):
                    log.die(f"{e}，设备没回到 DFU")
                log.log(f"{e}（多为 iBoot panic），设备已回 DFU，从头重发启动链…")
                continue
            log.log("ramdisk 启动链已发送，等待 SSH 就绪…")
            # iBoot panic / 启动链没接上时设备会回到 DFU（LLB=dfu），回到 DFU 就重发
            if self.wait_ssh(boot=True, back_to_dfu=attempt < 2):
                if getattr(self.ctx, "generation_switched", False):
                    # 本进程之前读到的系统/分区记录属于另一代（另一台同型号设备或刷机前），不能接着用
                    log.die("设备代次已切换（另一台设备或刷过机），本次读到的记录已过时；"
                            "ramdisk 已就绪，请重新运行同一命令")
                return
            log.log("设备回到 DFU（iBoot panic 或启动链未生效），重发启动链…")

    def _send_chain(self, irecovery, img):
        self.pwn()
        log.step(1, 6, "发送 iBSS")
        run([irecovery, "-f", img("iBSS")], capture=False); time.sleep(1); wait_mode(irecovery, "DFU", 10)
        log.step(2, 6, "发送 iBEC")
        run([irecovery, "-f", img("iBEC")], capture=False)
        # iBEC 还没以 Recovery 应答就传 ramdisk 会停在 0.x% 然后 iBoot 复位回 DFU：先等它就绪
        wait_mode(irecovery, "Recovery", 20)
        # 设备代次（NVRAM 标记）；ramdisk 不依赖本机 ticket，开了新一代也照常进
        from . import generation
        generation.ensure(self.ctx, irecovery)
        logo = img("logo")
        if os.path.exists(logo):
            run([irecovery, "-f", logo], capture=False, check=False)
            run([irecovery, "-c", "setpicture 0x1"], capture=False, check=False)
        log.step(3, 6, "发送 Ramdisk")
        run([irecovery, "-f", img("ramdisk")], capture=False)
        run([irecovery, "-c", "ramdisk"], capture=False); wait_mode(irecovery, "Recovery", 10)
        log.step(4, 6, "发送 DeviceTree")
        run([irecovery, "-f", img("devicetree")], capture=False)
        run([irecovery, "-c", "devicetree"], capture=False); wait_mode(irecovery, "Recovery", 10)
        log.step(5, 6, "发送 TrustCache")
        run([irecovery, "-f", img("trustcache")], capture=False)
        run([irecovery, "-c", "firmware"], capture=False); wait_mode(irecovery, "Recovery", 10)
        log.step(6, 6, "发送 KernelCache + bootx")
        run([irecovery, "-f", img("kernelcache")], capture=False)
        run([irecovery, "-c", "bootx"], capture=False)

    def read_ecid_dfu(self):
        """DFU / 恢复模式下 `irecovery -q` 给出 ECID。读不到返回 None。"""
        from .device_identity import parse_irecovery
        out = run([self.ctx.tool("irecovery"), "-q"], check=False, timeout=10).stdout or b""
        return parse_irecovery(out.decode(errors="replace"))

    def read_ecid_ramdisk(self):
        """SSH ramdisk 内用 ioreg 读设备树的 unique-chip-id（备用来源，未在设备上验证）。"""
        from .device_identity import parse_ioreg_chip_id
        out = self.sh("/usr/sbin/ioreg -p IODeviceTree -k unique-chip-id", check=False)
        ecid = parse_ioreg_chip_id(out.decode(errors="replace"))
        if ecid:
            self.device_ecid = ecid
        return ecid

    def dfu_ensure(self):
        irecovery = self.ctx.tool("irecovery")
        r = run([irecovery, "-q"], check=False, timeout=10).stdout or b""
        if b"MODE: DFU" not in r:
            self.dfu_wait()

    # ---- iproxy / SSH ----
    def start_proxy(self):
        if self._proxy and self._proxy.poll() is None:
            return
        self._kill_stale_proxy()
        # Do not reuse an arbitrary iproxy process: it may forward another
        # port or another connected device, producing misleading SSH auth
        # failures against the ramdisk.
        if self._alive():
            return
        # Linux 上先用 LegacyKit usbmuxd 接管 USB 多路复用；macOS 是 no-op。
        self._usbmux.start()
        configured_port = self.port
        for candidate in range(configured_port, min(configured_port + 101, 65536)):
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", candidate))
                except OSError:
                    continue
            self.port = candidate
            break
        else:
            log.die(f"本地端口 {configured_port} 起连续 101 个端口均不可用")
        if self.port != configured_port:
            port_index = self._ssh_base.index("-p", 3) + 1
            self._ssh_base[port_index] = str(self.port)
            self.bulk_port = self.port + 100
            log.warn(f"本地端口 {configured_port} 已占用，SSH 代理改用 {self.port}")
        self._proxy = subprocess.Popen(
            [self.ctx.tool("iproxy"), f"{self.port}:22"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(20):  # 等 iproxy 监听起来或提前退出
            if self._proxy.poll() is not None:
                break
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                    break
            time.sleep(0.25)
        if self._proxy.poll() is not None:
            _, err = self._proxy.communicate()
            self._proxy = None
            detail = (err or b"").decode(errors="replace").strip()
            suffix = f" ({detail})" if detail else ""
            log.die(f"Could not start iproxy on local port {self.port}{suffix}. "
                    "A stale proxy or another listener may be occupying that port; "
                    "stop that listener and retry.")

    def _kill_stale_proxy(self, spec=None):
        """回收已失去父进程的本项目 SSH 转发，包括上次临时换用的端口。"""
        prefix = f"{self.ctx.tool('iproxy')} "
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="],
                             capture_output=True, text=True).stdout
        stale = []
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) != 3 or parts[1] != "1" or not parts[2].startswith(prefix):
                continue
            forwarded = parts[2][len(prefix):]
            local, _, remote = forwarded.partition(":")
            matches = forwarded == spec if spec is not None else local.isdecimal() and remote == "22"
            if matches:
                stale.append(int(parts[0]))
        for pid in stale:
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                continue  # 刚好已经退出
            except PermissionError:
                log.die(f"上次残留的 iproxy（PID {pid}）属于 root，需要管理员权限结束：请在网页端输入密码，或用 sudo 运行")
            log.log(f"清掉上次中断留下的 iproxy（PID {pid}）")
        if stale:
            time.sleep(0.5)

    def close(self):
        for proxy in (self._bulk_proxy, self._proxy):
            if proxy and proxy.poll() is None:
                proxy.terminate()
                try:
                    proxy.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proxy.kill()
                    proxy.wait()
        self._proxy = None
        self._bulk_proxy = None
        self._bulk_ok = None
        self._usbmux.close()

    def verify_ramdisk(self):
        model = self.sh("/usr/sbin/sysctl -n hw.model").decode().strip().lower()
        release = self.sh("/usr/sbin/sysctl -n kern.osrelease").decode().strip()
        mounts = self.sh("/sbin/mount").decode()
        if model != self.ctx.t["device"]["model"]:
            log.die(f"安装目标需要 {self.ctx.t['device']['name']}（{self.ctx.t['device']['model']}），当前为 {model}")
        if not any(("/dev/md" in line and " on / " in line)
                   or line.startswith("root_device on / (hfs,")
                   for line in mounts.splitlines()):
            log.die("请先启动 SSH ramdisk")
        # systembag 只在认识其 MobileKeyBag 的 ramdisk 上建（patches/lib/systembag.PROFILES）：12.5.8、15.8.8
        if self.ctx.t.get("data_protection", "encrypted") == "encrypted" and not release.startswith(("18.", "21.")):
            log.die(f"systembag 创建需要 iOS 12.5.8 或 15.8.8 的 ramdisk，当前内核为 {release}")

    def check_mountpoint(self, device, mountpoint):
        mounts = self.sh("/sbin/mount").decode()
        line = next((line for line in mounts.splitlines() if f" on {mountpoint} " in line), "")
        if line and not line.startswith(device + " "):
            log.die(f"{mountpoint} 当前挂载 {line.split()[0]}")

    def mount_install_volume(self, slice_no, mountpoint, ro=False, protected=False):
        device = f"/dev/disk0s1s{slice_no}"
        self.check_mountpoint(device, mountpoint)
        if protected:
            if not ro:
                self._before_rw_mount(slice_no)
            self.sh(f'/sbin/mount | grep -q "{device} on {mountpoint}" || '
                    f'{{ /sbin/mount_apfs -o protect {device} {mountpoint} || '
                    f'/sbin/mount_apfs {device} {mountpoint}; }}')
        else:
            self.mount(slice_no, mountpoint, ro=ro)

    def require_sep(self):
        """SEP 必须能应答才能建加密 Data。seputil --ping 的退出码随版本不稳（12.5.8 成功时也可能非 0），
        以输出里有没有 `ping failed` 为准；加载后 SEP 要几秒才起，多试几次。"""
        self.ensure_sep()
        result = b""
        for attempt in range(6):
            result = self.sh("/usr/libexec/seputil --ping 2>&1", check=False)
            if b"ping failed" not in result.lower():
                if attempt:
                    log.log(f"SEP 第 {attempt + 1} 次 ping 有应答：{result.decode(errors='replace').strip() or '(空)'}")
                return
            time.sleep(1)
        log.die("SEP 未响应（ping failed 连续 6 次），先完成 SEP 加载")

    def copy_tree(self, source, dest, exclude=()):
        """设备内复制目录：两个 tar 在设备上直接接管道，数据不绕经电脑。"""
        options = " ".join(f"--exclude='{name}'" for name in exclude)
        self.sh(f"set -o pipefail 2>/dev/null; /usr/bin/tar -cpf - {options} -C {source} . | "
                f"( umask 022; /usr/bin/tar --numeric-owner -xpf - -C {dest} )", timeout=3600)

    def wait_ssh(self, boot=False, tries=120, back_to_dfu=False):
        """连通返回 True；back_to_dfu 时设备回到 DFU 返回 False（由调用方重发启动链）。"""
        self.start_proxy()
        irecovery = self.ctx.tool("irecovery")
        for i in range(tries):
            if self._alive():
                self.ctx._ssh = self
                log.log("ramdisk SSH 已连通。")
                return True
            if back_to_dfu and i % 5 == 4:
                try:      # 不在 DFU 时 irecovery -q 会一直等设备
                    if b"MODE: DFU" in (run([irecovery, "-q"], check=False, timeout=5).stdout or b""):
                        return False
                except subprocess.TimeoutExpired:
                    pass
            time.sleep(1)
        log.die("ramdisk SSH 不通" + ("（ramdisk 可能未起来）" if boot else "，先执行 ramdisk 阶段"))

    def _alive(self):
        r = subprocess.run(self._ssh_base + ["true"], capture_output=True, timeout=15)
        if b"Permission denied" in (r.stderr or b""):
            log.die(f"SSH answered on local port {self.port} but rejected the configured ramdisk login. "
                    "Check for a stale iproxy, another connected iPhone, or a changed ramdisk password; "
                    "the installer stopped before issuing remote commands.")
        return r.returncode == 0

    def ready(self):
        """ramdisk 是否已在运行且 SSH 可登录。不引导、不等待；成功时登记为当前会话。

        只验 SSH 能登录不够：要排除连到的是装好的系统而不是恢复 ramdisk（旧版装的越狱系统曾在 22 端口
        跑 OpenSSH、root 口令也是 alpine，会被误认成 ramdisk，后续挂 /mnt1 立刻失败）。现在装好的系统
        只在设备 127.0.0.1:44 上开只认密钥的 SSH，但旧安装仍可能在，所以照旧核对根文件系统：
        ramdisk 的根是内存盘（/dev/md... on /），真实系统的根是 APFS。"""
        self.start_proxy()
        if not self._alive():
            return False
        root = self.sh("/sbin/mount", check=False, timeout=15).decode(errors="replace")
        if not any(("/dev/md" in line and " on / " in line)
                   or line.startswith("root_device on / (hfs,")
                   for line in root.splitlines()):
            return False
        self.ctx._ssh = self
        return True

    def ensure(self):
        """保证 SSH 可用（iproxy 可能被 rootfs 流式拷贝杀掉）；设备在 DFU 时先引导 ramdisk。"""
        self.start_proxy()
        if not self._alive():
            q = run([self.ctx.tool("irecovery"), "-q"], check=False, timeout=10).stdout or b""
            if b"MODE: DFU" in q:
                log.log("设备在 DFU，先引导 SSH ramdisk…")
                self.boot()
            else:
                self.wait_ssh()
        self.ctx._ssh = self

    # ---- 远端命令 ----
    @staticmethod
    def _login_retry(launch):
        """launch() 跑一次 ssh，返回 (退出码, stderr, 结果)。
        修补 dyld 等阶段会连开几千次短连接，偶发登录阶段被拒（Permission denied，退出码 255）。
        这种拒绝发生在命令执行之前，重试是安全的；命令执行中途的失败不重试。"""
        for attempt in range(5):
            code, err, result = launch()
            if code == 255 and b"Permission denied" in (err or b"") and attempt < 4:
                time.sleep(1 + attempt)
                continue
            return result

    def sh(self, cmd, data=None, check=True, timeout=120):
        def launch():
            r = subprocess.run(self._ssh_base + [cmd], input=data, capture_output=True, timeout=timeout)
            return r.returncode, r.stderr, r
        r = self._login_retry(launch)
        if check and r.returncode != 0:
            log.die(f"远端命令失败({r.returncode}): {cmd}\n"
                    f"{(r.stderr or b'').decode(errors='replace')}")
        return r.stdout or b""

    def _sh_retry(self, cmd, what, timeout=120):
        """可重复执行的命令：连接断开（退出码 255）时重来，其余失败照常中止。"""
        for attempt in range(1, self.TRIES + 1):
            r = self._login_retry(lambda: (lambda r: (r.returncode, r.stderr, r))(
                subprocess.run(self._ssh_base + [cmd], capture_output=True, timeout=timeout)))
            if r.returncode == 0:
                return r.stdout or b""
            if r.returncode != 255 or attempt == self.TRIES:
                log.die(f"远端命令失败({r.returncode}): {cmd}\n{(r.stderr or b'').decode(errors='replace')}")
            log.warn(f"{what}：连接断开，重来（第 {attempt} 次）")
            time.sleep(1)

    def ssh_argv(self):
        return list(self._ssh_base)

    # ---- 挂卷 ----
    def slices(self):
        return self.sh("ls /dev/disk0s1s*").decode(errors="replace").split()

    def _before_rw_mount(self, slice_no):
        """读写挂载前：挂的是当前绑定的 System，且流程登记了 ctx.before_system_rw（rootfs 阶段）时先调用它。
        System 只有读写挂上才会被改写，这里是"第一次写入之前"的统一关口；回调抛错则不挂载。"""
        hook = getattr(self.ctx, "before_system_rw", None)
        if hook and slice_no == self.ctx.t.get("mounts", {}).get("system_b"):
            hook()

    def mount(self, slice_no, mnt, ro=False):
        if not ro:
            self._before_rw_mount(slice_no)
        opt = "-o ro " if ro else ""
        self.sh(f'/sbin/mount | grep -q "disk0s1s{slice_no} on {mnt}" || '
                f'/sbin/mount_apfs {opt}/dev/disk0s1s{slice_no} {mnt}')

    def umount(self, *mnts):
        for m in mnts:
            self.sh(f"/sbin/umount {m}", check=False)

    def sync(self):
        self.sh("sync")

    # ---- SEP ----
    def build_sep_firmware(self):
        """s1 和 donor 快照都没有固件时，从 IPSW 提取并用本机 IM4M 个性化（sepi）。"""
        im4m = self.ctx.im4m()
        with open(im4m, "rb") as ticket:
            ticket_id = hashlib.sha256(ticket.read()).hexdigest()[:16]
        output = self.ctx.wk(f"sep-firmware.refract-{ticket_id}.img4")
        im4p = self.ctx.wk(f"sep-firmware.{self.ctx.t['device']['id']}.im4p")
        if os.path.isfile(output) and os.path.getsize(output) > 0:
            return output
        ipsw = self.ctx.ipsw_input(self.ctx.native)
        with zipfile.ZipFile(ipsw) as archive:
            manifest = plistlib.loads(archive.read("BuildManifest.plist"))
            sep_member = None
            for identity in manifest.get("BuildIdentities", []):
                info = identity.get("Info", {})
                if info.get("DeviceClass") != self.ctx.t["device"]["model"]:
                    continue
                sep_member = identity.get("Manifest", {}).get("SEP", {}).get("Info", {}).get("Path")
                if sep_member:
                    break
            if not sep_member:
                log.die("原机 IPSW 中找不到本机型的 SEP firmware component")
            os.makedirs(os.path.dirname(im4p), exist_ok=True)
            with archive.open(sep_member) as source, open(im4p, "wb") as target:
                shutil.copyfileobj(source, target)
        log.log(f"从原机 IPSW 个性化 SEP firmware: {sep_member} (sepi)…")
        run([self.ctx.tool("img4"), "-i", im4p, "-o", output, "-M", im4m, "-T", "sepi"])
        if not os.path.isfile(output) or os.path.getsize(output) == 0:
            log.die("个性化 SEP IMG4 为空")
        return output

    def ensure_sep(self):
        """ramdisk 启动时 SEP 未加载，加密建卷和 systembag 都依赖它。
        优先 s1 原机固件；没有绑定系统的设备会话其次用原机 Preboot（只读挂载，iOS 15 起固件在这里）；
        再其次 donor 快照；最后从 IPSW 个性化生成。原机的卷只读挂载，从不读写挂载（R-19）。"""
        ping = "/usr/libexec/seputil --ping 2>&1"
        if b"ping failed" not in self.sh(ping, check=False).lower():
            return
        log.log("加载原生 SEP 固件…")
        # 优先 s1 上的固件；s1 已清空时用 donor 快照；都没有就从 IPSW 个性化生成。
        # 覆盖 s1s2 安装后 s1 是目标系统卷、可能已读写挂在 /mnt6（再挂 busy）：挂着就不碰，固件走下面两条
        native = self.ctx.t["mounts"]["native"]
        mounted_native = False
        if f"disk0s1s{native} on ".encode() not in self.sh("/sbin/mount", check=False):
            self.mount_install_volume(native, "/mnt1", ro=True)
            mounted_native = True
        if mounted_native and (getattr(self.ctx, "slot", None) or {}).get("system") == native:
            # 覆盖 s1 安装：s1 马上要读写挂到 /mnt6，只读挂在 /mnt1 会让那次挂载 Resource busy
            has_native = self.sh(f'test -s "{SEP_FIRMWARE}" && echo yes', check=False).strip() == b"yes"
            if has_native:
                self.sh(f'/usr/libexec/seputil --load "{SEP_FIRMWARE}"', check=False)
            self.sh("/sbin/umount /mnt1", check=False)
            if has_native:
                result = self.sh(ping, check=False)
                log.log("SEP ping: " + result.decode(errors="replace").strip())
                return
        donor = getattr(self.ctx, "donor_dir", None)
        donor_firmware = (os.path.join(donor, "usr/standalone/firmware/sep-firmware.img4")
                          if donor else None)
        local = None
        if self.sh(f'test -s "{SEP_FIRMWARE}" && echo yes', check=False).strip() == b"yes":
            self.sh(f'/usr/libexec/seputil --load "{SEP_FIRMWARE}"', check=False)
        elif self._bound_system() is None and self._load_native_sep_from_preboot():
            pass        # 没有绑定系统的设备会话：直接从只读挂载的原机 Preboot 加载，什么都不暂存（R-19）
        elif donor_firmware and os.path.isfile(donor_firmware):
            log.log("s1 上没有 SEP 固件，改用 donor 快照")
            local = donor_firmware
        else:
            log.log("s1 / donor 均无 SEP 固件，改从 IPSW 个性化加载。")
            local = self.build_sep_firmware()
        if local:
            self._load_sep_from(local)
        result = self.sh(ping, check=False)
        if b"ping failed" in result.lower():
            log.warn("SEP 加载后仍无响应，后续加密操作可能卡住。")
        else:
            log.log("SEP ping 已响应: " + result.decode(errors="replace").strip())

    def _bound_system(self):
        """本次会话绑定的 System 分区号（系统记录或 --system 给出）；slots identify/delete/format 这类设备会话为 None。"""
        slot = getattr(self.ctx, "slot", None) or {}
        return slot.get("system") or self.ctx.t["mounts"]["system_b"]

    def _native_slices(self):
        """原机自带的卷（System、Data、Preboot 等，取自 devices/<设备>.py 的 slices），
        除去本次绑定系统自己占用的分区（覆盖 s1s2 安装时 s1/s2 就是目标系统）。"""
        own = set()
        slot = getattr(self.ctx, "slot", None) or {}
        for key in ("system", "data"):
            if slot.get(key) is not None:
                own.add(slot[key])
        for key in ("system_b", "data_b"):
            if self.ctx.t["mounts"].get(key) is not None:
                own.add(self.ctx.t["mounts"][key])
        native = set(self.ctx.t.get("slices", {}).values()) | {self.ctx.t["mounts"]["native"]}
        return native - own

    def _load_native_sep_from_preboot(self):
        """iOS 15 起原机 SEP 固件在 Preboot 的 <boot-manifest-hash>/ 下，不在 System 卷（见 donors._preboot_dir）。
        只读挂 Preboot 到 PREBOOT_MOUNT，seputil 直接读挂载点上的文件：不暂存、不写任何卷。
        只在 /mnt1 上确认是原机系统（build 一致）时用，这时 Preboot 的 active 目录就是当前这次刷机个性化的固件。
        返回是否已经交给 seputil 加载（加载结果由调用方 ping 判断）。"""
        from . import donors
        preboot = self.ctx.t.get("slices", {}).get("preboot")
        if not preboot:
            return False
        if donors._native_build(self) != self.ctx.t["native"]["build"]:
            return False
        # 之前的运行被强杀时挂载点可能还挂着（同 donors._read_preboot）
        self.sh(f"/sbin/umount {PREBOOT_MOUNT} 2>/dev/null", check=False)
        try:
            self.sh(f"mkdir -p {PREBOOT_MOUNT}; /sbin/mount_apfs -o ro /dev/disk0s1s{preboot} {PREBOOT_MOUNT}",
                    check=False)
            mounts = self.sh("/sbin/mount", check=False).decode(errors="replace").splitlines()
            line = next((m for m in mounts if m.startswith(f"/dev/disk0s1s{preboot} on {PREBOOT_MOUNT} (")), "")
            if not line or "read-only" not in line:
                log.warn(f"原机 Preboot（s{preboot}）没能只读挂到 {PREBOOT_MOUNT}，不从这里加载 SEP 固件")
                return False
            try:
                name = donors._preboot_dir(self, donors.SEP_FIRMWARE)
            except donors.DonorError as exc:
                log.warn(f"不从 Preboot 加载 SEP 固件：{exc}")
                return False
            if not name:
                return False
            path = f"{PREBOOT_MOUNT}/{name}/{donors.SEP_FIRMWARE}"
            log.log(f"从原机 Preboot（s{preboot}，只读）加载 SEP 固件：{name}/{donors.SEP_FIRMWARE}")
            self.sh(f'/usr/libexec/seputil --load "{path}"', check=False)
            # 发出 --load 不等于加载成功（固件和这次的 ticket 对不上时 seputil 也照样返回）：
            # 和 require_sep 一样以 ping 有没有应答为准，没应答就交给后面的 donor / IPSW 方案
            if self._sep_responds():
                return True
            log.warn(f"从原机 Preboot 加载 SEP 固件后 SEP 仍无应答，改用下一个方案（donor 快照或 IPSW 个性化）")
            return False
        finally:
            self.sh(f"/sbin/umount {PREBOOT_MOUNT}", check=False)

    def _sep_responds(self, tries=6):
        """SEP 有没有应答：seputil --ping 的退出码不可靠，看输出里有没有 `ping failed`（同 require_sep）；
        刚加载完要几秒才起，最多试 tries 次、每次隔 1 秒。"""
        for attempt in range(tries):
            if attempt:
                time.sleep(1)
            if b"ping failed" not in self.sh("/usr/libexec/seputil --ping 2>&1", check=False).lower():
                return True
        return False

    def _sep_stage_on_system(self, system):
        """绑定了系统（install 等）：沿用原做法，暂存在已读写挂载的 /mnt6 或 /mnt7（不能是原机卷），
        都没有就把本次的 System 卷临时读写挂到 /mnt6（建加密 Data 前它已建好）。返回 (目录, 收尾函数)。"""
        protected = {f"/dev/disk0s1s{n} " for n in self._native_slices()}
        mounts = self.sh("/sbin/mount", check=False).decode(errors="replace").splitlines()
        for point in ("/mnt6", "/mnt7"):
            line = next((m for m in mounts if f" on {point} (" in m), "")
            if line and "read-only" not in line and not any(line.startswith(p) for p in protected):
                return point, lambda: None
        # 绑定的系统本身总被 _native_slices 排除在外（覆盖 s1s2 安装时 s1 就是目标系统，可以用），
        # 这里只拦"绑定到了原机的非 System 卷"（Data、Preboot、Hardware 等）这种配置错误
        slices = self.ctx.t.get("slices", {})
        if system in {number for role, number in slices.items() if role != "system"}:
            log.die(f"SEP 固件不能暂存到原机卷 s{system}（它不是 System 卷）")
        self.mount(system, "/mnt6")
        return "/mnt6", lambda: self.sh("/sbin/umount /mnt6", check=False)

    def _sep_stage_in_ram(self, size):
        """没有绑定系统的设备会话：在 ramdisk 内存里建一个临时 HFS 盘暂存固件（ramdisk 重启即消失），
        不往设备上的任何 APFS 卷写。工具或空闲挂载点缺一样就停下（fail closed），绝不退回去借原机卷。
        返回 (目录, 收尾函数)。"""
        # 先确认三样工具都在（用绝对路径调用，所以按路径查可执行，不靠 PATH 里的 command -v）
        missing = self.sh("for t in /usr/sbin/hdik /sbin/newfs_hfs /sbin/mount_hfs; do "
                          "[ -x $t ] || echo $t; done; true", check=False).decode(errors="replace").split()
        mounts = self.sh("/sbin/mount", check=False).decode(errors="replace")
        point = None
        for candidate in SEP_RAM_MOUNTS:
            if f" on {candidate} (" in mounts:
                continue
            if self.sh(f"test -d {candidate} && echo yes", check=False).strip() == b"yes":
                point = candidate
                break
        if missing or point is None:
            reason = (f"ramdisk 上缺少 {' '.join(missing)}" if missing
                      else f"{' / '.join(SEP_RAM_MOUNTS)} 都不存在或已被占用")
            log.die("要加载的 SEP 固件需要先暂存到设备上，但这次会话没有绑定系统，"
                    f"只能用 ramdisk 内存盘暂存，而{reason}。\n"
                    "为了不改动原机 iPadOS 的卷，已停止（没有挂载或写入任何卷）。可以：\n"
                    "  1. 确认原机 Preboot 上有 SEP 固件（iOS 15 起在 Preboot 的 <hash>/usr/standalone/firmware/）；\n"
                    "  2. 或者带上 --system <编号> 在该系统自己的 System 卷上暂存。")
        # 512 字节扇区：两倍固件大小再留 2 MB 给 HFS 元数据，最少 4 MB
        sectors = max(8192, -(-size * 2 // 512) + 4096)
        created = self.sh(f'd=$(/usr/sbin/hdik -nomount ram://{sectors} | grep -o "/dev/disk[0-9]*" | head -1); '
                          f'case "$d" in /dev/disk0|"") exit 1 ;; esac; echo "$d"; '
                          f'/sbin/newfs_hfs "$d" >/dev/null && /sbin/mount_hfs "$d" {point}',
                          check=False).decode(errors="replace").split()
        disk = next((word for word in created if re.fullmatch(r"/dev/disk[1-9][0-9]*", word)), None)
        mounts = self.sh("/sbin/mount", check=False).decode(errors="replace").splitlines()
        line = next((m for m in mounts if f" on {point} (" in m), "")
        if (not line.startswith("/dev/disk") or line.startswith("/dev/disk0")
                or "read-only" in line):
            if line and not line.startswith("/dev/disk0"):
                self.sh(f"/sbin/umount {point}", check=False)
            self._detach_ram_disk(disk)
            log.die(f"在 {point} 建 ramdisk 内存盘失败（挂载表：{line or '没有'}）；"
                    "为了不改动原机 iPadOS 的卷，已停止，没有写入任何卷")

        def release():
            self.sh(f"/sbin/umount {point}", check=False)
            self._detach_ram_disk(disk)
        return point, release

    def _detach_ram_disk(self, disk):
        """卸下 hdik 建的内存盘。SSHRD ramdisk 只有 hdik（只管挂上），没有 hdiutil / diskutil：
        有其中一个就用它 detach；都没有就留着——只占几 MB 内存，ramdisk 重启即释放，
        ensure_sep 每次 ramdisk 启动最多走到这里一次（SEP 有应答后不再进来）。只认 disk1 及以上，绝不碰 disk0。"""
        if not disk or not re.fullmatch(r"/dev/disk[1-9][0-9]*", disk):
            return
        out = self.sh(f'if [ -x /usr/sbin/hdiutil ]; then /usr/sbin/hdiutil detach -force {disk} >/dev/null 2>&1 && echo detached; '
                      f'elif [ -x /usr/sbin/diskutil ]; then /usr/sbin/diskutil eject {disk} >/dev/null 2>&1 && echo detached; '
                      f'fi; true', check=False)
        if b"detached" not in out:
            log.log(f"内存盘 {disk} 已卸载，但 ramdisk 上没有能 detach 的工具，留到 ramdisk 重启时释放（只占几 MB 内存）")

    def _load_sep_from(self, local):
        """ramdisk 的根（含 /tmp）只读，主机上的固件（donor 快照或 IPSW 个性化）要先放到可写的地方才能加载。
        绑定了系统时暂存在它自己的 System 卷（或已读写挂载的 /mnt6、/mnt7）；没有绑定系统的设备会话
        （slots identify/delete/format）暂存在 ramdisk 内存盘里。原机的卷（s1 等）一律不读写挂载（R-19）。"""
        if not os.path.isfile(local):
            log.die(f"donor 快照里没有 SEP 固件: {local}")
        system = self._bound_system()
        if system is not None:
            directory, release = self._sep_stage_on_system(system)
        else:
            directory, release = self._sep_stage_in_ram(os.path.getsize(local))
        staged = f"{directory}/.refract-sep-firmware.img4"
        try:
            self._deploy_file(local, staged)
            self.sh(f'/usr/libexec/seputil --load "{staged}"', check=False)
        finally:
            self.sh(f'rm -f "{staged}"', check=False)
            release()

    # ---- tar 落盘 ----
    def deploy_tar_bytes(self, tar_bytes, dest_mnt):
        """把一段 tar 字节流解包到设备 dest_mnt（保属主）。"""
        self.sh(f"umask 022; COPYFILE_DISABLE=1 /usr/bin/tar --numeric-owner -xpf - -C {dest_mnt}",
                data=tar_bytes)

    def read_tar(self, remote_path_expr):
        """从设备打包并读回（例如备份）。remote_path_expr 形如 '-C /mnt7 keybags'。"""
        return self.sh(f"/usr/bin/tar -cf - {remote_path_expr}")

    def deploy_path(self, source, dest, uid=None, gid=None, skip=()):
        """流式写入本地文件或目录，不生成中间 tar；镜像里的透明压缩文件保持压缩（见 core/decmpfs）。
        skip：目录里不写的文件（相对 source），由后续补丁整文件替换或删除的（core.patch.stream_skip）。"""
        source = os.path.abspath(source)
        if os.path.isdir(source):
            self.sh(f'mkdir -p "{dest}"')
            skip = {os.path.normpath(p) for p in skip}
            if decmpfs.enabled() or skip:
                tar, compressed = decmpfs.split_tree(source)
                tar = [p for p in tar if p not in skip]
                compressed = [p for p in compressed if p not in skip]
                if not decmpfs.enabled():
                    tar, compressed = tar + compressed, []
                self._tar_stream(source, tar, dest, uid, gid, recursive=False)
                if compressed:
                    self._decmpfs_stream(source, compressed, dest, uid, gid)
            else:
                self._tar_stream(source, ["."], dest, uid, gid, recursive=True)
            return
        self._deploy_file(source, dest)

    def deploy_relative_paths(self, root, paths, dest, uid=None, gid=None,
                              overwrite=False, timeout=3600):
        """从本地 root 流式部署指定相对路径集合，保留目录结构；给了 uid/gid 就统一属主。"""
        root = os.path.abspath(root)
        paths = list(paths)
        if not paths:
            return
        self.sh(f'mkdir -p "{dest}"')
        if decmpfs.enabled():
            tar, compressed = decmpfs.split_paths(root, paths)
            self._tar_stream(root, tar, dest, uid, gid, recursive=False)
            self._decmpfs_stream(root, compressed, dest, uid, gid)
        else:
            self._tar_stream(root, paths, dest, uid, gid, recursive=True)

    # ---- 大块数据：分批经大窗口通道发送，断流就重发这一批 ----
    # ramdisk 自带的 dropbear 2016.74 默认接收窗口只有 24KB，经 usbmux 实测只有约 4 MB/s
    # （与加密算法无关）。另起一个 -W 1MB 的 dropbear，加上设备上算得快的 aes128-cbc + hmac-md5，
    # 实测约 30 MB/s。但它传大流时会随机断开（连接被重置，ssh 退出码 255；实测 100–250MB 断一次，
    # 与窗口大小无稳定关系）。SSH 有逐包校验，断开只会截断、不会写错，所以按几十 MB 一批发送，
    # 断了就重发这一批（覆盖写，可重复）。只走本机 USB，算法强弱无关紧要。
    BULK_WINDOW = 1048576
    BULK_CRYPTO = ["-o", "Ciphers=aes128-cbc,aes128-ctr", "-o", "MACs=hmac-md5,hmac-sha1,hmac-sha2-256"]
    BATCH_BYTES = 48 << 20       # 一批 tar 的文件字节上限
    BATCH_ENTRIES = 4000         # 一批 tar 的条目上限
    BATCH_FILES = 3000           # 一批 decmpfs 的文件数上限（平均每个约 11KB，一批约 33MB）
    CHUNK = 32 << 20             # 大文件按块写，每块单独重发
    TRIES = 6                    # 前几次走大窗口通道，最后一次走普通 SSH
    DECMPFS_PARALLEL = 3         # 压缩文件同时几路写：瓶颈是设备端逐文件的元数据操作，A8 / A8X 有 2–3 核

    def _bulk_base(self):
        base = list(self._ssh_base)
        at = base.index("-p", 3)          # sshpass 自己的 -p 是密码，跳过
        base[at + 1] = str(self.bulk_port)
        return base[:-1] + self.BULK_CRYPTO + base[-1:]

    def _bulk_alive(self):
        try:
            r = subprocess.run(self._bulk_base() + ["true"], capture_output=True, timeout=15)
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0

    def _bulk_argv(self):
        # REFRACT_NO_BULK=1：完全跳过快速通道，走普通 SSH。快速通道在长连接下
        # 偶发反复断流（压缩文件批量写入时尤为明显），关掉它更慢但可靠。
        if os.environ.get("REFRACT_NO_BULK"):
            return list(self._ssh_base)
        with self._bulk_lock:            # 并行写压缩文件时多个线程会同时来要通道
            if self._bulk_ok is None:
                self._bulk_ok = self._start_bulk()
            ok = self._bulk_ok
        return self._bulk_base() if ok else list(self._ssh_base)

    def _start_bulk(self):
        spec = f"{self.bulk_port}:{self.bulk_port}"
        if not (self._bulk_proxy and self._bulk_proxy.poll() is None):
            self._kill_stale_proxy(spec)
            self._bulk_proxy = subprocess.Popen([self.ctx.tool("iproxy"), spec],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
        if self._bulk_alive():
            return True
        # 设备端 dropbear 自行转入后台，主机密钥用 ramdisk 自带的。-E 加上标准输入输出全接 /dev/null：
        # 每个连接 fork 出的子进程不调 syslog（ramdisk 没有 logd，launchd 会为每次查找在控制台刷一行，见 DROPBEAR_PATH），
        # 日志也不留在这条 SSH 会话的管道上。旧镜像里这个路径是 dropbear 本身，新镜像是包装脚本（再加一次 -E 无妨）
        # REFRACT_RAMDISK_QUIET=0 时不加 -E（日志照旧走 syslog，方便排查）
        quiet = "-E " if ramdisk_quiet() else ""
        self.sh(f"/usr/local/bin/dropbear {quiet}-p {self.bulk_port} -W {self.BULK_WINDOW} "
                "-r /private/etc/dropbear/dropbear_rsa_host_key </dev/null >/dev/null 2>&1", check=False)
        for _ in range(10):
            if self._bulk_alive():
                log.log(f"快速通道已就绪（dropbear -W {self.BULK_WINDOW // 1024}KB，端口 {self.bulk_port}）")
                return True
            time.sleep(0.5)
        log.warn("快速通道起不来，改用普通 SSH（约 4 MB/s）")
        return False

    def _send(self, cmd, feed, what, benign=None):
        """把 feed(stdin) 写出的数据交给设备上的 cmd。连接断开（退出码 255）就重发；
        设备命令自己报错（其他非零退出码）不重发，直接中止——除非 stderr 每一行都匹配 benign。
        返回设备命令的 stdout。"""
        for attempt in range(1, self.TRIES + 1):
            fallback = attempt == self.TRIES
            proc = subprocess.Popen((list(self._ssh_base) if fallback else self._bulk_argv()) + [cmd],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            feed_error = None
            try:
                feed_error = feed(proc.stdin)
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, ValueError):
                    pass
                proc.stdin = None   # 设备端提前断开时 stdin 已半关，交给 communicate 会再 flush 一次而抛 ValueError
            out, err = proc.communicate()
            if proc.returncode == 0:
                if feed_error:
                    log.die(f"{what}：本地读取失败\n{feed_error}")
                return out
            lines = [line for line in (err or b"").decode(errors="replace").splitlines() if line.strip()]
            if proc.returncode != 255 and benign and lines and all(benign.search(line) for line in lines):
                # 没写进去的文件交给调用方核对（_tar_batch），这里只记下
                self.last_unwritten = [m.group(1) for m in map(TAR_CANNOT_OPEN.search, lines) if m]
                return out
            if proc.returncode != 255:
                log.die(f"{what}：设备端失败({proc.returncode})\n{(err or b'').decode(errors='replace')}")
            if fallback:
                log.die(f"{what}：重发 {self.TRIES} 次仍断开\n{(err or b'').decode(errors='replace')}")
            if not self._bulk_alive():
                self._bulk_ok = None          # 通道整个没了：下次重新起
            reason = (err or b"").decode(errors="replace").strip().splitlines()
            log.warn(f"{what}：连接断开，重发（第 {attempt} 次）" + (f"：{reason[-1][:160]}" if reason else ""))
            time.sleep(1)                     # 让设备上被断开的那个进程把已收到的数据处理完再重发

    def _tar_stream(self, root, entries, dest, uid, gid, recursive):
        if not entries:
            return
        if recursive:
            # 只在关闭透明压缩（REFRACT_DECMPFS=0）时走到这里：整棵树一条流，用普通 SSH 保稳
            self._tar_batch(root, entries, dest, uid, gid, recursive=True, bulk=False)
            return
        batches, big, total = [], [], 0
        current, size = [], 0
        for rel in entries:
            st = os.lstat(os.path.join(root, rel))
            regular = st.st_mode & 0o170000 == 0o100000
            if regular and st.st_size > self.CHUNK:
                big.append((rel, st))
                continue
            current.append(rel)
            size += st.st_size if regular else 0
            if size >= self.BATCH_BYTES or len(current) >= self.BATCH_ENTRIES:
                batches.append(current)
                total += size
                current, size = [], 0
        if current:
            batches.append(current)
            total += size
        total += sum(st.st_size for _, st in big)
        sent = 0
        label = f"写入 → {dest}"
        for batch in batches:
            self._tar_batch(root, batch, dest, uid, gid, recursive=False, bulk=True)
            sent += sum(os.lstat(os.path.join(root, rel)).st_size for rel in batch
                        if os.path.isfile(os.path.join(root, rel)) and not os.path.islink(os.path.join(root, rel)))
            log.progress(label, sent, total)
        if not big:
            return
        tool = f"{dest}/.refract-decmpfs"           # 用它的 --sha256 核对大文件内容
        self._deploy_file(decmpfs.helper(self.ctx), tool)
        self.sh(f'chmod 755 "{tool}"')
        try:
            for rel, st in big:
                self._send_big(root, rel, st, dest, uid, gid, tool,
                               lambda n, base=sent: log.progress(label, base + n, total))
                sent += st.st_size
                log.progress(label, sent, total)
        finally:
            self.sh(f'rm -f "{tool}"', check=False)

    def _tar_batch(self, root, entries, dest, uid, gid, recursive, bulk):
        # macOS bsdtar 用 --uid/--gid，GNU tar 用 --owner/--group；owner_args 同时覆盖两者。
        owner = owner_args(uid, gid)
        # 条目可能很多，经 NUL 分隔的清单传给 tar，避免命令行超长。
        listing = tempfile.NamedTemporaryFile("wb", suffix=".list", delete=False)
        listing.write(b"".join(os.fsencode(entry) + b"\0" for entry in entries))
        listing.close()
        command = ["/usr/bin/tar", "--no-xattrs", *normalize_args(), *owner,
                   *([] if recursive else ["-n"]),
                   "--null", "-cpf", "-", "-C", root, "-T", listing.name]
        remote = f'umask 022; COPYFILE_DISABLE=1 /usr/bin/tar --numeric-owner --overwrite -xpf - -C "{dest}"'

        def feed(stdin):
            producer = subprocess.Popen(command, stdout=stdin, stderr=subprocess.PIPE,
                                        env=dict(os.environ, COPYFILE_DISABLE="1"))
            _, err = producer.communicate()
            # 设备端断开时本地 tar 会因写失败退出，那种情况由退出码 255 触发重发；这里只报真正的读错误
            return err.decode(errors="replace") if producer.returncode and b"Write error" not in err else None

        try:
            if bulk:
                self.last_unwritten = []
                self._send(remote, feed, f"流式写入 {root} → {dest}", benign=TAR_DIR_META)
                for rel in self.last_unwritten:
                    self._check_unwritten(root, rel, dest)
            else:
                proc = subprocess.Popen(self._ssh_base + [remote], stdin=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
                problem = feed(proc.stdin)
                try:
                    proc.stdin.close()
                except (BrokenPipeError, ValueError):
                    pass
                proc.stdin = None
                _, err = proc.communicate()
                if proc.returncode or problem:
                    log.die(f"流式写入失败: {root} → {dest}\n" + (problem or err.decode(errors="replace")))
        finally:
            os.unlink(listing.name)

    def _check_unwritten(self, root, rel, dest):
        """tar 打不开的 restricted 文件：设备上的旧文件和要写的大小一致才放过（多为同一版本），否则中止。"""
        local = os.path.join(root, rel)
        if os.path.isdir(local) and not os.path.islink(local):
            log.warn(f"写入 → {dest}：目录 {rel} 打不开（restricted），保留设备上的原目录")
            return
        try:
            want = os.lstat(local).st_size
            have = int(self.sh(f"ls -ln {shlex.quote(dest + '/' + rel)}", check=False).split()[4])
        except (OSError, IndexError, ValueError):
            have, want = None, -1
        if have != want:
            try:
                message = self._restricted_mismatch_message(dest, rel, have, want)
            except (Exception, SystemExit):   # 拼报错时再出错（如连接已断）不能盖住真正的原因
                message = (f"写入 → {dest}：{rel} 没写进去（Operation not permitted，restricted 文件），"
                           f"设备上的旧文件大小 {have} 与要写的 {want} 不一致；干净重装 System（slots install），"
                           "或在 ramdisk 里 chflags norestricted 后删掉该文件再重跑")
            log.die(message)
        log.warn(f"写入 → {dest}：{rel} 没写进去（restricted），设备上已有同大小的旧文件，保留")

    def _restricted_mismatch_message(self, dest, rel, have, want):
        """restricted 文件写不进、旧文件又和要写的不一样时的报错：说明原因和两种处理办法。"""
        path = f"{dest}/{rel}"
        mounts = self.sh("/sbin/mount", check=False).decode(errors="replace")
        device = mountpoint = None
        for line in mounts.splitlines():           # dest 所在的挂载（取最长的挂载点前缀）
            if " on " not in line:
                continue
            dev, rest = line.split(" on ", 1)
            point = rest.split(" (", 1)[0]
            if (dest == point or dest.startswith(point.rstrip("/") + "/")) and \
                    (mountpoint is None or len(point) > len(mountpoint)):
                device, mountpoint = dev, point
        slot = getattr(self.ctx, "slot", None)
        sid = slot["id"] if slot else "<编号>"
        system = slot["system"] if slot else "N"
        cli = shlex.quote(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "refract.py"))
        python = shlex.quote(sys.executable or "python3")       # sudo 时要用同一个解释器（.venv），不能退回系统 Python
        lines = [
            f"写入 → {dest}：{rel} 没写进去（Operation not permitted），设备上的旧文件大小 {have} 与要写的 {want} 不一致，中止。",
            "原因：这个 System 卷以前启动过，系统给系统文件打了 restricted（SIP）标志；ramdisk 内核同样拦这类文件的写入，"
            "tar 覆盖不了，旧文件又和这次要写的版本不同，留着它系统会不完整。",
            "处理办法（任选其一）：",
            f"  1. 干净重装（推荐）：删卷重建 s{system}（System）后重写，旧文件和标志随卷一起清掉。",
            f"       sudo {python} {cli} slots install {sid}",
            "     注意：这会连 Data 一起重建（用户数据清空）；要保留 Data 可加 --keep-data（实验性，未在设备上验证）。",
            "  2. 在 ramdisk 里清掉这个文件的标志并删掉它，再重跑本阶段。ramdisk 内核没放行 rootless 时 chflags 也会被拒"
            "（Operation not permitted），那就只能用办法 1。",
            f"     设备要在 ramdisk 里（不在就先跑 sudo {python} {cli} ramdisk）；本机另开终端执行 "
            f"{shlex.quote(self.ctx.tool('iproxy'))} {self.port}:22 转发端口，再执行：",
        ]
        quoted = shlex.quote(path)
        if device and mountpoint:
            remote = (f"/sbin/mount | grep -q '^{device} on {mountpoint} ' || /sbin/mount_apfs {device} {mountpoint}; "
                      f"chflags norestricted,noschg,nouchg {quoted} && rm -f {quoted}; /sbin/umount {mountpoint}")
        else:
            remote = f"chflags norestricted,noschg,nouchg {quoted} && rm -f {quoted}"
            lines.append("     （没认出 System 的挂载点：先把它读写挂回原来的位置）")
        lines.append(f"       ssh -p {self.port} root@127.0.0.1 {shlex.quote(remote)}   # 口令 {self.password}")
        return "\n".join(lines)

    def _send_big(self, root, rel, st, dest, uid, gid, tool, progress=None):
        """大文件按块写：每块用 dd 写到对应偏移，断了只重发这一块。最后补属主、权限、时间，
        并在设备上算 sha256 与本地比对。"""
        target = f"{dest}/{rel}"
        self.sh(f': > "{target}"')
        digest = hashlib.sha256()
        with open(os.path.join(root, rel), "rb") as stream:
            for offset in range(0, st.st_size, self.CHUNK):
                stream.seek(offset)
                data = stream.read(self.CHUNK)
                digest.update(data)
                self._send(f'dd of="{target}" bs=1048576 seek={offset >> 20} conv=notrunc 2>/dev/null',
                           lambda stdin, data=data: stdin.write(data) and None, f"写入 {rel} @{offset >> 20}MiB")
                if progress:
                    progress(offset + len(data))
        stamp = time.strftime("%Y%m%d%H%M.%S", time.gmtime(st.st_mtime))
        owner = f"{st.st_uid if uid is None else uid}:{st.st_gid if gid is None else gid}"
        # 这两步可重复执行：连接断了（ssh 255）就重来，不让一次断线白费整个大文件
        self._sh_retry(f'/usr/sbin/chown {owner} "{target}" && chmod {st.st_mode & 0o7777:o} "{target}" && '
                       f'TZ=UTC touch -t {stamp} "{target}"', what=f"设置 {rel} 属主")
        got = self._sh_retry(f'"{tool}" --sha256 "{target}"', what=f"核对 {rel}", timeout=600).decode().strip()
        if got != digest.hexdigest():
            log.die(f"{rel} 写入后内容与镜像不符（设备 {got[:16]}…，本地 {digest.hexdigest()[:16]}…）")

    def _decmpfs_stream(self, root, rels, dest, uid, gid):
        """压缩文件按原始压缩数据写入，分批发送；设备端写完逐个读回核对 sha256。
        助手写每个文件前先删同名文件，所以一批断了可以整批重发。"""
        if not rels:
            return
        tool = f"{dest}/.refract-decmpfs"
        self._deploy_file(decmpfs.helper(self.ctx), tool)
        self.sh(f'chmod 755 "{tool}"')
        sizes = [os.lstat(os.path.join(root, rel)).st_size for rel in rels]
        totals = {"files": 0, "logical": 0, "stored": 0, "done": 0}
        total = sum(sizes)
        lock = threading.Lock()

        def one(start):
            batch = rels[start:start + self.BATCH_FILES]
            out = self._send(f'"{tool}" "{dest}"',
                             lambda stdin: decmpfs.write_stream(stdin, root, batch, uid, gid) and None,
                             f"压缩文件写入 {root} → {dest}")
            numbers = [int(word) for word in out.decode(errors="replace").replace(",", " ").split()
                       if word.isdigit()]
            with lock:
                if len(numbers) >= 3:
                    for key, n in zip(("files", "logical", "stored"), numbers):
                        totals[key] += n
                totals["done"] += sum(sizes[start:start + self.BATCH_FILES])
                log.progress(f"写入压缩文件 → {dest}", totals["done"], total)

        self._bulk_argv()                 # 先把快速通道起好，别让几个线程同时去起
        pool = ThreadPoolExecutor(self.DECMPFS_PARALLEL)
        try:
            futures = [pool.submit(one, start) for start in range(0, len(rels), self.BATCH_FILES)]
            for future in futures:
                future.result()           # 任一批失败（log.die）在这里抛出，剩下没开始的批取消
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.sh(f'rm -f "{tool}"', check=False)
        log.log(f"  refract-decmpfs: {totals['files']} files, logical {totals['logical']} bytes, "
                f"stored {totals['stored']} bytes")

    def pull_file(self, source, dest):
        os.makedirs(os.path.dirname(dest), exist_ok=True)

        def launch():
            with open(dest, "wb") as stream:
                r = subprocess.run(self._ssh_base + [f'cat "{source}"'], stdout=stream,
                                   stderr=subprocess.PIPE)
            return r.returncode, r.stderr, r
        proc = self._login_retry(launch)
        if proc.returncode:
            log.die(f"读取设备文件失败: {source}\n"
                    f"{(proc.stderr or b'').decode(errors='replace')}")
        return dest

    def _deploy_file(self, source, dest):
        command = f'mkdir -p "{os.path.dirname(dest)}"; cat > "{dest}"'


        def launch():
            with open(source, "rb") as stream:
                proc = subprocess.Popen(self._ssh_base + [command], stdin=stream, stderr=subprocess.PIPE)
                _, err = proc.communicate()
            return proc.returncode, err, (proc, err)
        proc, err = self._login_retry(launch)
        if proc.returncode:
            log.die(f"文件流式写入失败: {source} → {dest}\n"
                    f"{(err or b'').decode(errors='replace')}")

    def read_range(self, path, offset, size):
        return self.sh(f'dd if="{path}" bs=1 skip={offset} count={size} 2>/dev/null')

    def write_range(self, path, offset, data):
        self.sh(f'dd of="{path}" bs=1 seek={offset} conv=notrunc 2>/dev/null',
                data=data, timeout=120)
