"""Prepare the checkra1n userland overlay for SystemB.

USB SSH: dropbear on 127.0.0.1:44 with `-s` (public key only). The client key pair is
generated once on the host in state/<device>/checkra1n-ssh/ (private key never leaves the
host); the public key ships as /binpack/etc/refract-authorized_keys and is copied to
/var/root/.ssh/authorized_keys at boot. Host: `iproxy 2244 44`, then
`ssh -i state/<device>/checkra1n-ssh/id_<alg> -p 2244 root@127.0.0.1`.
"""
import os
from pathlib import Path
import plistlib
import shutil

from core.context import REPO
from core.iosbuild import build_macho
from core.tools import run

LABEL = "com.refract.checkra1n"
DAEMON = f"/System/Library/LaunchDaemons/{LABEL}.plist"
LOADER_DAEMON = "/Library/LaunchDaemons/com.apple.checkra1nd.plist"
INIT = """#!/binpack/bin/bash
export PATH=/binpack/usr/bin:/binpack/bin:/binpack/usr/sbin:/binpack/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export HOME=/var/root
umask 077
mkdir -p /private/var/run /private/var/root
/binpack/bin/launchctl load /Library/LaunchDaemons/com.apple.checkra1nd.plist
if [ -e /.refract-cydia-pending ]; then
    (
        sleep 30
        mount -uw /
        /usr/bin/dpkg --configure -a > /var/log/refract-cydia.log 2>&1 &&
            /binpack/usr/bin/uicache -p /Applications/Cydia.app >> /var/log/refract-cydia.log 2>&1 &&
            touch /.bootstrapped && rm -f /.refract-cydia-pending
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
# root key-only login (dropbear -s); public key from /binpack/etc/refract-authorized_keys on System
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


def prepare(ctx):
    if hasattr(ctx, "_checkra1n_overlay"):
        return ctx._checkra1n_overlay
    assets = Path(os.environ.get("REFRACT_CHECKRA1N_ASSETS", Path(ctx.src("checkra1n"))))
    root = Path(ctx.wk("checkra1n/rootfs"))
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(assets / "overlay-files", root / "binpack", symlinks=True, dirs_exist_ok=True)
    shutil.copytree(assets / "ramdisk-files", root / "usr/local/share/checkra1n/ramdisk", symlinks=True, dirs_exist_ok=True)
    if (assets / "loader.app").is_dir():
        shutil.copytree(assets / "loader.app", root / "Applications/loader.app", symlinks=True)
    script = root / "binpack/refract-init.sh"
    script.write_text(INIT)
    script.chmod(0o755)
    from patches.device.t7000.ios14.impl.rootfs.checkra1n import install_ssh_key
    install_ssh_key(root, assets)
    (root / "binpack/usr/bin").mkdir(parents=True, exist_ok=True)
    if os.environ.get("REFRACT_JB_INFO") == "1":
        # Developer diagnostic with task_for_pid-allow: not shipped unless asked for; root-only.
        helper = root / "binpack/usr/bin/refract-jb-info"
        build_macho(Path(REPO) / "tools/refract-jb-info.c", helper,
                    min_version="13.0", optimize="-Os")
        run(["codesign", "-s", "-", "-f", "--digest-algorithm=sha1,sha256", "--pagesize", "4096",
             "--entitlements", str(Path(REPO) / "tools/refract-jb-info.entitlements"), str(helper)])
        helper.chmod(0o700)
    bootarg = root / "binpack/usr/bin/refract-bootarg"
    build_macho(Path(REPO) / "tools/refract-bootarg.c", bootarg, min_version="13.0", optimize="-Os")
    run(["codesign", "-s", "-", "-f", "--digest-algorithm=sha1,sha256", "--pagesize", "4096", str(bootarg)])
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
    ctx._checkra1n_overlay = result
    return result
