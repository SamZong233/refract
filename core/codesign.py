# -*- coding: utf-8 -*-
"""Make the Linux codesign shim available to subprocess-based patches."""
import os
from pathlib import Path
import platform
import sys

REPO = Path(__file__).resolve().parents[1]


def ensure_path():
    """Prepend repo tools to PATH on Linux so bare `codesign` resolves locally.

    macOS keeps using /usr/bin/codesign, and the shim itself delegates Mach-O
    work to the pinned Linux ldid binary built by tools/build_ldid.py.
    """
    if not sys.platform.startswith("linux"):
        return

    directories = [
        REPO / "tools" / "vendor" / "linux" / platform.machine(),
        REPO / "tools",
    ]
    current = os.environ.get("PATH", "").split(os.pathsep)
    prepend = []
    from . import vendor
    for directory in directories:
        if not directory.is_dir():
            continue
        # 放进 PATH 之前核对 tools/vendor 里的预编译二进制（ldid 等以 root 运行）
        for item in sorted(directory.iterdir()) if directory.is_relative_to(vendor.VENDOR) else ():
            if item.is_file() and os.access(item, os.X_OK):
                try:
                    vendor.verify(item)
                except vendor.VendorError as exc:
                    raise SystemExit(str(exc))
        text = str(directory)
        if text not in current and text not in prepend:
            prepend.append(text)
    if prepend:
        os.environ["PATH"] = os.pathsep.join(prepend + current)
