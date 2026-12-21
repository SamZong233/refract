"""准备 System14 的 checkra1n 用户态 overlay。

与 iOS 13 版本相同，checkra1n 0.12.4 的 binpack / ramdisk 资源来自
donors/checkra1n（由 tools/fetch_checkra1n.py 或 tools/setup.py 提取）。

初始化脚本 (refract-init.sh) 在开机时：
  1. 加载 checkra1nd（Loader），
  2. 若存在 /.refract-cydia-pending（rootfs.cydia 留下）则运行 firmware.sh、完成 Cydia dpkg 配置并注册图标，
  3. 首次开机注册 checkra1n Loader 图标（标记 /private/var/.refract-loader-registered），
  4. 生成 dropbear RSA 主机密钥并在 127.0.0.1:44 启动 dropbear SSH（`-s`：只认密钥，不接受密码）。
iproxy 把主机端口转发到设备端口 44，就可以 SSH 进越狱环境：
  iproxy 2244 44；ssh -i state/<设备>/checkra1n-ssh/id_<alg> -p 2244 root@127.0.0.1
客户端密钥对在主机 state/<设备>/checkra1n-ssh/ 生成一次（私钥不进设备）；公钥放在 System 的
/binpack/etc/refract-authorized_keys，开机时复制到 /var/root/.ssh/authorized_keys（照 15 rootful 的 :44 dropbear）。
"""
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from core import iosbuild
from core import target
from core.context import REPO
from core.tools import run

LABEL = "com.refract.checkra1n"
DAEMON = f"/System/Library/LaunchDaemons/{LABEL}.plist"
LOADER_DAEMON = "/Library/LaunchDaemons/com.apple.checkra1nd.plist"
INIT = """\
#!/binpack/bin/bash
export PATH=/binpack/usr/bin:/binpack/bin:/binpack/usr/sbin:/binpack/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export HOME=/var/root
umask 077
mkdir -p /private/var/run /private/var/root
/binpack/bin/launchctl load /Library/LaunchDaemons/com.apple.checkra1nd.plist
if [ -e /.refract-cydia-pending ]; then
    (
        export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH
        sleep 30
        mount -uw /
        /usr/libexec/firmware.sh > /var/log/refract-cydia.log 2>&1 &&
            /usr/bin/dpkg --configure -a >> /var/log/refract-cydia.log 2>&1 &&
            /binpack/usr/bin/uicache -p /Applications/Cydia.app >> /var/log/refract-cydia.log 2>&1 &&
            touch /.bootstrapped && rm -f /.refract-cydia-pending
    ) &
fi
if [ -d /Applications/loader.app ] && [ ! -e /private/var/.refract-loader-registered ]; then
    (
        sleep 30
        /binpack/usr/bin/uicache -p /Applications/loader.app >> /var/log/refract-checkra1n.log 2>&1 &&
            touch /private/var/.refract-loader-registered
    ) &
fi
# 越狱开机（照 checkra1n）：先跑 /etc/rc.d（tweak 注入器在这里挂进 launchd），再加载 /Library/LaunchDaemons；
# 本脚本 KeepAlive 会重跑，每次开机只做一次。refract.py boot --safe-mode（boot-args 带 refract_safe=1）时跳过
if [ ! -e /private/var/run/refract-jb-boot ]; then
    touch /private/var/run/refract-jb-boot
    if /binpack/usr/bin/refract-bootarg refract_safe=1; then
        echo 'refract: safe mode, skipping /etc/rc.d and /Library/LaunchDaemons'
    else
        for script in /etc/rc.d/*; do
            if [ -x "$script" ]; then "$script" || echo "refract: $script failed"; fi
        done
        /binpack/bin/launchctl load /Library/LaunchDaemons
    fi
fi
if [ ! -s /private/var/dropbear_rsa_host_key ]; then
    /binpack/usr/bin/dropbearkey -t rsa -f /private/var/dropbear_rsa_host_key || exit 1
fi
# root 只用密钥登录（dropbear -s）：公钥来自 System 上的 /binpack/etc/refract-authorized_keys
mkdir -p /private/var/root/.ssh
if [ -s /binpack/etc/refract-authorized_keys ]; then
    cat /binpack/etc/refract-authorized_keys > /private/var/root/.ssh/authorized_keys
fi
chown 0:0 /private/var/root /private/var/root/.ssh
chmod 700 /private/var/root/.ssh
[ -e /private/var/root/.ssh/authorized_keys ] && chown 0:0 /private/var/root/.ssh/authorized_keys && \
    chmod 600 /private/var/root/.ssh/authorized_keys
exec /binpack/usr/sbin/dropbear -F -E -s -p 127.0.0.1:44 -S /binpack/bin/bash -r /private/var/dropbear_rsa_host_key
"""


def _build_helper(name, helper, entitlements=None):
    """Build and ad-hoc sign tools/<name>.c; Linux needs no iPhoneOS SDK."""
    source = Path(REPO) / f"tools/{name}.c"
    if sys.platform == "darwin":
        sdk = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], text=True).strip()
        run(["clang", "-arch", "arm64", "-isysroot", sdk, "-miphoneos-version-min=14.0", "-Os",
             str(source), "-o", str(helper)])
    else:
        iosbuild.build_macho(source, helper, min_version="14.0", optimize="-Os")
    extra = ["--entitlements", str(Path(REPO) / entitlements)] if entitlements else []
    run(["codesign", "-s", "-", "-f", "--digest-algorithm=sha1,sha256", "--pagesize", "4096",
         *extra, str(helper)])


def ssh_public_key(assets):
    """主机侧客户端密钥（state/<设备>/checkra1n-ssh/），只返回公钥文本；私钥留在主机。
    checkra1n 的 dropbear 不一定支持 ed25519，跟 15 rootful 一样按二进制里有没有 ssh-ed25519 选算法。"""
    raw = (Path(assets) / "overlay-files/usr/bin/dropbearmulti").read_bytes()
    alg = "ed25519" if b"ssh-ed25519" in raw else "rsa"
    keydir = Path(target.state_dir()) / "checkra1n-ssh"
    keydir.mkdir(parents=True, exist_ok=True)
    private = keydir / f"id_{alg}"
    if not private.exists():
        args = ["ssh-keygen", "-q", "-t", alg, "-N", "", "-C", "refract-checkra1n-client", "-f", str(private)]
        if alg == "rsa":
            args[4:4] = ["-b", "3072"]
        subprocess.run(args, check=True, capture_output=True)
    private.chmod(0o600)
    text = Path(str(private) + ".pub").read_text().strip()
    if len(text.split()) < 2 or "\n" in text:
        raise ValueError(f"bad SSH public key {private}.pub")
    return text + "\n"


def install_ssh_key(root, assets):
    dest = Path(root) / "binpack/etc/refract-authorized_keys"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(ssh_public_key(assets))
    dest.chmod(0o644)


def prepare(ctx):
    """准备 overlay 目录树，返回 {"root": str, "machos": [str], "daemons": {str: dict}}。"""
    if hasattr(ctx, "_checkra1n_overlay_ios14"):
        return ctx._checkra1n_overlay_ios14
    assets = Path(os.environ.get("REFRACT_CHECKRA1N_ASSETS", Path(ctx.src("checkra1n"))))
    root = Path(ctx.wk("checkra1n/rootfs"))
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(assets / "overlay-files", root / "binpack", symlinks=True, dirs_exist_ok=True)
    shutil.copytree(assets / "ramdisk-files", root / "usr/local/share/checkra1n/ramdisk",
                    symlinks=True, dirs_exist_ok=True)
    if (assets / "loader.app").is_dir():
        shutil.copytree(assets / "loader.app", root / "Applications/loader.app", symlinks=True)
    script = root / "binpack/refract-init.sh"
    script.write_text(INIT)
    script.chmod(0o755)
    install_ssh_key(root, assets)
    if os.environ.get("REFRACT_JB_INFO") == "1":
        # 开发用诊断工具（带 task_for_pid-allow），默认不发给用户；需要时设 REFRACT_JB_INFO=1，只给 root 执行
        jb_info = root / "binpack/usr/bin/refract-jb-info"
        _build_helper("refract-jb-info", jb_info, "tools/refract-jb-info.entitlements")
        jb_info.chmod(0o700)
    _build_helper("refract-bootarg", root / "binpack/usr/bin/refract-bootarg")
    daemon = {
        "Label": LABEL,
        "ProgramArguments": ["/binpack/bin/bash", "--noprofile", "--norc", "/binpack/refract-init.sh"],
        "UserName": "root", "RunAtLoad": True, "KeepAlive": True,
        "ThrottleInterval": 10, "POSIXSpawnType": "Interactive",
        "StandardOutPath": "/var/log/refract-checkra1n.log",
        "StandardErrorPath": "/var/log/refract-checkra1n.log",
        "EnvironmentVariables": {"PATH": "/binpack/usr/bin:/binpack/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
    }
    dest = root / DAEMON.lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(plistlib.dumps(daemon))
    loader = {
        "Label": "com.apple.checkra1nd",
        "Program": "/usr/local/share/checkra1n/ramdisk/payload",
        "ProgramArguments": ["checkra1nd"],
        "UserName": "root", "RunAtLoad": True, "KeepAlive": True,
        "ThrottleInterval": 10,
        "MachServices": {"com.apple.checkra1n.loaderd": True},
        "StandardOutPath": "/var/log/checkra1nd.log",
        "StandardErrorPath": "/var/log/checkra1nd.log",
        "EnvironmentVariables": {"PATH": "/binpack/usr/bin:/binpack/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
    }
    loader_dest = root / LOADER_DAEMON.lstrip("/")
    loader_dest.parent.mkdir(parents=True, exist_ok=True)
    loader_dest.write_bytes(plistlib.dumps(loader))
    machos = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            magic = stream.read(4)
        if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
            machos.append(str(path))
    result = {"root": str(root), "machos": machos, "daemons": {DAEMON: daemon}}
    ctx._checkra1n_overlay_ios14 = result
    return result
