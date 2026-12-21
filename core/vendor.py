# -*- coding: utf-8 -*-
"""tools/vendor/ 里随仓库提交的预编译 Linux 二进制（apfs-fuse、ldid、usbmuxd）的 SHA-256 清单与校验。

这些二进制会以 root 运行：执行或放进 PATH 之前必须和下面的清单一致。
清单按提交进仓库的文件算出（git cat-file blob HEAD:<路径> | sha256sum）；换二进制时同步更新这里和 tools/UPSTREAM.md。
本机用 tools/build_apfs_fuse.py / build_ldid.py 从固定 commit 重新构建的，构建脚本把产物哈希记进
tools/bin/vendor-built.json（不入库），同样放行。只用标准库：tools/ 下的构建脚本也会导入。
"""
import hashlib
import json
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VENDOR = REPO / "tools" / "vendor"
LOCAL_BUILDS = REPO / "tools" / "bin" / "vendor-built.json"

# tools/vendor 下的相对路径 → SHA-256
MANIFEST = {
    "linux/x86_64/apfs-fuse": "fd497ea3631ad610846ae683bcdbfe31291b6ad0240d6146d572bad2ef1777b7",
    "linux/x86_64/ldid": "5ff5d547213b7a6bb1a8c5de38ca2a754eb13c206d5a1373a4e09b2e29285923",
    "linux/x86_64/usbmuxd-legacykit": "428b9ae3faa05bdf816266d5e280e83657d79823c3080acf45449e6470b4c16f",
}


class VendorError(Exception):
    pass


def _key(path):
    """tools/vendor 下的相对路径；不在 tools/vendor 下返回 None（用户自己指定的，不归这里校验）。"""
    try:
        return Path(os.path.abspath(path)).relative_to(VENDOR).as_posix()
    except ValueError:
        return None


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _local_builds():
    try:
        with open(LOCAL_BUILDS, encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return {}


def trusted(path):
    """tools/vendor 下的文件：哈希等于清单、或等于本机构建记录才可信。不在 tools/vendor 下的一律 True。"""
    key = _key(path)
    if key is None:
        return True
    if not os.path.isfile(path):
        return False
    actual = digest(path)
    return actual in (MANIFEST.get(key), _local_builds().get(key))


def verify(path):
    """不可信时抛 VendorError（带期望与实际哈希）。"""
    if trusted(path):
        return path
    key = _key(path)
    actual = digest(path) if os.path.isfile(path) else "缺失"
    raise VendorError(f"{path} 的 SHA-256 与清单不符（实际 {actual}，期望 {MANIFEST.get(key) or '无清单记录'}）："
                      "可能被替换或损坏，拒绝执行；git checkout 恢复，或用 tools/build_*.py 从源码重建")


def record_local_build(path):
    """构建脚本产出新二进制后调用：记下哈希，之后 verify 放行。"""
    key = _key(path)
    if key is None:
        return
    builds = _local_builds()
    builds[key] = digest(path)
    LOCAL_BUILDS.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOCAL_BUILDS.with_suffix(".tmp")
    tmp.write_text(json.dumps(builds, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, LOCAL_BUILDS)
