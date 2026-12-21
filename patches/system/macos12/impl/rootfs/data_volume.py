"""macOS 加密 Data 用到的两件东西：ramdisk 上设 firmlink 的工具，开机挂上 Data 后加载 systembag 的包装。

firmlink：ramdisk 的 GNU tar 不带扩展属性，IPSW 系统卷目录上的 com.apple.fs.firmlink 铺卷时丢了；
APFS 不让 setxattr 直接写，tools/firmlinks 走 FSIOC_FIRMLINK_CTL（要求卷 role 已是 System）。

systembag：macOS 的 keybagd --init 是空壳，Data 的类密钥只能照 iOS 的路子由 systembag 提供。
launchd 的 mount-phase-2 调 `apfs_boot_util 2` 把 Data 挂到 /System/Volumes/Data；原程序改名，
原位放一个脚本：先跑原程序，参数是 2 且 Data 上有 keybags/systembag.kb 时，再用 create_systembag 的
macOS 版（macos12-21G115，按 macOS DSC 的 MobileKeyBag 偏移）--load 加载。加载器在系统卷 /usr/libexec，
不在 firmlink 目录里，并入 TrustCache。
"""
import json
import shutil
import sys
from pathlib import Path

from core import log
from core.context import REPO
from patches.system.macos12.impl.rootfs import ios_binary

BOOT_UTIL = "System/Library/Filesystems/apfs.fs/Contents/Resources/apfs_boot_util"
BOOT_UTIL_ORIG = BOOT_UTIL + ".refract-orig"
LOADER = "usr/libexec/refract-systembag"
# 不能写 Data：加载前类密钥还没有，在 Data 上建文件 AKS new_key 失败（e00002e2），重定向失败 sh 就不执行加载器
LOG = "/dev/console"
FIRMLINKS_SRC = Path(REPO) / "tools/firmlinks/refract-firmlinks.c"

WRAPPER = f"""#!/bin/sh
# Refract：Data 挂上后加载 systembag（patches/system/macos12/impl/rootfs/data_volume.py）
/{BOOT_UTIL_ORIG} "$@"
rc=$?
if [ "$1" = 2 ] && [ -s /System/Volumes/Data/keybags/systembag.kb ]; then
    /{LOADER} --load /System/Volumes/Data >> {LOG} 2>&1
    echo "refract-systembag rc=$?" >> {LOG}
fi
exit $rc
"""


def build_firmlinks(ctx):
    """ramdisk 上跑的 firmlink 工具（iOS 平台）。"""
    from core.iosbuild import build_macho
    from core.tools import run
    if sys.platform != "darwin":
        log.die("firmlink 工具需要在 macOS 上编译（iOS SDK 的 xattr 头）")
    output = Path(ctx.wk("macos-data/refract-firmlinks"))
    build_macho(FIRMLINKS_SRC, output, min_version="12.0", optimize="-O2")
    run(["codesign", "-s", "-", "-f", "--entitlements", str(FIRMLINKS_SRC.with_suffix(".entitlements")),
         str(output)])
    return output


def build(ctx):
    """返回 (覆盖到系统卷的目录, [cdhash])；加载器 4K 页重签。TrustCache 和安装各调一次，结果复用。"""
    from patches.lib.systembag import build_helper
    import hashlib
    root = Path(ctx.wk("macos-data/layer"))
    report = root.parent / "layer.json"
    # 加载器源码 / 权限 / 构建参数变了要重编（之前只看 layer.json 在不在，改了 create_systembag.c 也沿用旧二进制）
    sources = [Path(REPO) / "tools/systembag/create_systembag.c",
               Path(REPO) / "tools/systembag/create_systembag.entitlements",
               Path(REPO) / "patches/lib/systembag.py", Path(__file__)]
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()
    cached = json.loads(report.read_text()) if report.exists() else {}
    if root.exists() and cached.get("src") == digest:
        cdhashes = cached["cdhashes"]
    else:
        if root.exists():
            shutil.rmtree(root)
        loader = root / LOADER
        loader.parent.mkdir(parents=True)
        shutil.copyfile(build_helper(ctx, "macos12-21G115"), loader)
        loader.chmod(0o755)
        entitlements = (Path(REPO) / "tools/systembag/create_systembag.entitlements").read_bytes()
        cdhashes = [ios_binary.sign(loader, entitlements, identifier="com.refract.systembag")]
        loader.with_name(loader.name + ".entitlements").unlink()
        report.write_text(json.dumps({"src": digest, "cdhashes": cdhashes}) + "\n")
    wrapper = root / BOOT_UTIL                    # 脚本不进 TrustCache，每次按当前内容重写
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(WRAPPER)
    wrapper.chmod(0o755)
    return root, cdhashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
