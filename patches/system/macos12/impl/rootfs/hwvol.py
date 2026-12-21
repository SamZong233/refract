"""refract-hwvol（hwvol.c）：事件驱动地保持 Hardware 卷挂在 /System/Volumes/Hardware（launchd 配置见 firstboot.hardware_volume）。

按源码与本文件的哈希缓存；cdhash 并入信任缓存（trustcache.build 的系统层模块表）。
"""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

from patches.system.macos12.impl.rootfs import ios_binary

SRC = Path(__file__).with_name("hwvol.c")
BINARY = "/usr/libexec/refract-hwvol"
# A8X 没有 LSE、PAC、fp16 运算：按 A8 生成代码（同 t7001 ipados.CLANG_A8；系统层不反向 import 机型层）
CLANG = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]


def build(ctx):
    """返回 (覆盖系统卷的目录, [cdhash])。"""
    root = Path(ctx.wk("macos-hwvol/layer"))
    report = root.parent / "layer.json"
    digest = hashlib.sha256(SRC.read_bytes() + Path(__file__).read_bytes()).hexdigest()
    if root.exists() and report.exists() and json.loads(report.read_text())["src"] == digest:
        return root, json.loads(report.read_text())["cdhashes"]
    if root.exists():
        shutil.rmtree(root)
    binary = root / BINARY.lstrip("/")
    binary.parent.mkdir(parents=True)
    sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                         text=True).stdout.strip()
    subprocess.run([*CLANG, "-isysroot", sdk, str(SRC), "-o", str(binary)], check=True)
    binary.chmod(0o755)
    cdhashes = [ios_binary.sign(binary, identifier="com.refract.hwvol")]
    for d in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        d.chmod(0o755)
    report.write_text(json.dumps({"src": digest, "cdhashes": cdhashes}) + "\n")
    return root, cdhashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]


def install(ctx):
    layer, _ = build(ctx)
    ctx.ssh.deploy_path(str(layer), "/mnt6", uid=0, gid=0)
