"""为加密 Data 卷创建/重建 systembag，保留设备全局 BAG1。

macOS 用 xcrun/clang 构建 helper；Linux 用 core.iosbuild 的交叉编译链。
跨 ramdisk 会话的 APFS volume cookie 会失效，重建时强制走 KBSetCookie 路径。
"""
from pathlib import Path
import subprocess
import shutil
import sys

from core import log
from core.context import REPO
from core.iosbuild import build_macho
from core.tools import run

FRAMEWORK = "/System/Library/PrivateFrameworks/MobileKeyBag.framework/MobileKeyBag"
REMOTE = "/mnt6/.refract-bootstrap"
# 各版本 MobileKeyBag 的补丁点与 helper 偏移（ramdisk 里是独立文件，按字节特征选，不认识就拒绝）。
# preserve：KBSaveSystemBagHandle 第 5 参数 mov w4, #0 → #1（0 = "Saving SystemBag with EFFACEABLE ROLL"，
#   非 0 = "NO EFFACEABLE ROLL"），沿用已有 BAG1 包裹材料，不重置 effaceable 区。
# cookie：KBMapVolume 默认复用 APFS 卷里已存的 cookie。跨 ramdisk 会话这个 cookie 会失效，导致
#   aks_set_keybag_for_volume_with_cookie -> 0xe007c018。两处 NOP 让 APFSVolumePayloadGet 的成功分支也走
#   "Not cookie in this volume, attempting to write it" → KBSetCookie，每次用当前 SEP 会话重写 cookie。
# offsets：tools/systembag/create_systembag.c 的 OFF_*（相对 MKBKeyBagCreateSystem 所在镜像的基址）。
PROFILES = {
    "16H88": dict(
        preserve=(0x8d20, bytes.fromhex("04008052"), bytes.fromhex("24008052")),
        cookie=((0x5ee4, bytes.fromhex("e0060034")), (0x5f0c, bytes.fromhex("21020054"))),
        offsets=None),   # helper 里的默认值
    # J81 的 15.8.8 ramdisk（与 IPSW 098-68700-067.dmg 里的同一份）
    "19H422": dict(
        preserve=(0xacb4, bytes.fromhex("04008052"), bytes.fromhex("24008052")),
        cookie=((0x7f8c, bytes.fromhex("60090034")), (0x7fb4, bytes.fromhex("61020054"))),
        offsets=dict(OFF_MKB_KEYBAG_CREATE_SYSTEM=0xad78, OFF_KB_LOAD_LOAD_KEYBAG_FILE=0x4dc8,
                     OFF_GET_DATA=0x114f0, OFF_AKS_LOAD_BAG=0x22cb4, OFF_AKS_SET_SYSTEM=0x238c0,
                     OFF_AKS_GET_SYSTEM=0x2374c, OFF_KB_MAP_DEVICE_BAG=0x8144, OFF_AKS_UNLOAD_BAG=0x22de8,
                     OFF_KEYBAG_KEYS_CFSTRING=0x3e160)),
    # macOS 12.6（21G115）DSC 里的 MobileKeyBag：只用来编开机加载 systembag 的 --load 工具（不打框架补丁）。
    # 没导出 MKBKeyBagCreateSystem，锚点换 MKBKeyBagCreateWithData；偏移相对 0x18a420000（DSC 内同一镜像，滑动一致）。
    # KeyBagKeys 在运行时建 CFString。macOS 的 KBLoadLoadKeyBagFile 不解 iOS 写的加密外层（_MKBPAYLOAD），
    # self_decrypt：helper 自己读 BAG1 locker 解密（照 iOS KBSecureLoadObjectWithCrypto）。
    "macos12-21G115": dict(
        preserve=None, cookie=(), anchor="MKBKeyBagCreateWithData", runtime_keys=True, self_decrypt=True,
        offsets=dict(OFF_MKB_KEYBAG_CREATE_SYSTEM=0x139b0, OFF_KB_LOAD_LOAD_KEYBAG_FILE=0xff40,
                     OFF_GET_DATA=0x15e70, OFF_AKS_LOAD_BAG=0x20328, OFF_AKS_SET_SYSTEM=0x21034,
                     OFF_AKS_GET_SYSTEM=0x20eb8, OFF_KB_MAP_DEVICE_BAG=0x11470, OFF_AKS_UNLOAD_BAG=0x20464)),
}
NOP = bytes.fromhex("1f2003d5")


def profile_of(data):
    for name, profile in PROFILES.items():
        if not profile["preserve"]:
            continue
        offset, before, _ = profile["preserve"]
        if data[offset:offset + 4] == before and all(data[o:o + 4] == b for o, b in profile["cookie"]):
            return name
    raise ValueError("不认识这版 MobileKeyBag（补丁点字节都对不上），拒绝打补丁")


def patch_framework(data):
    """返回 (打过补丁的 MobileKeyBag, 版本名)。"""
    name = profile_of(data)
    profile = PROFILES[name]
    offset, _, after = profile["preserve"]
    data = data[:offset] + after + data[offset + 4:]
    for offset, _ in profile["cookie"]:
        data = data[:offset] + NOP + data[offset + 4:]
    return data, name


def build_helper(ctx, profile="16H88"):
    source = Path(REPO) / "tools/systembag/create_systembag.c"
    output = ctx.wk(f"systembag/create_systembag.{profile}")
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    spec = PROFILES[profile]
    defines = [f"-D{k}={v:#x}" for k, v in (spec["offsets"] or {}).items()]
    if spec.get("anchor"):
        defines.append(f'-DANCHOR_SYMBOL="{spec["anchor"]}"')
    if spec.get("runtime_keys"):
        defines.append("-DKEYBAG_KEYS_RUNTIME")
    if profile.startswith("macos"):
        # 跑在 macOS 用户态上：macOS 平台、arm64（A8X 无 PAC）；按 A8 生成代码（A8X 没有 LSE、fp16 运算）
        if sys.platform != "darwin":
            log.die("macOS 的 systembag 加载工具需要在 macOS 上编译")
        libs = []
        if spec.get("self_decrypt"):
            defines.append("-DSELF_DECRYPT_PAYLOAD")
            libs = ["-framework", "CoreFoundation", "-framework", "IOKit"]
        run(["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2", *defines, str(source),
             *libs, "-o", output])
        run(["codesign", "-s", "-", "-f", "--entitlements", str(source.with_suffix(".entitlements")), output])
        return output
    if sys.platform == "darwin":
        sdk = subprocess.run(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"],
                             capture_output=True, text=True, check=True).stdout.strip()
        run(["clang", "-arch", "arm64", "-isysroot", sdk, "-miphoneos-version-min=12.0", "-O2",
             *defines, str(source), "-o", output])
    else:
        # Linux：不用 Apple SDK，走仓库内最小 iOS SDK + clang 交叉编译。
        build_macho(source, output, min_version="12.0", optimize="-O2", cflags=defines)
    run(["codesign", "-s", "-", "-f", "--entitlements",
         str(source.with_suffix(".entitlements")), output])
    return output


def build_framework(ctx):
    """返回 (打过补丁的 MobileKeyBag 路径, 版本名)。"""
    native = ctx.ssh.pull_file(FRAMEWORK, ctx.wk("systembag/MobileKeyBag.native"))
    output = Path(ctx.wk("systembag/MobileKeyBag.preserve-BAG1"))
    data, profile = patch_framework(Path(native).read_bytes())
    output.write_bytes(data)
    run(["codesign", "-s", "-", "-f", str(output)])
    return str(output), profile


def _remote(ssh, cmd, check=True):
    """运行远端命令，失败时把 stdout 和 stderr 都带进报错。"""
    result = subprocess.run(ssh.ssh_argv() + [cmd], capture_output=True)
    out = (result.stdout or b"").decode(errors="replace")
    err = (result.stderr or b"").decode(errors="replace")
    if check and result.returncode:
        log.die(f"远端命令失败({result.returncode}): {cmd}\n{out}{err}")
    return result.returncode, out, err


def _prepare_remote(ssh):
    """在部署 helper 之前建好 REMOTE，权限要过 create_systembag 的 trusted_framework 检查。

    ramdisk 的 umask 是 0（见 patches/system/macos12/rootfs/macos_data.py），直接 mkdir -p 得到 0777，
    helper 会以“祖先目录可被组/其他用户写”为由拒绝加载 framework，全新的加密 Data 安装因此失败。
    这里显式 umask 022、属主 0:0、权限 700；REMOTE 的父目录是 /mnt6（卷根，不由 refract 创建），
    它若可被组/其他用户写，helper 会报出具体路径（见 create_systembag.c 的 trusted_framework）。
    REMOTE 若是符号链接就拒绝，不跟随。"""
    ssh.sh(f'test ! -L "{REMOTE}" && umask 022 && mkdir -p "{REMOTE}" && '
           f'/usr/sbin/chown 0:0 "{REMOTE}" && chmod 700 "{REMOTE}"')


def _seal_remote_files(ssh, *names):
    """deploy_path 的 `cat >` 在 umask 0 下建出 0666 的文件：改回 root 所有、0755（helper 校验不可被组/其他写）。"""
    paths = " ".join(f'"{REMOTE}/{name}"' for name in names)
    ssh.sh(f'/usr/sbin/chown 0:0 {paths} && chmod 755 {paths}')


def _run_helper(ssh, helper, cmd):
    """助手偶尔会在 main() 前被 AMFI 杀掉；重新部署后再试一次。"""
    for attempt in range(2):
        rc, out, err = _remote(ssh, cmd, check=False)
        print(out, end="")
        if err:
            print(err, end="")
        if rc == 137 and attempt == 0:
            log.log("helper 启动被杀死，重新部署后重试一次…")
            _prepare_remote(ssh)
            ssh.deploy_path(helper, f"{REMOTE}/create_systembag")
            _seal_remote_files(ssh, "create_systembag")
            continue
        if rc:
            log.die(f"远端命令失败({rc}): {cmd}\n{out}{err}")
        return
    log.die("helper 连续两次启动失败")


class DataBCleanupError(RuntimeError):
    """DataB 里有普通挂载删不掉的受保护残留；可由上层决定是否重建卷。"""


# iOS 在 DataB 顶层会自带这两个目录；流式写入 private/var 时会重新填充它们。
# 只要它们是空的，留在原地是安全的；非空内容仍然按残留拒绝。
EMPTY_OK = ("/mnt7/MobileAsset", "/mnt7/mobile")


def filter_residual(ssh, paths):
    """过滤掉已知安全的空目录，返回真正需要人工处理的残留路径（每行一个）。"""
    bad = []
    for path in paths.decode(errors="replace").strip().splitlines():
        if path in EMPTY_OK:
            empty = ssh.sh(f'test -d "{path}" && [ -z "$(/bin/ls -A "{path}" 2>/dev/null)" ] '
                           '&& echo empty || true', check=False).strip()
            if empty == b"empty":
                continue
        bad.append(path)
    return "\n".join(bad)


def _wipe_data_b(ssh):
    """普通挂载下清空整个 DataB，包括旧的 keybags/systembag.kb。

    aks_load_bag → aks_set_system 这条重载路径在本 ramdisk 上无法把 systembag
    发布给 SEP（aks_get_system 仍为 0，卷映射返回 0xe007c018）。因此只走已知
    可用的 MKBKeyBagCreateSystem 创建路径；它要求卷上没有旧的 systembag 状态。
    """
    entries = ('for p in /mnt7/.[!.]* /mnt7/..?* /mnt7/*; do '
               '{ [ -e "$p" ] || [ -L "$p" ]; } || continue; ')
    ssh.sh('if command -v chgflags >/dev/null 2>&1; then '
           + entries + 'chgflags -R nouchg,noschg "$p" 2>/dev/null || true; done; fi')
    # 受保护残留会让 rm 返回非 0；不能在这里中断，必须留给 filter_residual
    # 判定并抛出 DataBCleanupError，这样上层的 --recreate-data-b 才有机会生效。
    ssh.sh(entries + '/bin/rm -rf "$p"; done', check=False)
    leftover = filter_residual(ssh, ssh.sh(entries + 'echo "$p"; done', check=False))
    if leftover:
        raise DataBCleanupError("DataB 清理后仍有残留，拒绝重建 systembag:\n" + leftover)

def ensure_systembag(ctx, artifacts=None, force=False):
    """需已读写挂载 /mnt6；本函数加载 SEP 并挂载 /mnt7。

    iOS13 的失败重试必须 force=True 并清掉整个 DataB：跨 ramdisk 会话残留的
    APFS volume cookie 会令 aks_set_keybag_for_volume_with_cookie 失败（0xe007c018）。
    iOS14/15 的独立 Data 卷初始化保留上游的“已存在则跳过”语义。
    artifacts 是上游 prepare_artifacts() 预构建的 helper/framework。
    """
    ssh = ctx.ssh
    ssh.require_sep()
    device = f'/dev/disk0s1s{ctx.t["mounts"]["data_b"]}'

    if force:
        # 回到首次成功创建时的状态：普通读写挂载清空 DataB，再 protect 挂载创建。
        ssh.sh("/sbin/umount /mnt7", check=False)
        ssh.sh(f"/sbin/mount_apfs {device} /mnt7")
        _wipe_data_b(ssh)
        ssh.sh("/sbin/umount /mnt7")
        ssh.sh(f"/sbin/mount_apfs -o protect {device} /mnt7")
        mount_line = ssh.sh('/sbin/mount | grep "on /mnt7 " || true').decode(errors="replace").strip()
        log.log(f"systembag 创建挂载状态: {mount_line}")
        ssh.sh("test ! -e /mnt7/keybags && test ! -L /mnt7/keybags")
    else:
        mode = ssh.sh(f'/sbin/mount | grep -q "{device} on /mnt7" && echo mounted || '
                      f'{{ /sbin/mount_apfs -o protect {device} /mnt7 && echo protect || '
                      f'{{ /sbin/mount_apfs {device} /mnt7 && echo plain; }}; }}').decode().strip()
        log.log(f"Data 卷挂载方式: {mode}")
        if ssh.sh("test -s /mnt7/keybags/systembag.kb && echo yes || true").strip() == b"yes":
            log.log("systembag 已存在，跳过创建。")
            return

    log.log("创建 systembag（保留 BAG1）…")
    if artifacts:
        helper, framework = artifacts["helper"], artifacts["framework"]
    else:
        framework, profile = build_framework(ctx)
        helper = build_helper(ctx, profile)
    _prepare_remote(ssh)
    ssh.deploy_path(helper, f"{REMOTE}/create_systembag")
    ssh.deploy_path(framework, f"{REMOTE}/MobileKeyBag.preserve-BAG1")
    _seal_remote_files(ssh, "create_systembag", "MobileKeyBag.preserve-BAG1")
    ssh.sh('umask 022; mkdir -p /mnt7/keybags && /usr/sbin/chown 0:0 /mnt7/keybags && chmod 700 /mnt7/keybags')
    cmd = (f'echo SYSTEMBAG_CREATE_BEGIN; '
           f'"{REMOTE}/create_systembag" --create /mnt7 '
           f'"{REMOTE}/MobileKeyBag.preserve-BAG1"; '
           f'_rc=$?; echo SYSTEMBAG_CREATE_RC=$_rc; exit $_rc')
    _run_helper(ssh, helper, cmd)
    ssh.sh("echo refract-write-test > /mnt7/.refract-write-test && "
           "/bin/rm -f /mnt7/.refract-write-test")
    log.log("systembag 创建后 DataB 写入预检通过。")
    ssh.sh(f'rm -rf "{REMOTE}"; test -s /mnt7/keybags/systembag.kb')
    ssh.sync()


def prepare_artifacts(ctx):
    bundle = Path(ctx.wk("bootstrap"))
    bundle.mkdir(parents=True, exist_ok=True)
    helper = bundle / "create_systembag"
    ramdisk = Path(ctx.wk("ramdisk12.dmg"))
    mount = Path(ctx.wk("mounts/ramdisk12"))
    subprocess.run([ctx.tool("img4"), "-i", str(Path(REPO) / ctx.t["ramdisk_dir"] / "ramdisk.img4"),
                    "-o", str(ramdisk)], check=True, capture_output=True)
    from core import dmg as dmgs
    dmgs.attach(ramdisk, mount)
    framework = bundle / "MobileKeyBag.preserve-BAG1"
    try:
        native = (mount / FRAMEWORK.lstrip("/")).read_bytes()
        data, profile = patch_framework(native)
        framework.write_bytes(data)
        subprocess.run(["codesign", "-s", "-", "-f", str(framework)], check=True)
    finally:
        subprocess.run(["hdiutil", "detach", str(mount)], check=True, capture_output=True)
    shutil.copy2(build_helper(ctx, profile), helper)
    return {"helper": str(helper), "framework": str(framework)}
