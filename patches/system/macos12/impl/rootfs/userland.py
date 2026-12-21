"""macOS 12 arm64e 用户态 → 主机上生成改写层（DSC 与全部 arm64e Mach-O），再整体覆盖到 System。

系统卷先按 excluded() 去掉 x86/Rosetta 缓存、Mac 硬件专用的 kext/驱动/固件写入，改写层随后覆盖；
改写前是透明压缩的文件，改写后压回原类型（系统卷全是 LZVN），写入时由 core/decmpfs 原样搬运；
改写后的文件全部写进 cdhashes.txt，由 impl/rootfs/trustcache 并入 TrustCache。

本组与设备无关：设备的 ports 把 "system/macos12" 加进 patch_groups，写 kernel_family（借哪个 iOS
内核）和 source_profiles["mac"]，再补一个设备自己的 finalize（固件/Preboot + firstboot）。
设备侧的例子见 ports/j81.py 与 patches/device/t7001/macos12。
内核侧见 patches/system/macos12/kc。
"""
import functools
import importlib
import json
import os
import shutil
import stat
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from struct import error as struct_error

from core import decmpfs, log
from patches.lib import arm64e
from patches.system.macos12.impl.rootfs import akd_identity, apsd, biometrickit, coremedia, diskarbitration, fips, ios_storage, metal, mobileactivationd, oobe_keyboard, securityd, skylight, touchid_enroll, touchid_unlock, universal_control

DYLD = "System/Library/dyld"
DSC = "dyld_shared_cache_arm64e"

# 不写入设备的目录（相对系统卷根）。dyld 整目录由改写层提供 arm64e 那份。
EXCLUDE = (
    DYLD,
    "System/Library/KernelCollections",     # 内核用 iOS 的
    "System/Library/Kernels",
    "usr/standalone",                       # T2/iBridge 固件、Intel EFI 启动文件
    "usr/share/firmware",                   # Mac 的 Wi-Fi/蓝牙/触控板固件（iPad 的由设备层从 iOS 带）
    "usr/libexec/firmwarecheckers",         # Intel EFI 校验
)

MAGICS = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


def out_dir(ctx):
    return Path(ctx.wk("macos-userland"))


EXT = "System/Library/Extensions"
# Mac 显卡（AMD/Intel/Apple Silicon/虚拟机）的用户态驱动，A8 用不上
GPU_DRIVERS = ("AMD", "AppleIntel", "AGX", "AppleParavirtGPU")


# 用户态要读其 Resources 的 kext：IOMedia 的 IOMediaIcon 指向 IOStorageFamily 的 Internal/External/Removable.icns，
# 磁盘工具、"关于本机 → 储存空间"按 bundle id 找这个 kext 取图标，没有就不显示磁盘图标。
RESOURCE_KEXTS = ("IOStorageFamily.kext",)


@functools.lru_cache(maxsize=None)
def _kext_useful(src, kext):
    """kext 的内核二进制在 iOS 内核下没用；只有 PlugIns 里带用户态插件（非 .kext）、或资源被用户态读的要留。"""
    if os.path.basename(kext) in RESOURCE_KEXTS:
        return True
    plugins = os.path.join(src, kext, "Contents", "PlugIns")
    return os.path.isdir(plugins) and any(not n.endswith(".kext") for n in os.listdir(plugins))


def excluded(rel, src):
    if any(rel == e or rel.startswith(e + "/") for e in EXCLUDE):
        return True
    if not rel.startswith(EXT + "/"):
        return False
    top, *inner = rel[len(EXT) + 1:].split("/")
    if not top.endswith(".kext"):
        return top.startswith(GPU_DRIVERS)
    if not _kext_useful(str(src), f"{EXT}/{top}"):
        return True
    # 留下的 kext 也去掉内核二进制和子 kext
    return inner[:2] == ["Contents", "MacOS"] or \
        (inner[:2] == ["Contents", "PlugIns"] and len(inner) > 2 and inner[2].endswith(".kext"))


def _ext_paths(src):
    """Extensions 里要写的条目：整块的 bundle/plugin；留下的 kext 逐项展开到 Contents/PlugIns/*。"""
    out = []
    for top in sorted(os.listdir(os.path.join(src, EXT))):
        rel = f"{EXT}/{top}"
        if excluded(rel, src):
            continue
        if not top.endswith(".kext"):
            out.append(rel)
            continue
        for name in sorted(os.listdir(os.path.join(src, rel, "Contents"))):
            sub = f"{rel}/Contents/{name}"
            if excluded(sub, src):
                continue
            if name == "PlugIns":
                out += [f"{sub}/{n}" for n in sorted(os.listdir(os.path.join(src, sub)))
                        if not excluded(f"{sub}/{n}", src)]
            else:
                out.append(sub)
    return out


def _dsc(src, out, extra=()):
    dst = out / DYLD
    dst.mkdir(parents=True, exist_ok=True)
    names = _dsc_names(src)
    for name in names:
        (dst / name).unlink(missing_ok=True)          # 刷新时覆盖旧层：先删，不依赖原文件权限
        shutil.copyfile(src / DYLD / name, dst / name)
    paths = [str(dst / n) for n in names]
    stats = arm64e.dsc_rewrite(paths)
    reports = {}
    for module in _dsc_modules(extra):
        module.apply(paths)
        # 补丁模块可选地留下本次的统计（如 lse_tramp 的跳板放置率），写进 macos-userland.json 的 dsc.patch_reports
        report = getattr(module, "last_report", None)
        if report is not None:
            reports[module.__name__.rsplit(".", 1)[-1]] = report
    if reports:
        stats["patch_reports"] = reports
    hashes = [arm64e.dsc_resign(p).hex() for p in paths]
    mismatch = [f"{DYLD}/{n}" for n in names if not _recompress(src / DYLD / n, dst / n)]
    return stats, hashes, mismatch


def _dsc_modules(extra):
    """DSC 补丁模块：系统层的，加设备层的（ports 的 dsc_patches）。每次都在刚从原版拷来、改写过的缓存上按顺序打
    （补丁变了整套重做，见 _refresh），不依赖"已打过的跳过"。"""
    return [skylight, metal, coremedia, universal_control, *(importlib.import_module(m) for m in extra)]


def _dsc_names(src):
    return sorted(p.name for p in (src / DYLD).iterdir()
                  if p.name.startswith(DSC) and not p.name.endswith((".map", ".symbols")))


def _recompress(origin, target):
    """原文件是透明压缩的就把改写结果压回去（ditto 在 Apple Silicon 主机上出 LZVN，类型 8）；
    原本未压缩的保持原样。返回压缩类型是否与原文件一致。"""
    want = decmpfs.kind(origin)
    if not want:
        return True
    tmp = target.with_name(target.name + ".afsc")
    subprocess.run(["ditto", "--hfsCompression", str(target), str(tmp)], check=True)
    os.replace(tmp, target)
    return decmpfs.kind(target) == want


# macOS 权限 → iOS 内核（沙盒平台策略）认的同义权限
IOS_ENTITLEMENTS = {
    "com.apple.rootless.restricted-block-devices": "com.apple.private.security.disk-device-access",
}


# 按路径的定点修补（改写前、原 arm64e 切片上做）
FIXUPS = {**akd_identity.FIXUPS, **apsd.FIXUPS, **ios_storage.FIXUPS, **fips.FIXUPS, **securityd.FIXUPS, **mobileactivationd.FIXUPS,
          **biometrickit.FIXUPS, **touchid_unlock.FIXUPS, **oobe_keyboard.FIXUPS, **touchid_enroll.FIXUPS,
          **diskarbitration.FIXUPS}


def _machos(src):
    for root, dirs, files in os.walk(src):
        rel_root = os.path.relpath(root, src)
        rel_root = "" if rel_root == "." else rel_root
        dirs[:] = [d for d in dirs if not excluded(os.path.join(rel_root, d), src)]
        for name in files:
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size < 4096:
                continue
            with open(path, "rb") as f:
                if f.read(4) in MAGICS:
                    yield os.path.join(rel_root, name), st


def _one(src, out, rel, st):
    data = arm64e.thin_arm64e((src / rel).read_bytes())
    if data is None:
        return rel, None, None, True
    fixup = FIXUPS.get(rel)
    if fixup:
        fixup(data)
    stats, hashes = arm64e.macho_rewrite(data, IOS_ENTITLEMENTS)
    target = out / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    os.chmod(target, stat.S_IMODE(st.st_mode))
    return rel, stats, hashes, _recompress(src / rel, target)


# SSH 登录用的 sshd 副本：带 rootless.install(.heritable)，会话及子进程能改带 restricted 标志的系统文件
# （rootless-init 开机给 /System、/usr 等打标志，ramdisk 改不动）。启动见 firstboot。
SSHD = ("usr/sbin/sshd", "usr/local/libexec/refract-sshd")
ROOTLESS = ["com.apple.rootless.install", "com.apple.rootless.install.heritable"]


def _rootless_sshd(out):
    data = bytearray((out / SSHD[0]).read_bytes())
    arm64e.add_entitlements(data, ROOTLESS)
    hashes = arm64e.rehash_macho(data)
    target = out / SSHD[1]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    os.chmod(target, 0o755)
    return [(h.hex(), kind) for h, kind in hashes]


PROFILES = "System/Library/Sandbox/Profiles"


def _lowercase_profiles(src, out):
    """命名沙盒配置补一份全小写副本。

    Mac 系统卷不分大小写，代码里常按小写名 sandbox_init（如 ScopedBookmarkAgent 用
    com.apple.scopedbookmarkagent，文件是 com.apple.ScopedBookmarkAgent.sb）；这里的卷区分大小写，
    找不到配置就 EX_CONFIG 退出，等它的 photolibraryd、关于本机"储存空间"一路卡死。
    """
    names = {p.name for p in (src / PROFILES).iterdir()}
    (out / PROFILES).mkdir(parents=True, exist_ok=True)
    for name in names:
        if name.lower() != name and name.lower() not in names:
            shutil.copyfile(src / PROFILES / name, out / PROFILES / name.lower())


def _digest(modules):
    """补丁模块源码哈希：补丁增改后缓存层要跟着更新。"""
    import hashlib
    files = sorted({m.__file__ for m in modules})
    return hashlib.sha256(b"".join(Path(f).read_bytes() for f in files)).hexdigest()


def _stable_repr(value, depth=0):
    """常量的确定性表示（跨进程、跨机器不变）：标量、元组/列表、字典、集合（排序后）；其他类型（函数、正则、类等）返回 None。"""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return repr(value)
    if depth > 8:
        return None
    if isinstance(value, (tuple, list)):
        items = [_stable_repr(v, depth + 1) for v in value]
        return None if None in items else f"{type(value).__name__}({','.join(items)})"
    if isinstance(value, (set, frozenset)):
        items = [_stable_repr(v, depth + 1) for v in value]
        return None if None in items else f"set({','.join(sorted(items))})"
    if isinstance(value, dict):
        items = [(_stable_repr(k, depth + 1), _stable_repr(v, depth + 1)) for k, v in value.items()]
        if any(k is None or v is None for k, v in items):
            return None
        return f"dict({','.join(sorted(f'{k}:{v}' for k, v in items))})"
    return None


def _module_constants(module):
    """模块里全大写的公开常量（含从别处 import 进来的，如 native_rotation 的 DISPLAY_ROTATION、
    metal_compiler 的 MTLCOMPILER_31001）：它们的值定义在别的文件里（ipados.py），只哈希补丁模块源码看不到改动。"""
    parts = []
    for name in sorted(vars(module)):
        if name.startswith("_") or not name.isupper():
            continue
        text = _stable_repr(vars(module)[name])
        if text is not None:
            parts.append(f"{name}={text}")
    return "\n".join(parts).encode()


def _dsc_digest(extra):
    """DSC 部分的标记：补丁模块，加上它们共用的改写/打补丁代码（arm64e.dsc_rewrite、dyld_cache.patch_words），
    再加上各补丁模块用到的常量值（_module_constants）：改 ipados.DISPLAY_ROTATION、MTLCOMPILER_31001 这类定义在
    别处的值也要整套重做 DSC，否则屏幕方向（SkyLight 开机角度）与触摸/iBEC 不一致、Metal 指向旧的编译器路径。
    只取值、不取定义它们的整个源文件（ipados.py 改别的东西不必重做 DSC）；模块已由 _dsc_modules 导入，这里不新增导入。"""
    import hashlib
    from patches.lib import dyld_cache
    modules = _dsc_modules(extra)
    h = hashlib.sha256(_digest([*modules, arm64e, dyld_cache]).encode())
    for module in modules:
        h.update(module.__name__.encode() + b"\0" + _module_constants(module) + b"\0")
    return h.hexdigest()


def _fixup_modules():
    import sys
    return [sys.modules[f.__module__] for f in FIXUPS.values()]


def _dsc_cdhash(path):
    """已签好的子缓存当前的 cdhash20（只读，不重签）：SuperBlob 里 CodeDirectory 的 sha256 前 20 字节。"""
    import hashlib
    import struct
    with open(path, "rb") as f:
        off, size = struct.unpack_from("<QQ", f.read(0x40), 0x28)
        f.seek(off)
        sb = f.read(size)
    _, _, count = struct.unpack_from(">III", sb)
    for i in range(count):
        typ, o = struct.unpack_from(">II", sb, 12 + i * 8)
        if typ == 0:
            return hashlib.sha256(sb[o:o + struct.unpack_from(">I", sb, o + 4)[0]]).digest()[:20]
    raise ValueError(f"{path}: 没有 CodeDirectory")


def _macho_cdhashes(path):
    """层里已签好的薄 Mach-O 当前的 [cdhash20]（在副本上算，签名本就对时不改动任何字节）。"""
    try:
        return [h for h, _ in arm64e.rehash_macho(bytearray(Path(path).read_bytes()))]
    except (OSError, ValueError, struct_error):
        return []


def _refresh(src, out, report, extra):
    """缓存层复用时，补丁变了只更新相关文件：FIXUPS 的文件从原版重写；DSC 补丁有变则整套 DSC 从原版重做
    （拷原版 → dsc_rewrite → 全部补丁模块 → 重签 → 压回），不在已打过的缓存上补打——否则改过的跳板/跳转
    （lse_tramp、gl_renderer 等）已经不是原指令，不会按新代码重新生成。
    被替换文件的旧 cdhash 从清单里删掉（每个旧文件删一次，同内容的别的文件不受影响），新的追加。"""
    info = json.loads(report.read_text())
    rows, stale = [], []
    digest = _digest(_fixup_modules())
    if info.get("fixups") != digest:
        rels = sorted(set(FIXUPS) | set(info.get("fixup_files", ())))   # 撤掉的修补也要从原版还原
        changed = 0
        for rel in rels:
            if (src / rel).exists():
                old = [h.hex() for h in _macho_cdhashes(out / rel)] if (out / rel).exists() else []
                stale += old
                (out / rel).unlink(missing_ok=True)      # 层里的可执行文件多是只读权限，不能原地覆盖
                new = [(h.hex(), kind) for h, kind in _one(src, out, rel, os.lstat(src / rel))[2]]
                rows += new
                changed += sorted(old) != sorted(h for h, _ in new)
        info["fixups"], info["fixup_files"] = digest, sorted(FIXUPS)
        # 只有产物真的变了才报“有变”：补丁模块改了注释等不影响字节时，重写结果与原来一致
        if changed:
            log.log(f"用户态改写层：Mach-O 修补有变，从原版重写 {len(rels)} 个文件，其中 {changed} 个内容变了")
        else:
            log.log(f"用户态改写层：修补模块有改动，从原版重写 {len(rels)} 个文件，内容与原来一致")
    digest = _dsc_digest(extra)
    if info.get("dsc_patches") != digest:
        old = []
        for n in _dsc_names(src):
            try:
                old.append(_dsc_cdhash(out / DYLD / n).hex())
            except (OSError, ValueError, struct_error):   # 不存在或上次中途失败：没有可删的旧条目
                pass
        stale += old
        dsc_stats, hashes, mismatch = _dsc(src, out, extra)
        rows += [(h, 2) for h in hashes]
        info["dsc"] = dsc_stats
        info["compression_mismatch"] = sorted(
            [r for r in info.get("compression_mismatch", ()) if not r.startswith(DYLD + "/")] + mismatch)
        info["dsc_patches"] = digest
        changed = len(set(hashes) - set(old))
        if changed:
            log.log(f"用户态改写层：DSC 补丁有变，从原版重做 {len(hashes)} 个子缓存并重签，其中 {changed} 个内容变了")
        else:
            log.log(f"用户态改写层：DSC 补丁模块有改动，从原版重做 {len(hashes)} 个子缓存，内容与原来一致")
    if rows or stale:
        cdhashes = out.parent / "macos-cdhashes.txt"
        drop = Counter(stale)
        kept = []
        for line in cdhashes.read_text().splitlines():
            h = line.split()[0] if line.strip() else ""
            if drop.get(h, 0) > 0:
                drop[h] -= 1
                continue
            kept.append(line + "\n")
        cdhashes.write_text("".join(kept) + "".join(f"{h} {k}\n" for h, k in rows))
    report.write_text(json.dumps(info, ensure_ascii=False, indent=1))


def build(ctx):
    """返回改写层目录；已生成则复用（修补变了只重写被修补的文件）。"""
    out = out_dir(ctx)
    report = out.parent / "macos-userland.json"
    src = Path(ctx.mount_userland())
    if report.exists():
        _refresh(src, out, report, ctx.t.get("dsc_patches", ()))
        _lowercase_profiles(src, out)
        return out
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    log.log("改写 arm64e dyld shared cache…")
    dsc_stats, hashes, mismatch = _dsc(src, out, ctx.t.get("dsc_patches", ()))
    log.log("改写 arm64e Mach-O…")
    total, skipped = {}, []
    rows = [(h, 2) for h in hashes]
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        for rel, stats, cds, same in pool.map(lambda item: _one(src, out, *item), _machos(src)):
            if stats is None:
                skipped.append(rel)
                continue
            if not same:
                mismatch.append(rel)
            arm64e.merge(total, stats)
            total["files"] = total.get("files", 0) + 1
            rows += [(h.hex(), kind) for h, kind in cds]
    rows += _rootless_sshd(out)
    _lowercase_profiles(src, out)
    (out.parent / "macos-cdhashes.txt").write_text("".join(f"{h} {k}\n" for h, k in rows))
    report.write_text(json.dumps({"dsc": dsc_stats, "machos": total, "x86_only": skipped,
                                  "compression_mismatch": mismatch, "fixups": _digest(_fixup_modules()),
                                  "fixup_files": sorted(FIXUPS),
                                  "dsc_patches": _dsc_digest(ctx.t.get("dsc_patches", ()))},
                                 ensure_ascii=False, indent=1))
    log.log(f"改写完成：DSC {dsc_stats['images']} 个镜像，Mach-O {total.get('files', 0)} 个，"
            f"无 arm64e 切片 {len(skipped)} 个，压缩类型与原文件不同 {len(mismatch)} 个")
    return out


def x86_only(ctx):
    """改写层报告里没有 arm64e 切片的 Mach-O（Intel Mac 专用，Rosetta 在 A8 上跑不起来）。"""
    report = out_dir(ctx).parent / "macos-userland.json"
    return set(json.loads(report.read_text())["x86_only"])


def _files_except(src, rel, skip):
    """目录 rel 下除 skip 以外的文件与符号链接（相对 src）。"""
    out = []
    for root, dirs, files in os.walk(os.path.join(src, rel)):
        base = os.path.relpath(root, src)
        out += [os.path.join(base, d) for d in dirs if os.path.islink(os.path.join(root, d))]
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        out += [os.path.join(base, f) for f in files if os.path.join(base, f) not in skip]
    return out


def deploy_base(ctx, session, src, dest, skip=()):
    """按 excluded() 与 skip（逐个文件）写入系统卷：含排除项的目录逐层展开，其余条目收齐后一次流式写入。"""
    skip = set(skip)
    expand = set()
    for e in (*EXCLUDE, *skip):
        parts = e.split("/")
        expand.update("/".join(parts[:i]) for i in range(1, len(parts)))
    paths = []

    def walk(rel):
        here = os.path.join(src, rel) if rel else src
        for name in sorted(os.listdir(here)):
            child = os.path.join(rel, name) if rel else name
            if child in skip or excluded(child, src):
                continue
            path = os.path.join(src, child)
            if child == EXT:
                for p in _ext_paths(src):
                    hit = [s for s in skip if s == p or s.startswith(p + "/")]
                    if not hit:
                        paths.append(p)
                    elif p not in skip:              # bundle 里只有个别文件被覆盖/x86：其余（Info.plist 等）照写
                        paths.extend(_files_except(src, p, skip))
            elif child in expand and os.path.isdir(path) and not os.path.islink(path):
                walk(child)
            else:
                paths.append(child)
    walk("")
    session.deploy_relative_paths(src, paths, dest)
