"""akd 对 Apple ID 服务器报板号 J81AP（系统的 hw.model 仍是 iPad5,3）。

AuthKit 构造设备串（X-MMe-Client-Info）用 +[AKDevice _hardwareModel] 等类方法；SRP 第一步对"iPad5,3 + macOS"
返回 -7018（真账号实测；服务器校验系统名与 anisette 平台，anisette 按 macOS 配置，换 iPhone OS 同样被拒，
要 iPad 身份得用 iOS 平台重配 anisette，不做）。折中：akd 单独报 J81AP 才能登录；登录后别的守护进程
（iCloud/accountsd 等）按 hw.model=iPad5,3 刷新账户里的设备记录，设备列表显示"此 iPad"。
做法：
  1. refract-akid.dylib（tools/akd_identity/akid.m）：只在 akd 进程里换 AKDevice 的四个类方法，值读
     /private/var/db/refract-akd-identity.plist，文件不存在就什么都不改；
  2. akd 的 arm64e 切片插一条弱依赖指向 /usr/libexec/refract-akid.dylib（FIXUP，dylib 缺失时 akd 照常起）；
  3. dylib 并入 TrustCache、随收尾装到系统卷 /usr/libexec；配置文件写系统卷 /private/var/db（随 firmlink 搬进 Data）。
纯 arm64 的 dylib（akd 经 as_arm64_process 按 arm64 进程跑）。相关：[[macos12-appleid-baa-mobileactivationd]]。
"""
import hashlib
import json
import plistlib
import shutil
import subprocess
from pathlib import Path

from core.context import REPO
from patches.system.macos12.impl.rootfs import ios_binary

SRC = Path(REPO) / "tools/akd_identity/akid.m"
DYLIB_PATH = "/usr/libexec/refract-akid.dylib"
DYLIB_REL = "usr/libexec/refract-akid.dylib"
AKD_REL = "System/Library/PrivateFrameworks/AuthKit.framework/Versions/A/Support/akd"
CONFIG = "/mnt6/private/var/db/refract-akd-identity.plist"
IDENTITY = {"model": "J81AP"}


def akd(data):
    ios_binary.insert_weak_dylib(data, DYLIB_PATH, "akd")


FIXUPS = {AKD_REL: akd}


def build(ctx):
    """返回 (覆盖系统卷的目录, [cdhash])；按源码和本文件的哈希缓存。"""
    from core import log
    root = Path(ctx.wk("macos-akd/layer"))
    report = root.parent / "layer.json"
    digest = hashlib.sha256(SRC.read_bytes() + Path(__file__).read_bytes()).hexdigest()
    if root.exists() and report.exists() and json.loads(report.read_text())["src"] == digest:
        return root, json.loads(report.read_text())["cdhashes"]
    if root.exists():
        shutil.rmtree(root)
    dylib = root / DYLIB_REL
    dylib.parent.mkdir(parents=True)
    sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                         text=True).stdout.strip()
    # A8X 没有 LSE、PAC、fp16 运算：按 A8 生成代码（同 t7001 ipados.CLANG_A8；系统层不反向 import 机型层）
    subprocess.run(["clang", "-isysroot", sdk, "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0",
                    "-O1", "-fobjc-arc",
                    "-dynamiclib", "-install_name", DYLIB_PATH, str(SRC), "-framework", "Foundation",
                    "-o", str(dylib)], check=True)
    dylib.chmod(0o755)
    cdhashes = [ios_binary.sign(dylib, identifier="com.refract.akid")]
    for d in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        d.chmod(0o755)
    report.write_text(json.dumps({"src": digest, "cdhashes": cdhashes}) + "\n")
    log.log(f"akd 身份层：refract-akid.dylib {cdhashes[0]}")
    return root, cdhashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]


def install(ctx):
    layer, _ = build(ctx)
    ctx.ssh.deploy_path(str(layer), "/mnt6", uid=0, gid=0)
    ctx.ssh.sh(f"mkdir -p /mnt6/private/var/db && cat > {CONFIG} && /usr/sbin/chown 0:0 {CONFIG} && chmod 644 {CONFIG}",
               data=plistlib.dumps(IDENTITY))
