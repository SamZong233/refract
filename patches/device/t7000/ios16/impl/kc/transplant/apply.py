"""把施主 KC（iPhone 8 Plus 16.7.16）里的一个 kext 写进 tvOS 16.6 J42d KC。纯离线，只写 out_path。

    from patches.device.t7000.ios16.impl.kc.transplant.apply import transplant_kext
    report = transplant_kext(target_path, donor_path, bundle, out_path,
                             personalities=None, overrides=None)

  target_path   strip_tv（或其后任一步）输出的内核；施主侧可为 fat 单架构（会在 cache_dir 里缓存 thin）
  donor_path    施主 KC；8 Plus 用 donor_8plus()（首次从 IPSW 解出，缓存在 ipsw/cache/derived/ios16-20H392）
  bundle        要移植的 CFBundleIdentifier（目标里必须没有，施主里必须有）
  out_path      输出内核（与 target 等长，__PRELINK_INFO 大小不变）
  personalities None，或 {名字: {键: 值 | None} | None}：已有 personality 逐键合并（值为 None 删键），
                名字不存在则新建，整条为 None 则删除该 personality
  overrides     None，或 {施主地址: 目标地址}，优先级高于 transplant/core 的映射；
                core 报告 unresolved/ambiguous 的外部地址若不在 overrides 里则直接 ValueError
  drop_libraries 从 OSBundleLibraries 去掉的依赖（目标里没有、且只被不会实例化的类用到；引用靠 overrides 补）
  verified_weak 弱映射白名单（见 check_weak）：短签名 / anchor-gap 命中、同段非符号映射搬移量不一致
                默认直接 ValueError；只有人工核对过的条目可列进来。
                {施主地址: 理由} 放行单条弱命中，{(owner, segment): 理由} 放行搬移量不一致，
                {LEGACY_UNLISTED: 理由} 放行该 bundle 全部弱映射但打 stderr 警告（仅限严格检查前已发布的端口）
  返回 report（可 json 化）：layout / externals / code_references / slots / verify 等

放置规则
  __TEXT        复用 strip_tv 留下的头桩槽（__PRELINK_TEXT 链上、不属于任何 plist kext 的头），
                取 filesize >= 施主 __TEXT 的最小一个；新头的 __TEXT.filesize/vmsize 取槽的 filesize，
                于是 align64 步长不变、链不断，_PrelinkExecutableSize 同步改成它。
  __TEXT_EXEC   __PLK_TEXT_EXEC 里最合适（最小足够）的全零空隙
  __DATA_CONST  __PLK_DATA_CONST 里的全零空隙（保持只读）
  __DATA        __PRELINK_DATA 里的全零空隙
重定位沿用 patches/device/t7000/impl/kc/sn2400/port.py（relocate_code / kmod_plan / patch_plist）：
  kmod_info+0x9c 只写入重映射值、不进 KASLR 表，+0xb4/+0xbc 必须是施主槽；
  施主 KASLR 槽按段线性搬到新地址并追加到 _PrelinkLinkKASLROffsets；plist 元信息压缩、OSBundleRequired=Root。
写完后 verify() 会重新解析输出并独立复核（见该函数），任何一项不过都抛 ValueError。
"""
import json
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from copy import deepcopy
from pathlib import Path

import numpy as np

from patches.lib.kext_layout import _gaps, prelink_text_chain, verify_header_chain
from patches.lib.kernel import SPLIT_KEY, Kernel
from patches.device.t7000.impl.kc.sn2400 import port

from .core import KC, KERNEL, Resolver, imports, ldst_shift, mask_words

REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR_IPSW = REPO / "ipsw/iPhone_5.5_P3_16.7.16_20H392_Restore.ipsw"
DONOR_MEMBER = "kernelcache.release.iphone10"
DONOR_DIR = REPO / "ipsw/cache/derived/ios16-20H392/iphone10"
IMG4 = REPO / "tools/img4lib/img4"

DATA_SEGMENTS = ("__TEXT", "__TEXT_EXEC", "__DATA", "__DATA_CONST")
HOST_RULES = {                       # 施主段 -> 目标 host（按顺序尝试）
    "__TEXT_EXEC": ("__PLK_TEXT_EXEC",),
    "__DATA_CONST": ("__PLK_DATA_CONST", "__PRELINK_DATA"),   # 后者是 kc_expand 扩出的空间（15 同样这么放）
    "__DATA": ("__PRELINK_DATA",),
}
KERNEL_SECTION_HOSTS = ("__PRELINK_TEXT", "__PLK_TEXT_EXEC", "__PRELINK_DATA", "__PLK_DATA_CONST", "__PRELINK_INFO")
WEAK_METHODS = ("anchor-gap",)
LEGACY_UNLISTED = "*legacy-unlisted*"   # verified_weak 键：严格检查引入前已发布端口的整体放行（只警告）
# 严格检查引入前已发布的 port_*.py 统一传这个：它们的弱映射行（报告 "weak"）还没逐条离线复核，
# 先放行并在 stderr 警告，不让既有构建坏掉。逐条核对后应换成 {施主地址: 理由, (owner, segment): 理由}。
LEGACY_WEAK = {LEGACY_UNLISTED: "shipped before strict weak-mapping check; rows not individually re-verified"}
SPLIT_MIN = 0x1000   # 桩槽余量不小于这个才切分
MASK = (1 << 64) - 1


_donor_ipsw = None   # 可调用对象，返回施主 IPSW 路径（构建时由 KcStep 设成 ctx.ipsw_input("d21")）


def set_donor_ipsw(resolve):
    """resolve: 无参可调用，返回 d21 IPSW 路径。只在 kernel.raw 缓存缺失时才调用，
    这样 --d21-ipsw 之类的显式输入和 profile 的 build 校验（ctx.ipsw_input）都生效。"""
    global _donor_ipsw
    _donor_ipsw = resolve


def donor_8plus():
    """iPhone 8 Plus 16.7.16 的 raw 内核路径（首次从 IPSW 解出并缓存；fat 单架构，KC() 会再缓存 thin）。
    先写临时文件再 rename：中途失败不会留下半截 kernel.raw 被下次当缓存用。"""
    raw = DONOR_DIR / "kernel.raw"
    if not raw.exists():
        ipsw = Path(_donor_ipsw()) if _donor_ipsw else DONOR_IPSW
        DONOR_DIR.mkdir(parents=True, exist_ok=True)
        kc = DONOR_DIR / "KernelCache"
        kc_tmp, raw_tmp = kc.with_name(kc.name + ".tmp"), raw.with_name(raw.name + ".tmp")
        try:
            with zipfile.ZipFile(ipsw) as z, z.open(DONOR_MEMBER) as src, kc_tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            kc_tmp.replace(kc)
            raw_tmp.unlink(missing_ok=True)
            subprocess.run([str(IMG4), "-i", str(kc), "-o", str(raw_tmp)], check=True)
            if not raw_tmp.is_file() or raw_tmp.stat().st_size == 0:
                raise ValueError(f"img4 没有产出 {raw_tmp}")
            raw_tmp.replace(raw)
        finally:
            kc_tmp.unlink(missing_ok=True)
            raw_tmp.unlink(missing_ok=True)
    return raw


# ------------------------------------------------------------------ 布局

def header_slots(k):
    """__PRELINK_TEXT 链上不属于任何 plist kext 的头（strip_tv 的桩）。返回 [(addr, text_filesize, step)] 升序。"""
    headers, _ = prelink_text_chain(k)
    used = {i["_PrelinkExecutableLoadAddr"] for i in k.kexts.values() if "_PrelinkExecutableLoadAddr" in i}
    out = []
    for h in headers:
        if h["address"] in used:
            continue
        sizeofcmds = struct.unpack("<I", k.read(h["address"] + 20, 4))[0]
        end = h["address"] + h["step"]
        body = (32 + sizeofcmds + 15) & ~15
        if any(k.read(h["address"] + body, end - h["address"] - body)):
            raise ValueError(f"链上头 {h['address']:#x} 不在 plist 里，但桩之后不是全零，不能当空槽")
        out.append((h["address"], h["text_filesize"], h["step"]))
    return out


def _claims(target):
    claims = list(target.k.claims()) + [(p, p + 8, "KASLR slot") for p in target.slots()]
    for seg in target.k.segs:
        if seg["name"] not in KERNEL_SECTION_HOSTS:
            claims += [(s["addr"], s["addr"] + s["size"], "kernel/" + s["name"])
                       for s in seg["sections"] if s["size"]]
    return claims


def _alloc(target, size, align, hosts, claims):
    """hosts 里最小的足够全零空隙（best-fit）；返回 (address, host)。不写任何东西。"""
    best = None
    for host_name in hosts:
        host = next((s for s in target.k.segs if s["name"] == host_name), None)
        if host is None:
            continue
        low, high = host["vm"], host["vm"] + host["fs"]
        raw = target.k.read(low, host["fs"])
        for start, end in _gaps(low, high, claims):
            for m in re.finditer(rb"\0{%d,}" % size, raw[start - low:end - low]):
                address = (start + m.start() + align - 1) & ~(align - 1)
                run = start + m.end() - address
                if address + size <= start + m.end() and (best is None or run < best[0]):
                    best = (run, address, host_name)
    if best is None:
        raise ValueError(f"{hosts}: 没有 {size:#x} 字节的全零空隙")
    _, address, host_name = best
    host = next(s for s in target.k.segs if s["name"] == host_name)
    port.check_region(address, size, host["vm"], target.k.read(host["vm"], host["fs"]), claims)
    claims.append((address, address + size, "new kext"))
    return address, host_name


KINDS = {"__TEXT": "text", "__TEXT_EXEC": "code", "__DATA_CONST": "const", "__DATA": "data"}


def _kind(seg):
    """多段施主（如 15 的 CS42L67：每块分配一段）按保护位归类。"""
    if seg["name"] in KINDS:
        return KINDS[seg["name"]]
    if seg["prot"] & 4:
        return "code"
    return "data" if seg["prot"] & 2 else "const"


HOSTS_BY_KIND = {"code": HOST_RULES["__TEXT_EXEC"], "const": HOST_RULES["__DATA_CONST"], "data": HOST_RULES["__DATA"]}


def plan_layout(donor, target, bundle):
    segs = {s["name"]: s for s in donor.k.ksegments(bundle)}
    if segs.get("__LINKEDIT", {}).get("vs"):
        raise ValueError(f"{bundle}: __LINKEDIT 非空")
    multi = [n for n, s in segs.items() if s["vs"] and n not in DATA_SEGMENTS + ("__LINKEDIT",)]
    text = segs["__TEXT"]
    if text["vs"] != text["fs"]:
        raise ValueError(f"{bundle}: __TEXT 不是整段落盘")
    fits = [s for s in header_slots(target.k) if s[1] >= text["vs"]]
    if not fits:
        raise ValueError(f"{bundle}: 没有 filesize >= {text['vs']:#x} 的头桩槽")
    slot = min(fits, key=lambda s: (s[1], s[0]))
    used = (text["vs"] + 63) & ~63
    if slot[1] - used < SPLIT_MIN:
        used = slot[1]
    pieces = [dict(name="__TEXT", old=text["vm"], new=slot[0], size=text["vs"], slot_size=used, host="__PRELINK_TEXT",
                   kind="text")]
    if used != slot[1]:
        # 大桩槽切开：kext 头只占 align64(__TEXT)，余下原地写一个同格式的桩头接上链（链按 align64(filesize) 走）
        pieces[0]["split"] = dict(address=slot[0] + used, size=slot[1] - used, stub=slot[0])
    claims = _claims(target)
    if multi:
        # 每段整段放（不切）；段名唯一，buffers/重定位/复核按段名分组。
        # 代码段之间可能有 ±1MB 的短跳（cbz/b.cond/adr，施主原先放得近），所以全部代码段在同一块空隙里依次排开。
        code = [(n, s) for n, s in segs.items() if n not in ("__TEXT", "__LINKEDIT") and s["vs"] and _kind(s) == "code"]
        if code:
            total = sum((s["vs"] + 15) & ~15 for _, s in code)
            if total > 1 << 20:
                raise ValueError(f"{bundle}: 代码段合计 {total:#x} 超过短跳射程")
            cursor, host = _alloc(target, total, 16, HOSTS_BY_KIND["code"], claims)
            for name, s in code:
                if s["vm"] % 16:
                    raise ValueError(f"{bundle} {name}: 施主地址不满足 16 对齐")
                pieces.append(dict(name=name, old=s["vm"], new=cursor, size=s["vs"], host=host, kind="code"))
                cursor += (s["vs"] + 15) & ~15
        for name, s in segs.items():
            if name in ("__TEXT", "__LINKEDIT") or not s["vs"] or _kind(s) == "code":
                continue
            kind = _kind(s)
            align = max([16] + [1 << struct.unpack_from("<I", x["raw"], 52)[0] for x in s["sections"]])
            if s["vm"] % align:
                raise ValueError(f"{bundle} {name}: 施主地址不满足 {align} 对齐")
            for one in HOSTS_BY_KIND[kind]:
                try:
                    address, host = _alloc(target, s["vs"], align, (one,), claims)
                    break
                except ValueError:
                    if one == HOSTS_BY_KIND[kind][-1]:
                        raise
            pieces.append(dict(name=name, old=s["vm"], new=address, size=s["vs"], host=host, kind=kind))
        return pieces
    for name in ("__TEXT_EXEC", "__DATA_CONST", "__DATA"):
        s = segs.get(name)
        if not s or not s["vs"]:
            continue
        align = max([16] + [1 << struct.unpack_from("<I", x["raw"], 52)[0] for x in s["sections"]])
        try:
            address = host = None
            for one in HOST_RULES[name]:                     # 按顺序优先，前一个放不下才用后一个
                try:
                    address, host = _alloc(target, s["vs"], align, (one,), claims)
                    break
                except ValueError:
                    if one == HOST_RULES[name][-1]:
                        raise
        except ValueError:
            if name != "__TEXT_EXEC":
                raise
            kmod = donor.k.kexts[bundle]["_PrelinkKmodInfo"]
            ends = struct.unpack("<QQ", donor.k.read(kmod + 0xb4, 16))
            pieces += _split_code(donor, target, s, claims, keep=[(min(ends), max(ends))])
            continue
        pieces.append(dict(name=name, old=s["vm"], new=address, size=s["vs"], host=host, kind=KINDS[name]))
    return pieces


def _runs(target, host_name, claims, minimum):
    host = next(s for s in target.k.segs if s["name"] == host_name)
    low, high = host["vm"], host["vm"] + host["fs"]
    raw = target.k.read(low, host["fs"])
    out = []
    for start, end in _gaps(low, high, claims):
        for m in re.finditer(rb"\0{%d,}" % minimum, raw[start - low:end - low]):
            address = (start + m.start() + 15) & ~15
            if start + m.end() - address >= minimum:
                out.append((address, start + m.end() - address))
    return out


def split_points(words):
    """可切分处（指令序号）：前一条是 ret / b / br，且没有短跳（b.cond/cbz/tbz/adr/字面量 ldr）跨过。"""
    n = len(words)
    cover = np.zeros(n + 2, dtype=np.int64)
    for i, w in enumerate(map(int, words)):
        if (w & 0xff000010) == 0x54000000 or (w & 0x7e000000) == 0x34000000 or (w & 0x3b000000) == 0x18000000:
            imm = (w >> 5) & 0x7ffff
            t = i + imm - ((1 << 19) if imm >> 18 else 0)
        elif (w & 0x7e000000) == 0x36000000:
            imm = (w >> 5) & 0x3fff
            t = i + imm - ((1 << 14) if imm >> 13 else 0)
        elif (w & 0x9f000000) == 0x10000000:
            imm = (((w >> 5) & 0x7ffff) << 2) | ((w >> 29) & 3)
            t = i + ((imm - ((1 << 21) if imm >> 20 else 0)) >> 2)
        else:
            continue
        lo, hi = min(i, t), max(i, t)
        cover[max(lo + 1, 0)] += 1
        cover[min(hi + 1, n + 1)] -= 1
    cover = np.cumsum(cover)
    ends = (words == 0xd65f03c0) | ((words & 0xfc000000) == 0x14000000) | ((words & 0xfffffc1f) == 0xd61f0000)
    return [i for i in range(1, n) if ends[i - 1] and cover[i] == 0]


def _split_sequential(target, seg, points, claims):
    """原来的切法（AppleUSBAudio 第 37 轮上机验证过的布局）：按顺序切，每段放进当前最大的 >=0x1000 空隙，
    最后一段 best-fit。放不下返回 None（不改 claims），交给函数粒度装箱。"""
    n, start, trial = seg["vs"] // 4, 0, []
    local = list(claims)
    while start < n:
        runs = sorted(_runs(target, "__PLK_TEXT_EXEC", local, 0x1000), key=lambda r: r[1])
        if not runs:
            return None
        need = (n - start) * 4
        fit = [r for r in runs if r[1] >= need]
        if fit:
            address, end = fit[0][0], n
        else:
            address, room = runs[-1]
            end = max([p for p in points if start < p and (p - start) * 4 <= room], default=None)
            if end is None:
                return None
        size = (end - start) * 4
        local.append((address, address + size, "new kext"))
        trial.append(dict(name="__TEXT_EXEC", old=seg["vm"] + 4 * start, new=address, size=size,
                          host="__PLK_TEXT_EXEC", part=len(trial), kind="code"))
        start = end
    claims[:] = local
    return trial


def _split_code(donor, target, seg, claims, keep=()):
    """没有单个空隙放得下 __TEXT_EXEC：在函数边界切成若干段，各段放进 __PLK_TEXT_EXEC 的零散空隙。
    段仍按施主顺序首尾相接（buffers/relocate_code/verify 都按这个假设），只是各自映射到任意新地址；
    段间只剩 b/bl/adrp 引用（±128MB/±4GB），relocate_code 逐条按 remap 重算，所以跨段无妨。
    放置：相邻函数块先合成不超过 limit 的组，组按大小降序 best-fit 进空隙；limit 从大到小试，
    取第一个能全部放下的，段数尽量少。keep 里的区间（kmod start/stop）不切开。"""
    words = _words(donor.k.read(seg["vm"], seg["vs"]))
    if seg["vs"] % 4:
        raise ValueError("__TEXT_EXEC 大小不是 4 的倍数")
    n = len(words)
    points = [p for p in split_points(words)
              if not any(lo < seg["vm"] + 4 * p <= hi for lo, hi in keep)]
    sequential = _split_sequential(target, seg, points, claims)
    if sequential is not None:
        return sequential
    bounds = [0] + points + [n]
    runs = [(a, r & ~3) for a, r in _runs(target, "__PLK_TEXT_EXEC", claims, 0x40)]
    for limit in (0x10000, 0x8000, 0x4000, 0x2000, 0x1000, 0x800, 0x400, 0):
        groups, start = [], 0
        for b in bounds[1:]:
            if (b - start) * 4 >= limit or b == n:
                groups.append((start, b))
                start = b
        free = sorted(([a, r] for a, r in runs), key=lambda x: x[1])
        placed = []
        for g0, g1 in sorted(groups, key=lambda g: g[0] - g[1]):
            size = (g1 - g0) * 4
            slot = next((f for f in free if f[1] >= size), None)    # best-fit：大空隙留给后面的大函数块
            if slot is None:
                break
            placed.append((g0, g1, slot[0]))
            slot[0] += size
            slot[1] -= size
            free.sort(key=lambda x: x[1])
        else:
            break
    else:
        raise ValueError(f"__TEXT_EXEC {seg['vs']:#x} 字节在函数粒度上也装不进 __PLK_TEXT_EXEC 的空隙")
    pieces = []
    for g0, g1, address in sorted(placed):
        size = (g1 - g0) * 4
        claims.append((address, address + size, "new kext"))
        pieces.append(dict(name="__TEXT_EXEC", old=seg["vm"] + 4 * g0, new=address, size=size,
                           host="__PLK_TEXT_EXEC", part=len(pieces), kind="code"))
    return pieces


# ------------------------------------------------------------------ 外部引用映射

def _masked_section(kc, seg, sec):
    """节内容，把像内核/KC 地址的 8 字节字清零（指针值每个 KC 不同，其余字节必须相同）。"""
    raw = bytearray(kc.k.read(sec["addr"], sec["size"]))
    for i in range(0, len(raw) - 7, 8):
        if 0xfffffff000000000 <= struct.unpack_from("<Q", raw, i)[0] < 0xfffffff010000000:
            raw[i:i + 8] = bytes(8)
    return bytes(raw)


def section_offset(donor, target, va, owner, segment):
    """kext 数据（无符号可用时）：两边同名 kext 里该地址所在的同名节大小相同且遮掉指针后字节全同，则按节内偏移映射。"""
    if owner == KERNEL or owner not in target.k.kexts:
        return None
    d = next((s for s in donor.k.ksegments(owner) if s["name"] == segment), None)
    t = next((s for s in target.k.ksegments(owner) if s["name"] == segment), None)
    if d is None or t is None:
        return None
    for ds in d["sections"]:
        if ds["addr"] <= va < ds["addr"] + max(ds["size"], 1):
            ts = next((x for x in t["sections"] if x["name"] == ds["name"] and x["size"] == ds["size"]), None)
            if ts is None or _masked_section(donor, d, ds) != _masked_section(target, t, ts):
                return None
            return ts["addr"] + va - ds["addr"]
    return None


def _layout_target(moved, va):
    """同一施主里先移植进来的 kext：按它们的实际放置（旧地址 -> 新地址）精确映射。"""
    for p in moved:
        if p["old"] <= va < p["old"] + p["size"]:
            return p["new"] + va - p["old"]
    return None


def _is_weak_row(r):
    return r.get("method") in WEAK_METHODS or "short signature" in (r.get("note") or "")


def check_weak(bundle, weak, verified_weak):
    """弱映射（短签名 / anchor-gap / 同段搬移量不一致）可能把错配的符号静默写进 KC：
    不在 verified_weak 里就拒绝。LEGACY_UNLISTED 只给严格检查前已发布的端口用，放行但警告。"""
    verified = dict(verified_weak or {})
    left = []
    for w in weak:
        key = w["address"] if "address" in w else (w["owner"], w["segment"])
        if key not in verified:
            left.append(w)
    if not left:
        return []
    lines = ["  %#x %s %s %s" % (w["address"], w.get("method"), (w.get("donor_names") or [])[:1], w.get("note") or "")
             if "address" in w else "  %s %s 搬移量不一致 %s" % (w["owner"], w["segment"], w["deltas"])
             for w in left]
    if LEGACY_UNLISTED in verified:
        print(f"WARNING: {bundle}: {len(left)} 条弱映射未逐条核对，按 LEGACY_UNLISTED 放行"
              f"（{verified[LEGACY_UNLISTED]}）:\n" + "\n".join(lines), file=sys.stderr)
        return left
    raise ValueError(f"{bundle}: 弱映射未经核对（核对后把键加进 verified_weak）:\n" + "\n".join(lines))


def build_mapping(donor, target, bundle, overrides, moved=(), verified_weak=None):
    """返回 (resolver 行, 懒解析函数)。无法解析或有歧义且不在 overrides 里 -> ValueError。
    moved：本次构建里已从同一施主移植的段（transplant_kext 报告的 layout），落在里面的地址按布局映射。
    弱映射不在 verified_weak 里 -> ValueError（见 check_weak；overrides 里的地址不算弱映射）。"""
    overrides = {int(k): int(v) for k, v in (overrides or {}).items()}
    for va in imports(donor, bundle)[0]:
        hit = _layout_target(moved, va)
        if hit is not None:
            overrides.setdefault(va, hit)
    ext, stats = imports(donor, bundle)
    resolver = Resolver(donor, target)
    rows = []
    for va in sorted(ext):
        r = resolver.resolve(va)
        rows.append(dict(address=va, kinds=dict(ext[va]["kinds"]), donor_names=donor.names_at(va), **r))
    resolver.narrow(rows)
    table, bad = {}, []
    for r in rows:
        if r["target"] is None and r["address"] not in overrides and r.get("segment") and not r.get("code"):
            hit = section_offset(donor, target, r["address"], r.get("owner"), r["segment"])
            if hit is not None:
                r.update(method="section-offset", target=hit, note="same-named sections, identical bytes with pointers masked")
    for r in rows:
        if r["address"] in overrides:
            table[r["address"]] = overrides[r["address"]]
            r.update(method="override", target=overrides[r["address"]])
        elif r["target"] is not None and r["method"] not in ("none", "ambiguous"):
            table[r["address"]] = r["target"]
        else:
            bad.append(r)
    if bad:
        raise ValueError("无法映射的外部地址（给 overrides 补）:\n" + "\n".join(
            "  %#x %s %s %s" % (r["address"], r["method"], r["donor_names"][:1], r.get("note") or "") for r in bad))
    weak = [r for r in rows if r["method"] != "override" and _is_weak_row(r)]

    def lazy(va):
        if va in table:
            return table[va]
        if va in overrides:
            table[va] = overrides[va]
            return table[va]
        hit = _layout_target(moved, va)
        if hit is not None:
            table[va] = hit
            return hit
        r = resolver.resolve(va)
        if r["target"] is None and r.get("segment") and not r.get("code"):
            hit = section_offset(donor, target, va, r.get("owner"), r["segment"])
            if hit is not None:
                r.update(method="section-offset", target=hit)
        if r["target"] is None or r["method"] in ("none", "ambiguous"):
            raise ValueError("重定位遇到未解析外部地址 %#x: %s %s" % (va, r["method"], r.get("note")))
        row = dict(address=va, kinds={"lazy": 1}, donor_names=donor.names_at(va), **r)
        if _is_weak_row(row):
            check_weak(bundle, [row], verified_weak)
            weak.append(row)
        rows.append(row)
        table[va] = r["target"]
        return r["target"]
    groups = {}
    for r in rows:
        if r["method"] not in ("symbol", "symbol+off", "override") and r.get("target") and r.get("owner") != KERNEL:
            groups.setdefault((r["owner"], r["segment"]), set()).add(r["target"] - r["address"])
    # 同一个同名 kext 的同一段里，非符号映射的搬移量应当一致（两边段内布局相同时）；不一致视为弱映射
    weak += [dict(owner=o, segment=g, deltas=sorted(map(hex, d))) for (o, g), d in groups.items() if len(d) > 1]
    check_weak(bundle, weak, verified_weak)                  # 报告里的 weak 仍列出全部（含已核对的）
    return rows, weak, lazy, stats


# ------------------------------------------------------------------ 依赖

def check_libraries(target, info):
    """OSBundleLibraries 必须都在目标里且版本兼容（OSKext::resolveDependencies 会查）。"""
    def vtuple(s):
        m = re.match(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", s)
        return tuple(int(x or 0) for x in m.groups())
    problems = []
    for lib, need in info.get("OSBundleLibraries", {}).items():
        have = target.k.kexts.get(lib)
        if have is None:
            problems.append(f"{lib}: 目标里没有")
            continue
        compat = have.get("OSBundleCompatibleVersion", have.get("CFBundleVersion", "0"))
        if not (vtuple(compat) <= vtuple(need) <= vtuple(have["CFBundleVersion"])):
            problems.append(f"{lib}: 要求 {need}，目标 compat={compat} version={have['CFBundleVersion']}")
    if problems:
        raise ValueError("依赖不满足: " + "; ".join(problems))


# ------------------------------------------------------------------ 元信息

RUNTIME_KEYS = ("CFBundleIdentifier", "CFBundleName", "CFBundleVersion", "CFBundlePackageType", "CFBundleExecutable",
                "OSBundleCompatibleVersion", "OSBundleLibraries","IOKitPersonalities", "OSBundleRequired", "_PrelinkExecutableLoadAddr",
                "_PrelinkExecutableSourceAddr", "_PrelinkExecutableSize", "_PrelinkKmodInfo", "_PrelinkBundlePath",
                "_PrelinkExecutableRelativePath")


def apply_personalities(info, edits):
    pers = info.setdefault("IOKitPersonalities", {})
    for name, change in (edits or {}).items():
        if change is None:
            pers.pop(name, None)
            continue
        entry = pers.setdefault(name, {})
        for key, value in change.items():
            if value is None:
                entry.pop(key, None)
            else:
                entry[key] = value


# ------------------------------------------------------------------ 写入

def _rewrite_header(donor, target, bundle, buf, pieces, remap):
    by_name = {}
    for p in pieces:                                        # __TEXT_EXEC 切段时段命令写主段（节地址照常 remap）
        if p["name"] != "__TEXT_EXEC" or p.get("primary", True):
            by_name.setdefault(p["name"], p)
    cursor = 32
    for command, source in donor.k.commands(donor.k.offset(donor.k.kexts[bundle]["_PrelinkExecutableLoadAddr"])):
        raw = bytearray(source)
        if command == 0x19:
            name = raw[8:24].rstrip(b"\0").decode()
            piece = by_name.get(name)
            if piece is None:                               # 空段（__LINKEDIT）
                struct.pack_into("<QQQQ", raw, 24, 0, 0, 0, 0)
            else:
                size = piece.get("slot_size", piece["size"])
                struct.pack_into("<QQQQ", raw, 24, piece["new"], size,
                                 target.k.offset(piece["new"], size), size)
                for index in range(struct.unpack_from("<I", raw, 64)[0]):
                    offset = 72 + 80 * index
                    new = remap(struct.unpack_from("<Q", raw, offset + 32)[0])
                    struct.pack_into("<Q", raw, offset + 32, new)
                    if struct.unpack_from("<I", raw, offset + 48)[0]:
                        struct.pack_into("<I", raw, offset + 48, target.k.offset(new))
        buf[cursor:cursor + len(raw)] = raw
        cursor += len(raw)


def transplant_kext(target_path, donor_path, bundle, out_path, personalities=None, overrides=None, cache_dir=None,
                    moved=(), drop_libraries=(), verified_weak=None):
    out_path = Path(out_path)
    cache = cache_dir or out_path.parent / "cache"
    donor, target = KC(donor_path, cache), KC(target_path, cache)
    if bundle not in donor.k.kexts:
        raise ValueError(f"施主没有 {bundle}")
    if bundle in target.k.kexts:
        raise ValueError(f"{bundle}: 目标里已存在")
    info = deepcopy(donor.k.kexts[bundle])
    for lib in drop_libraries:
        del info["OSBundleLibraries"][lib]
    check_libraries(target, info)
    pieces = plan_layout(donor, target, bundle)
    code = [p for p in pieces if p["name"] == "__TEXT_EXEC"]
    if len(code) > 1:
        # OSKext 启动前核对 kmod_info 的 start/stop 指针落在头里声明的段内（0xfffffff0076b4044 逐个 LC_SEGMENT 比，
        # 失败报 "Kext %s module %s pointer is outside of kext range"），所以头里写包含 start/stop 的那一段
        ends = struct.unpack("<QQ", donor.k.read(info["_PrelinkKmodInfo"] + 0xb4, 16))
        home = [p for p in code if all(p["old"] <= v < p["old"] + p["size"] for v in ends)]
        if len(home) != 1:
            raise ValueError(f"{bundle}: kmod start/stop {[hex(v) for v in ends]} 不在同一段，切点要重选")
        for p in code:
            p["primary"] = p is home[0]
    rows, weak, lazy, stats = build_mapping(donor, target, bundle, overrides, moved, verified_weak)

    def remap(va):
        for p in pieces:
            if p["old"] <= va < p["old"] + p["size"]:
                return p["new"] + va - p["old"]
        return lazy(va)

    base = {}
    for p in pieces:
        base.setdefault(p["name"], p["old"])
    buffers = {name: bytearray(donor.k.read(old, sum(p["size"] for p in pieces if p["name"] == name)))
               for name, old in base.items()}
    buffers["__TEXT"].extend(bytes(pieces[0]["slot_size"] - pieces[0]["size"]))
    code_pieces = [p for p in pieces if p["kind"] == "code"]
    multi = any(p["name"] not in KINDS for p in pieces)
    tables = _jump_tables(donor.k, code_pieces, [p for p in pieces if p["kind"] != "code"], strict=multi)

    def at(old):
        p = next(q for q in pieces if q["old"] <= old < q["old"] + q["size"])
        return p["name"], old - base[p["name"]], p["kind"]
    for table, count, _, _, size, _, _ in tables:           # 代码段里的表是数据：重定位时当 nop 跳过
        name, off, kind = at(table)
        if kind == "code":
            lo, hi = off & ~3, (off + size * count + 3) & ~3
            buffers[name][lo:hi] = struct.pack("<I", NOP) * ((hi - lo) // 4)
    references = []
    for name in base:
        if next(p for p in pieces if p["name"] == name)["kind"] != "code":
            continue
        relocated, refs = port.relocate_code(bytes(buffers[name]), base[name], remap)
        buffers[name] = bytearray(relocated)
        references += refs
    for table, count, targets, tbase, size, fmt, shift in tables:   # 表项 = (新目标 − 新基址) >> shift；不透明数据原样
        name, off, kind = at(table)
        if kind == "code":                                   # 被 nop 遮住的头尾字节先恢复
            lo, hi = off & ~3, (off + size * count + 3) & ~3
            buffers[name][lo:hi] = donor.k.read(base[name] + lo, hi - lo)
        if targets is None:
            continue
        new = remap(tbase)
        values = [(remap(t) - new) >> shift for t in targets]
        if any(((remap(t) - new) & ((1 << shift) - 1)) for t in targets):
            raise ValueError(f"{table:#x}: 新跳转表项不能整除 {1 << shift}")
        try:
            buffers[name][off:off + size * count] = struct.pack("<%d%s" % (count, fmt), *values)
        except struct.error:
            raise ValueError(f"{table:#x}: 新跳转表项超出 {size} 字节")

    def piece_of(address):
        return next(p for p in pieces if p["old"] <= address and address + 8 <= p["old"] + p["size"])

    slots = [a for a in donor.slots() if any(p["old"] <= a < p["old"] + p["size"] for p in pieces)]
    kmod = info["_PrelinkKmodInfo"]
    port.kmod_plan(kmod, slots, remap)
    pointer_refs = []
    for address in slots + [kmod + 0x9c]:
        piece = piece_of(address)
        old = struct.unpack("<Q", donor.k.read(address, 8))[0]
        new = remap(old)
        struct.pack_into("<Q", buffers[piece["name"]], address - base[piece["name"]], new)
        pointer_refs.append(dict(slot=address, new_slot=remap(address), old=old, new=new, slid=address in slots))
    accounted = set(slots) | {kmod + 0x9c}
    for p in pieces:                                         # 看着像地址却不在施主 KASLR 表里的 8 字节字
        if p["kind"] in ("data", "const"):
            raw = donor.k.read(p["old"], p["size"])
            for offset in range(0, len(raw) - 7, 4):
                value = struct.unpack_from("<Q", raw, offset)[0]
                if 0xfffffff000000000 <= value < 0xfffffff010000000 and p["old"] + offset not in accounted:
                    raise ValueError(f"施主有未登记的绝对地址指针 {p['old'] + offset:#x} -> {value:#x}")
    _rewrite_header(donor, target, bundle, buffers["__TEXT"], pieces, remap)

    info = {k: v for k, v in info.items() if k in RUNTIME_KEYS}
    info["OSBundleRequired"] = "Root"
    apply_personalities(info, personalities)
    for key in ("_PrelinkExecutableLoadAddr", "_PrelinkExecutableSourceAddr", "_PrelinkKmodInfo"):
        info[key] = remap(info[key])
    info["_PrelinkExecutableSize"] = pieces[0]["slot_size"]
    if len(code) > 1:
        info[SPLIT_KEY] = [[p["new"], p["size"]] for p in code if not p["primary"]]

    data = bytearray(target.k.data)
    split = pieces[0].get("split")
    if split:
        stub = bytearray(target.k.read(split["stub"], 32 + struct.unpack("<I", target.k.read(split["stub"] + 20, 4))[0]))
        if stub[40:46] != b"__TEXT" or struct.unpack_from("<I", stub, 32)[0] != 0x19:
            raise ValueError(f"桩头 {split['stub']:#x} 第一条不是 __TEXT 段命令")
        struct.pack_into("<QQQQ", stub, 56, split["address"], split["size"], 0, split["size"])
        off = target.k.offset(split["address"], split["size"])
        if any(data[off:off + split["size"]]):
            raise ValueError(f"切分出的桩区 {split['address']:#x} 不是全零")
        data[off:off + len(stub)] = stub
    slot_offset = target.k.offset(pieces[0]["new"], pieces[0]["slot_size"])
    data[slot_offset:slot_offset + pieces[0]["slot_size"]] = bytes(pieces[0]["slot_size"])
    for p in pieces:
        size = p.get("slot_size", p["size"])
        off = target.k.offset(p["new"], size)
        start = p["old"] - base[p["name"]]
        data[off:off + size] = buffers[p["name"]][start:start + size]
    added = [remap(a) for a in slots]
    port.patch_plist(target.k, data, info, added, compact_added=True, append=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)

    report = dict(
        bundle=bundle, output_kernel=str(out_path), layout=pieces,
        header_slot=dict(address=pieces[0]["new"], filesize=pieces[0]["slot_size"], donor_text=pieces[0]["size"]),
        import_stats=stats, externals=rows, weak=weak, code_references=len(references),
        pointer_references=pointer_refs, new_slots=added)
    report["jump_tables"] = [dict(table=t[0], entries=t[1], opaque=t[2] is None) for t in tables]
    report["verify"] = verify(out_path, target, donor, bundle, pieces, rows, references, pointer_refs, added, info,
                              tables)
    return json.loads(json.dumps(report, default=hex))


# ------------------------------------------------------------------ 复核

NOP = 0xd503201f


FMT = {("ldrsw", 4): "i", ("ldrsh", 2): "h", ("ldrh", 2): "H", ("ldrb", 1): "B", ("ldrsb", 1): "b"}


def _jump_tables(k, code, data=(), strict=True):
    """switch 跳转表：表项 = (目标 − 基址) >> shift。两种形状：
      A  adr xT, 表 ; ldrsw xA, [xT, xI, lsl #2] ; add xA, xA, xT ; br xA           （基址 = 表）
      B  adrp/add xT, 表 ; adr xL, 标签 ; ldr{sw,h,b} xA, [xT, xI{, lsl}] ; add xL, xL, xA{, lsl #s} ; br xL
    表项数由紧前的 cmp #N ; b.hi（N+1 项）或 b.hs（N 项）给出。表须在本 kext 的代码段或 data 段里。
    返回 [(表地址, 项数, [旧目标], 基址, 项宽, 格式, shift)]，另加不透明数据 (地址, 字数, None, ...)。"""
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    md.skipdata = True
    md.detail = True
    inside = lambda a: any(p["old"] <= a < p["old"] + p["size"] for p in code)
    known = lambda a: inside(a) or any(p["old"] <= a < p["old"] + p["size"] for p in data)
    out = {}
    every = {}
    for p in code:
        for y in md.disasm(k.read(p["old"], p["size"]), p["old"]):
            every[y.address] = y
    into = {}                                            # 直接跳转目标 -> 跳转指令地址
    for y in every.values():
        if y.mnemonic == "b" or y.mnemonic.startswith("b.") or y.mnemonic in ("cbz", "cbnz", "tbz", "tbnz"):
            into.setdefault(y.operands[-1].imm & MASK, []).append(y.address)

    def find_origin(reg, at, budget=16, depth=0):
        """reg 在 at 之前最近一次由 adr / adrp+add 赋值的地址；块首（前一条是无条件 b）就顺着跳进来的分支继续找。"""
        a = at - 4
        while budget > 0 and a in every:
            y = every[a]
            if y.mnemonic in ("adr", "add", "adrp") and y.reg_name(y.operands[0].reg) == reg:
                if y.mnemonic == "adr":
                    return y.operands[1].imm & MASK
                if y.mnemonic == "add" and y.operands[2].type == 2 and (a - 4) in every \
                        and every[a - 4].mnemonic == "adrp" and every[a - 4].reg_name(every[a - 4].operands[0].reg) == reg:
                    return (every[a - 4].operands[1].imm + y.operands[2].imm) & MASK
                return None
            if y.mnemonic in ("b", "br", "ret") or (y.mnemonic in ("bl", "blr") and reg not in ("x19", "x20", "x21", "x22", "x23", "x24", "x25", "x26", "x27", "x28")):
                break
            if y.mnemonic != "nop" and y.operands and y.operands[0].type == 1 and y.reg_name(y.operands[0].reg) == reg:
                return None
            a -= 4
            budget -= 1
        if depth > 2:
            return None
        found = {find_origin(reg, src, 16, depth + 1) for src in into.get(a + 4, ())}
        return found.pop() if len(found) == 1 else None
    for p in code:
        ins = list(md.disasm(k.read(p["old"], p["size"]), p["old"]))
        for n, x in enumerate(ins):
            if x.mnemonic != "br":
                continue
            rb = x.reg_name(x.operands[0].reg)
            win = [y for y in ins[max(0, n - 8):n] if y.mnemonic != "nop"]
            writes = lambda y, r: y.operands and y.operands[0].type == 1 and \
                y.reg_name(y.operands[0].reg).replace("w", "x", 1) == r
            ai = next((i for i in range(len(win) - 1, max(-1, len(win) - 4), -1) if writes(win[i], rb)), None)
            if ai is None or ai == 0:
                continue
            add = win[ai]
            li = next((i for i in range(ai - 1, max(-1, ai - 4), -1)
                       if win[i].mnemonic in ("ldrsw", "ldrsh", "ldrh", "ldrb", "ldrsb")), None)
            if add.mnemonic != "add" or li is None or len(add.operands) != 3 or add.operands[2].type != 1:
                continue
            load = win[li]
            if len(load.operands) != 2 or not load.operands[1].mem.index:
                continue
            ra = load.reg_name(load.operands[0].reg).replace("w", "x", 1)
            rt = load.reg_name(load.operands[1].mem.base)
            srcs = [add.reg_name(add.operands[i].reg).replace("w", "x", 1) for i in (1, 2)]
            if ra not in srcs:
                continue
            rl = srcs[0] if srcs[1] == ra else srcs[1]
            shift = add.operands[2].shift.value if add.operands[2].shift.type else 0
            # 基址寄存器 rl 与表寄存器 rt 的来源（往前找 adr / adrp+add）
            def origin(reg):
                for m in range(n - 1, max(-1, n - 12), -1):
                    y = ins[m]
                    if y.mnemonic == "adr" and y.reg_name(y.operands[0].reg) == reg:
                        return y.operands[1].imm & MASK
                    if y.mnemonic == "add" and y.reg_name(y.operands[0].reg) == reg and y.operands[2].type == 2 \
                            and m and ins[m - 1].mnemonic == "adrp" and ins[m - 1].reg_name(ins[m - 1].operands[0].reg) == reg:
                        return (ins[m - 1].operands[1].imm + y.operands[2].imm) & MASK
                return None
            base, table = find_origin(rl, add.address), find_origin(rt, load.address)
            if base is None or table is None:
                # 单段代码（基址标签与目标同段搬动）不改表也对，非严格模式跳过；多段施主必须认出来
                if not strict:
                    continue
                raise ValueError(f"{x.address:#x}: 跳转表基址/表地址找不到")
            size = {"ldrsw": 4, "ldrsh": 2, "ldrh": 2, "ldrb": 1, "ldrsb": 1}[load.mnemonic]
            fmt = FMT[(load.mnemonic, size)]
            count = None
            for m in range(max(0, n - 14), n):                  # cmp #N，其后 3 条内的 b.hi（N+1 项）/ b.hs（N 项）
                y = ins[m]
                if y.mnemonic == "cmp" and len(y.operands) == 2 and y.operands[1].type == 2:
                    z = next((z for z in ins[m + 1:m + 4] if z.mnemonic.startswith("b.")), None)
                    if z is not None and z.mnemonic in ("b.hi", "b.hs"):
                        count = y.operands[1].imm + (1 if z.mnemonic == "b.hi" else 0)
            if count is None:                                   # and wI, wX, #(2^k − 1) 限定的下标
                ri = load.reg_name(load.operands[1].mem.index).replace("x", "w", 1)
                for m in range(n - 1, max(-1, n - 14), -1):
                    y = ins[m]
                    if y.mnemonic == "and" and y.reg_name(y.operands[0].reg).replace("x", "w", 1) == ri \
                            and len(y.operands) == 3 and y.operands[2].type == 2 and not (y.operands[2].imm + 1) & y.operands[2].imm:
                        count = y.operands[2].imm + 1
                        break
            if count is None or not known(table) or not inside(base):
                if not strict:
                    continue
                raise ValueError(f"{x.address:#x}: 跳转表项数/位置不认识")
            entries = struct.unpack("<%d%s" % (count, fmt), k.read(table, size * count))
            targets = [(base + (e << shift)) & MASK for e in entries]
            if not all(inside(t) for t in targets):
                raise ValueError(f"{table:#x}: 跳转表目标不在本 kext 代码里")
            row = (count, targets, base, size, fmt, shift)
            if table in out and out[table] != row:
                raise ValueError(f"{table:#x}: 同一张表两种解读")
            out[table] = row
    found = [(t,) + r for t, r in sorted(out.items())]
    # 剩下解不成指令的字（没有任何指令引用的残留表等）：按不透明数据原样搬（targets=None），重定位时跳过
    strict = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    for p in code:
        raw = bytearray(k.read(p["old"], p["size"]))
        for t, c, _, _, size, _, _ in found:
            if p["old"] <= t < p["old"] + p["size"]:
                a = t - p["old"]
                b = (a + size * c + 3) & ~3
                raw[a & ~3:b] = struct.pack("<I", NOP) * ((b - (a & ~3)) // 4)
        bad = [i for i in range(0, len(raw), 4) if not list(strict.disasm(bytes(raw[i:i + 4]), 0))]
        runs = []
        for i in bad:
            if runs and i - runs[-1][1] <= 12:                # 间隔不超过 2 个字的合并（数据里偶尔能解成指令）
                runs[-1][1] = i + 4
            else:
                runs.append([i, i + 4])
        found += [(p["old"] + a, (b - a) // 4, None, None, 4, None, 0) for a, b in runs]
    return sorted(found, key=lambda x: x[0])


def _words(raw):
    return np.frombuffer(raw[:len(raw) & ~3], dtype="<u4")


def _pc_targets(words, base):
    """b/bl/b.cond/cbz/tbz/adr 的目标与 adrp+add/ldr/str 配对（窗口 5 条）的目标，按指令序号索引。"""
    out = {}
    for i, w in enumerate(map(int, words)):
        pc = base + 4 * i
        if (w & 0x7c000000) == 0x14000000:
            imm = w & 0x3ffffff
            out[i] = (pc + 4 * (imm - ((1 << 26) if imm >> 25 else 0))) & MASK
        elif (w & 0xff000010) == 0x54000000 or (w & 0x7e000000) == 0x34000000:
            imm = (w >> 5) & 0x7ffff
            out[i] = (pc + 4 * (imm - ((1 << 19) if imm >> 18 else 0))) & MASK
        elif (w & 0x7e000000) == 0x36000000:
            imm = (w >> 5) & 0x3fff
            out[i] = (pc + 4 * (imm - ((1 << 14) if imm >> 13 else 0))) & MASK
        elif (w & 0x9f000000) in (0x10000000, 0x90000000):
            imm = (((w >> 5) & 0x7ffff) << 2) | ((w >> 29) & 3)
            imm -= (1 << 21) if imm >> 20 else 0
            if (w & 0x9f000000) == 0x10000000:
                out[i] = (pc + imm) & MASK
            else:
                page = ((pc & ~0xfff) + (imm << 12)) & MASK
                rd = w & 31
                for j in range(i + 1, min(i + 6, len(words))):
                    y = int(words[j])
                    if (y >> 5) & 31 == rd and (y & 0x7f800000) == 0x11000000:
                        out[i] = (page + (((y >> 10) & 0xfff) << (12 if (y >> 22) & 1 else 0))) & MASK
                        break
                    if (y >> 5) & 31 == rd and (y & 0x3b000000) == 0x39000000:
                        out[i] = (page + (((y >> 10) & 0xfff) << ldst_shift(y))) & MASK
                        break
                    if y & 31 == rd and (y & 0x1f000000) != 0x08000000:
                        break
    return out


def _verify_code(out, donor, pieces, code, table, references, tables=()):
    """一组代码段（同名：切段的 __TEXT_EXEC；多段施主每段自成一组）逐条复核 pc 相对目标与改动范围。"""
    base_old = code[0]["old"]
    dw = np.concatenate([_words(donor.k.read(p["old"], p["size"])) for p in code])
    ow = np.concatenate([_words(out.read(p["new"], p["size"])) for p in code])

    def where(old):
        for p in pieces:
            if p["old"] <= old < p["old"] + p["size"]:
                return p["new"] + old - p["old"]
        raise ValueError(f"{old:#x} 不在新段内")
    skip = set()
    for t, count, targets, tbase, size, fmt, shift in tables:   # 跳转表：逐项核后从逐字比较里剔除
        if targets is not None:
            base_new = where(tbase)
            got = struct.unpack("<%d%s" % (count, fmt), out.read(where(t), size * count))
            if list(got) != [(where(x) - base_new) >> shift for x in targets]:
                raise ValueError(f"跳转表 {t:#x} 表项不对")
        if not any(p["old"] <= t < p["old"] + p["size"] for p in code):
            continue
        if targets is None and out.read(where(t), 4 * count) != donor.k.read(t, 4 * count):
            raise ValueError(f"不透明数据 {t:#x} 没有原样搬")
        first = (t - base_old) // 4
        skip |= set(range(first, (t + size * count + 3 - base_old) // 4))
    if skip:
        dw, ow = dw.copy(), ow.copy()
        idx = np.array(sorted(skip))
        dw[idx] = NOP
        ow[idx] = NOP
    dt, ot = {}, {}
    for p in code:                                           # 切点都在 ret/b/br 之后，adrp 配对不跨段
        first = (p["old"] - base_old) // 4
        n = p["size"] // 4
        dt.update({first + i: t for i, t in _pc_targets(dw[first:first + n], p["old"]).items()})
        ot.update({first + i: t for i, t in _pc_targets(ow[first:first + n], p["new"]).items()})

    def expect(va):
        for p in pieces:
            if p["old"] <= va < p["old"] + p["size"]:
                return p["new"] + va - p["old"]
        return table[va]
    if set(dt) != set(ot):
        raise ValueError("重定位后 pc 相对指令集合变了")
    for i, target_va in dt.items():
        if ot[i] != expect(target_va):
            raise ValueError(f"指令 {expect(base_old + 4 * i):#x}: 目标 {ot[i]:#x} != 映射 {expect(target_va):#x}")
    changed = set(np.nonzero(dw != ow)[0].tolist())
    consumers = set()                                        # adrp 之后的 add/ldr/str 页内偏移也会变
    for i in dt:
        if (int(dw[i]) & 0x9f000000) == 0x90000000:
            rd = int(dw[i]) & 31
            for j in range(i + 1, min(i + 65, len(dw))):     # relocate_code 沿 CFG 跟随别名，窗口放宽；只是“允许被改”的上界
                y = int(dw[j])
                if (y >> 5) & 31 == rd and ((y & 0x7f800000) == 0x11000000 or (y & 0x3b000000) == 0x39000000):
                    consumers.add(j)
    # relocate_code 沿 CFG 找到的消费者（可能在分支之后、超出上面的窗口）
    consumers |= {(r["pc"] - base_old) // 4 for r in references if r["kind"].startswith("adrp/")}
    extra = sorted(changed - set(dt) - consumers)
    # 按函数切段后，adrp 的消费者可能在一条 b 之后、落进另一段（relocate_code 沿 CFG 跟过去改了 adrp，
    # 但 _pc_targets 的 5 条窗口里看不到配对）。这类 adrp 单独核对：施主页 -> 输出页 必须与某条
    # relocate 记录的消费者引用（旧目标页 -> 新目标页）一致。
    pages = {((r["old"] & ~0xfff) & MASK, (r["new"] & ~0xfff) & MASK) for r in references if r["kind"].startswith("adrp/")}

    def adrp_page(word, pc):
        imm = (((word >> 5) & 0x7ffff) << 2) | ((word >> 29) & 3)
        return ((pc & ~0xfff) + ((imm - (1 << 21) if imm >> 20 else imm) << 12)) & MASK

    def new_pc(old_pc):
        p = next(q for q in code if q["old"] <= old_pc < q["old"] + q["size"])
        return p["new"] + old_pc - p["old"]
    extra = [i for i in extra if not ((int(dw[i]) & 0x9f000000) == 0x90000000 and (int(ow[i]) & 0x9f00001f) == (int(dw[i]) & 0x9f00001f)
             and (adrp_page(int(dw[i]), base_old + 4 * i), adrp_page(int(ow[i]), new_pc(base_old + 4 * i))) in pages)]
    if extra:
        i = extra[0]
        raise ValueError(f"有非 pc 相对/adrp 消费者的指令字被改动：{len(extra)} 处，首个施主 {base_old + 4 * i:#x} "
                         f"{int(dw[i]):#010x} -> {int(ow[i]):#010x}")
    return len(dt), len(changed)


def verify(out_path, target, donor, bundle, pieces, rows, references, pointer_refs, added, info, tables=()):
    out = Kernel(out_path)
    old = target.k
    if len(out.data) != len(old.data):
        raise ValueError("输出长度变了")
    if [(s["name"], s["vm"], s["vs"], s["fo"], s["fs"]) for s in out.segs] != \
            [(s["name"], s["vm"], s["vs"], s["fo"], s["fs"]) for s in old.segs]:
        raise ValueError("内核段表变了")
    pinfo = next(s for s in out.segs if s["name"] == "__PRELINK_INFO")
    if len(out.xml) > pinfo["fs"]:
        raise ValueError("plist 超出 __PRELINK_INFO")
    # 1. plist：原有 kext 全不变，新 kext 解析后与预期一致且含 personality
    if set(out.kexts) != set(old.kexts) | {bundle}:
        raise ValueError("kext 集合不对")
    for name, value in old.kexts.items():
        if out.kexts[name] != value:
            raise ValueError(f"{name}: 原有 plist 条目被改动")
    new = out.kexts[bundle]
    if {k: v for k, v in new.items()} != {k: v for k, v in info.items()}:
        raise ValueError("新 kext 的 plist 条目与预期不一致")
    # 2. KASLR 表
    slots = out.slide_slots()
    if slots != old.slide_slots() + added:
        raise ValueError("KASLR 表不是 旧表 + 新槽")
    base = next(s["vm"] for s in out.segs if s["name"] == "__PRELINK_TEXT")
    if any(not 0 <= a - base < 1 << 32 or a & 3 for a in added) or len(set(slots)) != len(slots):
        raise ValueError("新 KASLR 槽越界、未 4 字节对齐或重复（kmod_info 的 packed 槽只 4 对齐）")
    kmod = new["_PrelinkKmodInfo"]
    if kmod + 0x9c in set(slots) or not {kmod + 0xb4, kmod + 0xbc} <= set(added):
        raise ValueError("kmod_info 槽规则不满足")
    ranges = [(p["new"], p["new"] + p.get("slot_size", p["size"]), p["name"]) for p in pieces]
    for a in added:
        if not any(lo <= a and a + 8 <= hi for lo, hi, _ in ranges):
            raise ValueError(f"新槽 {a:#x} 不在新段内")
    valid = [(s["vm"], s["vm"] + s["vs"]) for s in out.segs if s["vs"] and not s["name"].startswith("__PLK_LINKEDIT")]

    def mapped(va):
        return any(lo <= va < hi for lo, hi in valid)
    for r in pointer_refs:
        value = struct.unpack("<Q", out.read(r["new_slot"], 8))[0]
        if value != r["new"] or not mapped(value):
            raise ValueError(f"槽 {r['new_slot']:#x} 内容 {value:#x} 不对或不在映射内")
    # 3. 头链
    chain = verify_header_chain(out, expected=(bundle,))
    if len(chain) != len(prelink_text_chain(old)[0]) + bool(pieces[0].get("split")):
        raise ValueError("头链长度变了")
    header = out.segments(out.offset(new["_PrelinkExecutableLoadAddr"]))
    listed = sorted((s["vm"], s["vs"]) for s in out.ksegments(bundle) if s["vs"])
    if listed != sorted((p["new"], p.get("slot_size", p["size"])) for p in pieces):
        raise ValueError("段命令（含 plist 记的切段）与布局不一致")
    segs = {s["name"]: s for s in header}
    for p in pieces:
        if p["name"] == "__TEXT_EXEC" and not p.get("primary", True):
            continue
        s = segs[p["name"]]
        size = p.get("slot_size", p["size"])
        if (s["vm"], s["vs"], s["fs"], s["fo"]) != (p["new"], size, size, out.offset(p["new"])):
            raise ValueError(f"{p['name']} 段命令与布局不一致")
        own = [q for q in pieces if q["name"] == p["name"]]
        for sec in s["sections"]:
            if not any(q["new"] <= sec["addr"] < q["new"] + q.get("slot_size", q["size"]) for q in own):
                raise ValueError(f"{p['name']},{sec['name']} 超出段")
    if any(s["name"] == "__LINKEDIT" for s in donor.k.ksegments(bundle)) and header[-1]["name"] != "__LINKEDIT":
        raise ValueError("段顺序异常")
    # 4. 字节差异只在新区域与 __PRELINK_INFO
    a, b = np.frombuffer(old.data, dtype=np.uint8), np.frombuffer(out.data, dtype=np.uint8)
    diff = np.nonzero(a != b)[0]
    split = pieces[0].get("split")
    stub = [(out.offset(split["address"]), out.offset(split["address"]) + 0x100)] if split else []
    allowed = sorted([(pinfo["fo"], pinfo["fo"] + pinfo["fs"])] + stub +
                     [(out.offset(lo), out.offset(lo) + hi - lo) for lo, hi, _ in ranges])
    starts = np.array([x[0] for x in allowed])
    ends = np.array([x[1] for x in allowed])
    pos = np.searchsorted(starts, diff, side="right") - 1
    bad = diff[(pos < 0) | (diff >= ends[np.maximum(pos, 0)])]
    if len(bad):
        raise ValueError(f"{len(bad)} 字节在允许范围外被改动，首个 {int(bad[0]):#x}")
    # 5. 新段区域在写入前必须全零（check_region 已验），此处复核施主 __TEXT 之外的空槽尾部仍为零
    # 6. 代码独立复核：逐条 pc 相对指令/adrp 配对，输出目标 == remap(施主目标)；其余指令字逐字不变
    table = {r["address"]: r["target"] for r in rows}
    groups = {}
    for p in pieces:
        if p["kind"] == "code":
            groups.setdefault(p["name"], []).append(p)
    dt_total = changed_total = 0
    for code in groups.values():
        dt_n, changed_n = _verify_code(out, donor, pieces, code, table, references, tables)
        dt_total += dt_n
        changed_total += changed_n
    # 7. 外部目标属主：映射结果必须落在对应属主（内核或同名 kext）的段内
    tk = KC(out_path, out_path.parent / "cache")
    for r in rows:
        if r.get("target") is None:
            continue
        owner = tk.owner(r["target"])
        if owner is None or (r["method"] != "override" and r.get("owner") and owner[0] != r["owner"]):
            raise ValueError(f"外部 {r['address']:#x} -> {r['target']:#x} 属主 {owner} != {r.get('owner')}")
    return dict(chain_headers=len(chain), slots_total=len(slots), slots_added=len(added),
                pc_relative=dt_total, changed_words=changed_total, diff_bytes=int(len(diff)),
                plist_used=len(out.xml), plist_capacity=pinfo["fs"])
