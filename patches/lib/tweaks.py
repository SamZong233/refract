"""各版本共用的 tweak 注入底料（搬 palera1n systemhook 的核心逻辑）。

- build_systemhook(work, jb_prefix, sign)：编译 tools/refract-systemhook（DYLD_INTERPOSE 钩
  posix_spawn 传播 DYLD_INSERT，按进程 Filter 懒加载 <jb_prefix>/usr/lib/TweakInject 下的
  tweak，refract_safe=1 时惰性），4K 签名。jb_prefix：rootless="/var/jb"，rootful=""。
- stage_ellekit(work, jb_prefix, sign)：从已固定校验的 palera1n binpack 取 libellekit.dylib
  与 CydiaSubstrate，重定 install id 到 <jb_prefix> 下，4K 重签。
- patch_launchd(stock)：给 /sbin/launchd 插 LC_LOAD_WEAK_DYLIB → SYSTEMHOOK_SYS（System 卷，
  launchd 加载时即可用），返回打补丁后的字节；弱加载保证 systemhook 缺失/坏了 launchd 照常起。
  已插过会报错；部署前用 has_systemhook(data) 判断，重跑 finalize 时跳过。

systemhook 放 System 卷 SYSTEMHOOK_SYS；ellekit/TweakInject 放 <jb_prefix>（rootless 在
Data 的 /var/jb，rootful 在 System 根）。设备 bootargs 带 amfi_get_out_of_my_way=1，
ad-hoc 签名的注入件与被改的 launchd 均可加载。
"""
import struct
import subprocess
from pathlib import Path

REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
SRC = REPO / "tools/refract-systemhook/systemhook.c"
SYSTEMHOOK_SYS = "usr/lib/refract-systemhook.dylib"       # System 卷路径（= 注入路径）
LC_LOAD_WEAK_DYLIB = 0x80000018

# ellekit 运行时：binpack 内路径 → 目标相对 <jb_prefix> 的路径 → install id 相对路径（None=不改 id）
ELLEKIT = [
    ("usr/lib/libellekit.dylib", "usr/lib/libellekit.dylib", "usr/lib/libellekit.dylib"),
    ("Library/Frameworks/CydiaSubstrate.framework/CydiaSubstrate",
     "Library/Frameworks/CydiaSubstrate.framework/CydiaSubstrate",
     "Library/Frameworks/CydiaSubstrate.framework/CydiaSubstrate"),
]


def _iphoneos_sdk():
    sdk = subprocess.run(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], capture_output=True, text=True)
    if sdk.returncode:
        raise RuntimeError("refract-systemhook 需要 iPhoneOS SDK（依赖 CoreFoundation）；此补丁只在 macOS 构建主机构建")
    return sdk.stdout.strip()


def build_systemhook(work, jb_prefix, sign):
    """编译 + 4K 签名 systemhook。jb_prefix 决定 tweak 目录前缀（rootless /var/jb，rootful 空）。"""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    out = work / "refract-systemhook.dylib"
    subprocess.run(["clang", "-arch", "arm64", "-isysroot", _iphoneos_sdk(),
                    "-miphoneos-version-min=14.0", "-dynamiclib", "-O2", "-Wall",
                    "-framework", "CoreFoundation", "-install_name", "/" + SYSTEMHOOK_SYS,
                    f'-DJB_PREFIX="{jb_prefix}"', "-Wl,-not_for_dyld_shared_cache",
                    str(SRC), "-o", str(out)], check=True, capture_output=True)
    return out, sign(out)


def stage_ellekit(work, jb_prefix, sign):
    """从 binpack 取 ellekit 运行时，重定 id 到 <jb_prefix>，4K 重签。返回 [(本地路径, 相对路径)]。"""
    from patches.lib.palera1n_upstream import artifacts
    work = Path(work)
    staged = []
    with artifacts.binpack_volume(work) as volume:
        for src_rel, dst_rel, id_rel in ELLEKIT:
            local = work / "ellekit" / dst_rel
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes((volume / src_rel).read_bytes())
            if id_rel is not None:
                subprocess.run(["install_name_tool", "-id", f"{jb_prefix}/{id_rel}", str(local)],
                               check=True, capture_output=True)
                sign(local)
            staged.append((local, dst_rel))
    return staged


def has_systemhook(data):
    """launchd 里是否已有指向 systemhook 的 LC_LOAD_WEAK_DYLIB（上次 finalize 已打过）。"""
    if len(data) < 32 or struct.unpack_from("<I", data, 0)[0] != 0xFEEDFACF:
        raise ValueError("launchd 不是 arm64 Mach-O")
    ncmds, = struct.unpack_from("<I", data, 16)
    name = b"/" + SYSTEMHOOK_SYS.encode()
    off = 32
    for _ in range(ncmds):
        cmd, cs = struct.unpack_from("<II", data, off)
        if cmd == LC_LOAD_WEAK_DYLIB and name in data[off:off + cs]:
            return True
        off += cs
    return False


def patch_launchd(stock):
    """给 launchd 插 LC_LOAD_WEAK_DYLIB → systemhook；返回打补丁后的字节（未签名）。"""
    data = bytearray(stock)
    if struct.unpack_from("<I", data, 0)[0] != 0xFEEDFACF:
        raise ValueError("launchd 不是 arm64 Mach-O")
    ncmds, sizeofcmds = struct.unpack_from("<II", data, 16)
    name = b"/" + SYSTEMHOOK_SYS.encode() + b"\0"
    cmdsize = (24 + len(name) + 7) // 8 * 8
    off, first = 32, 1 << 60
    for _ in range(ncmds):
        cmd, cs = struct.unpack_from("<II", data, off)
        if cmd == LC_LOAD_WEAK_DYLIB and name.rstrip(b"\0") in data[off:off + cs]:
            raise ValueError("launchd 已插入 systemhook（重复构建？）")
        if cmd == 0x19:
            nsects, = struct.unpack_from("<I", data, off + 64)
            so = off + 72
            for _ in range(nsects):
                o, = struct.unpack_from("<I", data, so + 48)
                if o:
                    first = min(first, o)
                so += 80
        off += cs
    at = 32 + sizeofcmds
    if at + cmdsize > first:
        raise ValueError("launchd load command 区空间不足")
    if any(data[at:at + cmdsize]):
        raise ValueError("launchd 插入位置不是零 padding")
    payload = struct.pack("<IIIIII", LC_LOAD_WEAK_DYLIB, cmdsize, 24, 0, 0, 0) + name
    data[at:at + cmdsize] = payload + b"\0" * (cmdsize - len(payload))
    struct.pack_into("<II", data, 16, ncmds + 1, sizeofcmds + cmdsize)
    return bytes(data)
