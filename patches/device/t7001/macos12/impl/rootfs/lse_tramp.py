"""DSC 用户态跳板：A8/A8X（ARMv8.0）没有的 LSE/CAS/CASP 原子指令和 FP16 比较/立即数，在 dyld shared cache 里换成原生代码。

macOS 12 的系统库按 ARMv8.4+ 编译，这些指令在 A8X 上每条都陷入内核模拟（kc.macos_lse_emul），约 450 ns 一条；
swift_retain/swift_release、objc_retain/release、CFRetain/Release、os_unfair_lock、malloc、pthread_mutex 里到处都是，
界面卡顿主要来自这里。这里把每条指令换成 `b 跳板`，跳板用 LDXR/STXR（或 LDXP/STXP、FCVT）做同样的事，再跳回下一条。

做法（全部在构建时对用户自己的缓存算，不写死地址）：
- 只处理 WHITELIST 里的镜像（系统基础库、界面、音视频、网络、WebKit/JSC、Swift/SwiftUI 等），只看 __text 之类的代码节；
- 形式：CAS/CASA/CASL/CASAL（字节、半字、字、双字）、CASP（双字对、四字对）、LDADD*、LDSET*、LDCLR*、LDEOR*、SWP*；FCMP(E) Hn、FMOV Hd,#imm；
  LDSMAX 等比较类要改 NZCV，不动；
- 内存序照搬：acquire -> LDAXR，release -> STLXR；不改 NZCV（比较用 EOR+CBNZ）；LDXR 与 STXR 之间不访存；
  CASP 比较失败时把读到的值原样 STXP 回去，保证返回的旧值是原子读到的（同 LLVM 无 LSE 时的展开）；
- 临时寄存器：先找确定已死的（保守活跃性分析：文本分析与 capstone 的读集合取并集，800 条内看不完一律当活着），
  不够就保存在 sp-128 以下（一个/两个寄存器在 sp-144 起，三个在 sp-160 起；不碰 128 字节红区，sp 保持 16 对齐），保存/恢复都在 LDXR/STXR 区间外；
- FCMP(E) Hn,Hm -> 存 q30/q31，FCVT 成单精度再 FCMP(E)，恢复（半精度转单精度精确；FPCR.FZ16=0 时 NZCV/FPSR 相同）；
  FMOV Hd,#imm -> MOVZ Wt,#位模式 ; FMOV Sd,Wt（同样清掉 Vd 其余位）；
- 跳板放在可执行映射里、镜像 __TEXT 段之内、不属于镜像头或任何节的全零区（段内对齐填充；>= 256 字节，前留 0x20、后留 0x10），
  离原指令 ±120 MiB 以内；缓存元数据区一概不用；放不下就不改（这些指令照旧陷入内核模拟，结果正确、只是慢）。
- 放置率：每次构建都在日志里打一行"找到/放下"（LSE 与 FP16 分开，另列没放下最多的镜像），并写进
  macos-userland.json 的 dsc.patch_reports.lse_tramp；任一类放下率低于 PLACED_WARN 时打警告（空闲区不够或寄存器不够）。
同一"形状"（指令种类、宽度、内存序、寄存器、临时/保存寄存器）生成的跳板除回跳外逐字相同；tools/lse_tramp/ 按形状逐一
对照真指令（Apple Silicon Mac）与内核模拟（A8X）、并发计数/锁、CASP 双计数，见 docs/j81/macos12.md。
"""
import json
import mmap
import os
import re
import struct
from multiprocessing import get_context

import numpy as np

from core import log

# ---------------------------------------------------------------- 处理范围
FRAMEWORKS = set("""CoreFoundation Foundation AppKit CoreGraphics QuartzCore CoreText ImageIO IOSurface Metal CoreVideo CoreMedia MediaToolbox
VideoToolbox AVFCore AVFoundation AudioToolbox AudioToolboxCore CoreAudio CFNetwork Network Security LaunchServices SkyLight HIToolbox
CoreUI ViewBridge UIFoundation WebKit WebCore JavaScriptCore WebKitLegacy CoreServicesInternal CarbonCore OSServices AE
SystemConfiguration IOKit CoreDisplay ColorSync CoreImage CoreSVG RenderBox Accelerate vImage libvDSP AppleJPEG
GPUWrangler AGXMetalA8X IOAccelerator DesktopServicesPriv FinderKit AudioSession caulk TextInput
SwiftUI AttributeGraph Combine
FontServices CoreAutoLayout RunningBoardServices HIServices ATS vecLib CoreData""".split())
LIB_PREFIXES = ("/usr/lib/system/", "/usr/lib/swift/", "/usr/lib/libobjc", "/usr/lib/libc++", "/usr/lib/libSystem", "/usr/lib/libz",
                "/usr/lib/libxml2", "/usr/lib/libsqlite3", "/usr/lib/libicucore", "/usr/lib/libnetwork")


def wanted(path):
    if path.startswith("/System/iOSSupport/"):
        return False
    if path.startswith(LIB_PREFIXES):
        return True
    # 嵌套的子框架（CoreServices 里的 CarbonCore、Carbon 里的 HIToolbox、Accelerate 里的 vecLib……）看路径上的每一层
    return any(name in FRAMEWORKS for name in re.findall(r"/([^/]+)\.framework/", path))


def tier(path):
    """放置顺序（近处空闲区有限，常用的先放）。"""
    if path.startswith(("/usr/lib/system/", "/usr/lib/libobjc", "/usr/lib/libc++", "/usr/lib/libSystem")):
        return 1
    name = path.split("/")[-1]
    if path.startswith("/usr/lib/swift/") or name in ("SwiftUI", "AttributeGraph", "Combine", "CoreFoundation", "Foundation", "AppKit",
                                                      "CoreGraphics", "QuartzCore", "SkyLight", "CoreText", "IOSurface", "Metal",
                                                      "CoreVideo", "HIToolbox", "UIFoundation", "ViewBridge", "CoreUI", "CoreDisplay",
                                                      "AGXMetalA8X", "IOAccelerator", "GPUWrangler"):
        return 2
    if name in ("CoreAudio", "AudioToolbox", "AudioToolboxCore", "AudioSession", "caulk", "CoreMedia", "MediaToolbox", "VideoToolbox",
                "AVFCore", "AVFoundation", "ImageIO", "AppleJPEG", "CFNetwork", "libnetwork.dylib", "Network", "Security"):
        return 3
    return {"JavaScriptCore": 4, "WebKit": 5, "WebKitLegacy": 5, "WebCore": 6}.get(name, 7)


# ---------------------------------------------------------------- 缓存读取
def _maps(buf):
    mo, mc = struct.unpack_from("<II", buf, 0x10)
    return [struct.unpack_from("<QQQ", buf, mo + i * 32) for i in range(mc)]


class Cache:
    def __init__(self, paths, write=False):
        self.paths = list(paths)
        self.f = []
        for p in self.paths:
            fd = os.open(p, os.O_RDWR if write else os.O_RDONLY)
            self.f.append(mmap.mmap(fd, 0, access=mmap.ACCESS_WRITE if write else mmap.ACCESS_READ))
            os.close(fd)
        self.all = [(a, s, o, m) for m in self.f for a, s, o in _maps(m)]
        self.code = [next((a, s, o, m) for a, s, o in _maps(m)) for m in self.f]     # 每个文件第一个映射是代码

    def read(self, va, n):
        for a, s, o, m in self.code:
            if a <= va and va + n <= a + s:
                return m[o + va - a:o + va - a + n]
        return None

    def word(self, va):
        b = self.read(va, 4)
        return None if b is None else struct.unpack("<I", b)[0]

    def loc(self, va):
        for a, s, o, m in self.all:
            if a <= va < a + s:
                return m, o + va - a
        return None, None


def images(cache):
    """[(路径, [(代码节起, 止)])]：只取带 S_ATTR_(PURE|SOME)_INSTRUCTIONS 的节。"""
    m = cache.f[0]
    io, ic = struct.unpack_from("<II", m, 0x18)
    if not io:
        io, ic = struct.unpack_from("<II", m, 0x1C0)
    out = []
    for i in range(ic):
        addr, _, _, poff, _ = struct.unpack_from("<QQQII", m, io + 32 * i)
        path = bytes(m[poff:poff + 256]).split(b"\0")[0].decode()
        f, o = cache.loc(addr)
        nc = struct.unpack_from("<I", f, o + 16)[0]
        p, secs = o + 32, []
        for _ in range(nc):
            c, l = struct.unpack_from("<II", f, p)
            if c == 0x19:
                for j in range(struct.unpack_from("<I", f, p + 64)[0]):
                    q = p + 72 + 80 * j
                    b, s = struct.unpack_from("<QQ", f, q + 32)
                    if struct.unpack_from("<I", f, q + 64)[0] & 0x80000400:
                        secs.append((b, b + s))
            p += l
        out.append((path, secs))
    return out


def free_zones(cache, minimum=256, grain=64):
    """可放跳板的全零区：只取可执行映射里、某个镜像 __TEXT 段范围之内、又不属于该镜像头（含加载命令）或任何节的部分，
    即各镜像 __TEXT 段里节与节之间、末节到段尾的对齐填充。缓存头、映射/镜像表、路径串、预建加载器等元数据
    （主缓存与子缓存第一个映射开头、镜像段之外）一概不用，哪怕其中有成片的零。结果按地址排序，确定性不变。"""
    import bisect
    m = cache.f[0]
    io, ic = struct.unpack_from("<II", m, 0x18)
    if not io:
        io, ic = struct.unpack_from("<II", m, 0x1C0)
    sec, text = [], []
    for a in sorted({struct.unpack_from("<Q", m, io + 32 * i)[0] for i in range(ic)}):
        f, o = cache.loc(a)
        if f is None:
            continue
        nc, sz = struct.unpack_from("<II", f, o + 16)
        sec.append((a, a + 32 + sz))
        p = o + 32
        for _ in range(nc):
            c, l = struct.unpack_from("<II", f, p)
            if c == 0x19:
                name = bytes(f[p + 8:p + 24]).rstrip(b"\0")
                vmaddr, vmsize = struct.unpack_from("<QQ", f, p + 24)
                initprot = struct.unpack_from("<i", f, p + 60)[0]
                if name == b"__TEXT" and initprot & 4:
                    text.append((vmaddr, vmaddr + vmsize))
                for j in range(struct.unpack_from("<I", f, p + 64)[0]):
                    b, s = struct.unpack_from("<QQ", f, p + 72 + 80 * j + 32)
                    sec.append((b, b + s))
            p += l

    def merged(spans):
        out = []
        for a, b in sorted(spans):
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return out

    us, text = merged(sec), merged(text)
    ks, tks = [a for a, _ in us], [a for a, _ in text]

    def covered(a, b):
        i = bisect.bisect_right(ks, a) - 1
        return (i >= 0 and us[i][1] > a) or (i + 1 < len(us) and us[i + 1][0] < b)

    def inside_text(a, b):
        """[a, b) 与各 __TEXT 段的交集。"""
        i = max(bisect.bisect_right(tks, a) - 1, 0)
        out = []
        while i < len(text) and text[i][0] < b:
            lo, hi = max(a, text[i][0]), min(b, text[i][1])
            if hi > lo:
                out.append((lo, hi))
            i += 1
        return out

    out = []
    for f in cache.f:
        mo, mc = struct.unpack_from("<II", f, 0x10)
        for k in range(mc):
            b, s, o, _maxprot, initprot = struct.unpack_from("<QQQII", f, mo + 32 * k)
            if not initprot & 4:                        # 只用可执行映射
                continue
            g = grain // 4
            w = np.frombuffer(f, dtype="<u4", count=s // 4, offset=o)
            z = (w[:len(w) // g * g].reshape(-1, g) == 0).all(1)
            idx = np.flatnonzero(np.diff(np.r_[0, z.astype(np.int8), 0]))
            for x, y in zip(idx[::2], idx[1::2]):
                for a, e in inside_text(b + grain * int(x), b + grain * int(y)):
                    if e - a >= minimum and not covered(a, e):
                        out.append([a, e])
    out.sort()
    return out


# ---------------------------------------------------------------- 解码
def decode(w):
    s, n, t = (w >> 16) & 31, (w >> 5) & 31, w & 31
    size = w >> 30
    if (w & 0xBFA07C00) == 0x08207C00 and s % 2 == 0 and t % 2 == 0 and s != 30 and t != 30:      # CASP
        sf = bool(w >> 30 & 1)
        return dict(kind="casp", size=3 if sf else 2, sf=sf, acq=bool(w >> 22 & 1), rel=bool(w >> 15 & 1), s=s, t=t, n=n,
                    pairs=[s + 1, t + 1])
    if (w & 0x3FA07C00) == 0x08A07C00:                                                             # CAS
        return dict(kind="cas", size=size, sf=size == 3, acq=bool(w >> 22 & 1), rel=bool(w >> 15 & 1), s=s, t=t, n=n)
    if (w & 0x3F200C00) == 0x38200000:                                                             # LD<op>/SWP
        kind = {0: "ldadd", 1: "ldclr", 2: "ldeor", 3: "ldset", 8: "swp"}.get((w >> 12) & 15)
        if kind:
            return dict(kind=kind, size=size, sf=size == 3, acq=bool(w >> 23 & 1), rel=bool(w >> 22 & 1), s=s, t=t, n=n)
    return None


def decode16(w):
    if (w & 0xFFE0FC07) == 0x1EE02000:                                                             # FCMP(E) Hn, Hm|#0
        opc = (w >> 3) & 3
        return dict(kind="fcmp", n=(w >> 5) & 31, m=(w >> 16) & 31, zero=bool(opc & 1), e=bool(opc & 2))
    if (w & 0xFFE01FE0) == 0x1EE01000:                                                             # FMOV Hd, #imm
        imm8 = (w >> 13) & 0xFF
        b6 = (imm8 >> 6) & 1
        exp = ((b6 ^ 1) << 4) | ((0b11 if b6 else 0) << 2) | ((imm8 >> 4) & 3)
        return dict(kind="fmovi", d=w & 31, pattern=((imm8 >> 7) << 15) | (exp << 10) | ((imm8 & 15) << 6))
    return None


# ---------------------------------------------------------------- 编码与小汇编器
def _r(r, sf):
    return ("x" if sf else "w") + ("zr" if r == 31 else str(r))


E = dict(
    ldx=lambda sz, acq, t, n: sz << 30 | 0x085F7C00 | (0x8000 if acq else 0) | n << 5 | t,
    stx=lambda sz, rel, s, t, n: sz << 30 | 0x08007C00 | (0x8000 if rel else 0) | s << 16 | n << 5 | t,
    ldxp=lambda sf, acq, t, t2, n: (0xC87F0000 if sf else 0x887F0000) | (0x8000 if acq else 0) | t2 << 10 | n << 5 | t,
    stxp=lambda sf, rel, s, t, t2, n: (0xC8200000 if sf else 0x88200000) | (0x8000 if rel else 0) | s << 16 | t2 << 10 | n << 5 | t,
    mask=lambda sz, d, n: (0x12001C00 if sz == 0 else 0x12003C00) | n << 5 | d,
    eor=lambda sf, d, n, m: (0xCA000000 if sf else 0x4A000000) | m << 16 | n << 5 | d,
    mov=lambda sf, d, m: (0xAA0003E0 if sf else 0x2A0003E0) | m << 16 | d,
    add=lambda sf, d, n, m: (0x8B000000 if sf else 0x0B000000) | m << 16 | n << 5 | d,
    orr=lambda sf, d, n, m: (0xAA000000 if sf else 0x2A000000) | m << 16 | n << 5 | d,
    bic=lambda sf, d, n, m: (0x8A200000 if sf else 0x0A200000) | m << 16 | n << 5 | d,
    sub=lambda sf, d, n, m: (0xCB000000 if sf else 0x4B000000) | m << 16 | n << 5 | d,
)
CLREX = 0xD5033F5F


def enc_b(src, dst):
    off = dst - src
    assert off % 4 == 0 and -(1 << 27) <= off < (1 << 27)
    return 0x14000000 | ((off >> 2) & 0x3FFFFFF)


class Asm:
    def __init__(self):
        self.items, self.lab = [], {}

    def label(self, name):
        self.lab[name] = len(self.items)

    def w(self, word):
        self.items.append(word)

    def cbnz(self, sf, t, name):
        self.items.append(("cbnz", sf, t, name))

    def back(self):
        self.items.append(("back",))

    def words(self, block_va, back_va):
        out = []
        for i, w in enumerate(self.items):
            if isinstance(w, tuple) and w[0] == "cbnz":
                off = 4 * (self.lab[w[3]] - i)
                w = (0xB5000000 if w[1] else 0x35000000) | ((off >> 2) & 0x7FFFF) << 5 | w[2]
            elif isinstance(w, tuple):
                w = enc_b(block_va + 4 * i, back_va)
            out.append(w)
        return out


def need(d):
    if d["kind"] == "casp":
        return 3
    if d["kind"] == "cas":
        return 1
    if d["kind"] in ("ldset", "ldclr"):                      # 不可逆：旧值另存一个寄存器
        return 2 if d["t"] not in (31, d["s"], d["n"]) else 3
    return 1 if d["t"] not in (31, d["s"], d["n"]) else 2


def gen(d, tmp, spill):
    sf, acq, rel, s, t, n = d["sf"], d["acq"], d["rel"], d["s"], d["t"], d["n"]
    sz = d.get("size", 3 if sf else 2)
    a = Asm()

    # 保存区全在 old_sp-128（红区底）以下：一个寄存器 [-144,-136)，两个 [-144,-128)，
    # 三个 stp [-160,-144) + str [-144,-136)（sp 先减 160，str 偏移 +16）。sp 始终 16 对齐。
    def save():
        if len(spill) == 3:
            a.w(0xA9800000 | ((-20) & 0x7F) << 15 | spill[1] << 10 | 31 << 5 | spill[0])   # stp a, b, [sp, #-160]!
            a.w(0xF9000000 | (2 << 10) | 31 << 5 | spill[2])                                # str c, [sp, #16]
        elif len(spill) == 2:
            a.w(0xA9800000 | ((-18) & 0x7F) << 15 | spill[1] << 10 | 31 << 5 | spill[0])
        elif spill:
            a.w(0xF8000C00 | ((-144) & 0x1FF) << 12 | 31 << 5 | spill[0])

    def restore():
        if len(spill) == 3:
            a.w(0xF9400000 | (2 << 10) | 31 << 5 | spill[2])                                # ldr c, [sp, #16]
            a.w(0xA8C00000 | (20 & 0x7F) << 15 | spill[1] << 10 | 31 << 5 | spill[0])      # ldp a, b, [sp], #160
        elif len(spill) == 2:
            a.w(0xA8C00000 | (18 & 0x7F) << 15 | spill[1] << 10 | 31 << 5 | spill[0])
        elif spill:
            a.w(0xF8400400 | (144 & 0x1FF) << 12 | 31 << 5 | spill[0])

    if spill and n == 31:
        raise ValueError("sp 基址不能再往栈上保存")
    save()
    if d["kind"] == "casp":
        x, y, c = tmp
        a.label(1)
        a.w(E["ldxp"](sf, acq, x, y, n))
        a.w(E["eor"](sf, c, x, s))
        a.cbnz(sf, c, 2)
        a.w(E["eor"](sf, c, y, s + 1))
        a.cbnz(sf, c, 2)
        a.w(E["stxp"](sf, rel, c, t, t + 1, n))
        a.cbnz(False, c, 1)
        if not sf:
            a.w(E["mov"](False, s, s))
            a.w(E["mov"](False, s + 1, s + 1))
        restore()
        a.back()
        a.label(2)
        a.w(E["stxp"](sf, rel, c, x, y, n))
        a.cbnz(False, c, 1)
        a.w(E["mov"](sf, s, x))
        a.w(E["mov"](sf, s + 1, y))
        restore()
        a.back()
    elif d["kind"] == "cas":
        x = tmp[0]
        a.label(1)
        a.w(E["ldx"](sz, acq, x, n))
        a.w(E["eor"](sf, x, x, s))
        if sz < 2:
            a.w(E["mask"](sz, x, x))
        a.cbnz(sf, x, 2)
        a.w(E["stx"](sz, rel, x, t, n))
        a.cbnz(False, x, 1)
        if sz < 2 and s != 31:
            a.w(E["mask"](sz, s, s))
        elif not sf and s != 31:
            a.w(E["mov"](False, s, s))
        restore()
        a.back()
        a.label(2)
        a.w(CLREX)
        a.w(E["eor"](sf, x, x, s))
        if sz < 2:
            a.w(E["mask"](sz, x, x))
        if s != 31:
            a.w(E["mov"](sf, s, x))
        restore()
        a.back()
    elif d["kind"] == "swp":
        if t not in (31, s, n):
            x = tmp[0]
            a.label(1)
            a.w(E["ldx"](sz, acq, t, n))
            a.w(E["stx"](sz, rel, x, s, n))
            a.cbnz(False, x, 1)
        else:
            x, y = tmp[0], tmp[1]
            a.label(1)
            a.w(E["ldx"](sz, acq, y, n))
            a.w(E["stx"](sz, rel, x, s, n))
            a.cbnz(False, x, 1)
            if t != 31:
                a.w(E["mov"](sf, t, y))
        restore()
        a.back()
    elif d["kind"] in ("ldset", "ldclr"):                                                          # 新值 = 旧值 | s / 旧值 & ~s
        op = E["orr"] if d["kind"] == "ldset" else E["bic"]
        if t not in (31, s, n):                       # t 兼作 STXR 状态，旧值在 y
            x, y = tmp[0], tmp[1]
            a.label(1)
            a.w(E["ldx"](sz, acq, y, n))
            a.w(op(sf, x, y, s))
            a.w(E["stx"](sz, rel, t, x, n))
            a.cbnz(False, t, 1)
            a.w(E["mov"](sf, t, y))
        else:
            x, y, c = tmp
            a.label(1)
            a.w(E["ldx"](sz, acq, y, n))
            a.w(op(sf, x, y, s))
            a.w(E["stx"](sz, rel, c, x, n))
            a.cbnz(False, c, 1)
            if t != 31:
                a.w(E["mov"](sf, t, y))
        restore()
        a.back()
    else:                                                                                          # ldadd / ldeor（可逆：旧值 = 新值 -/^ s）
        fwd, inv = (E["add"], E["sub"]) if d["kind"] == "ldadd" else (E["eor"], E["eor"])
        if t not in (31, s, n):
            x = tmp[0]
            a.label(1)
            a.w(E["ldx"](sz, acq, t, n))
            a.w(fwd(sf, x, t, s))
            a.w(E["stx"](sz, rel, t, x, n))
            a.cbnz(False, t, 1)
            a.w(inv(sf, t, x, s))
        else:
            x, y = tmp[0], tmp[1]
            a.label(1)
            a.w(E["ldx"](sz, acq, y, n))
            a.w(fwd(sf, x, y, s))
            a.w(E["stx"](sz, rel, y, x, n))
            a.cbnz(False, y, 1)
            if t != 31:
                a.w(inv(sf, t, x, s))
        restore()
        a.back()
    return a


def gen16(d, gtmp=None, gspill=False):
    a = Asm()
    if d["kind"] == "fcmp":
        n, m = d["n"], d["m"]
        x, y = [r for r in range(31, -1, -1) if r not in (n, m)][:2]
        a.w(0xAD800000 | ((-10) & 0x7F) << 15 | y << 10 | 31 << 5 | x)       # stp qx, qy, [sp, #-160]!
        a.w(0x1EE24000 | n << 5 | x)                                         # fcvt sx, hn
        if not d["zero"]:
            a.w(0x1EE24000 | m << 5 | y)
        op = (0x10 if d["e"] else 0) | (0x08 if d["zero"] else 0)
        a.w(0x1E202000 | (0 if d["zero"] else y << 16) | x << 5 | op)
        a.w(0xACC00000 | (10 & 0x7F) << 15 | y << 10 | 31 << 5 | x)          # ldp qx, qy, [sp], #160
        a.back()
    else:
        g = gtmp
        if gspill:
            a.w(0xF8000C00 | ((-144) & 0x1FF) << 12 | 31 << 5 | g)
        a.w(0x52800000 | d["pattern"] << 5 | g)
        a.w(0x1E270000 | g << 5 | d["d"])
        if gspill:
            a.w(0xF8400400 | (144 & 0x1FF) << 12 | 31 << 5 | g)
        a.back()
    return a


# ---------------------------------------------------------------- 保守活跃性
REG = re.compile(r"\b(?:([wx])(\d+)|(wzr|xzr|wsp|sp|fp|lr))\b")
DEFS = set("""mov movz movn mvn add adds sub subs and ands orr orn eor eon bic bics lsl lsr asr ror mul madd msub mneg smaddl umaddl
smsubl umsubl smull umull smulh umulh sdiv udiv neg negs adc adcs sbc sbcs ngc csel csinc csinv csneg cset csetm cinc cinv cneg sxtw
sxth sxtb uxtb uxth ubfx sbfx ubfiz sbfiz ubfm sbfm extr clz cls rbit rev rev16 rev32 adr adrp ldr ldrb ldrh ldrsb ldrsh ldrsw ldur
ldurb ldurh ldursb ldursh ldursw ldp ldpsw ldar ldarb ldarh ldxr ldaxr mrs fmov fcvtzs fcvtzu umov smov""".split())
EXIT = set("ret retaa retab br braa brab braaz brabz blr blraa blrab blraaz blrabz bl svc brk udf hlt eret hvc smc".split())
BR = set("b cbz cbnz tbz tbnz".split())
ALL = (1 << 31) - 1
LIMIT = 800
_c = _md = None


def _regs(txt):
    out = []
    for m in REG.finditer(txt):
        if m.group(1):
            out.append(int(m.group(2)))
        elif m.group(3) == "fp":
            out.append(29)
        elif m.group(3) == "lr":
            out.append(30)
    return out


def _init(paths):
    global _c, _md
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    _c = Cache(paths)
    _md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    _md.detail = True


def _capstone_reads(ins):
    try:
        reads, _ = ins.regs_access()
    except Exception:
        return ALL
    m = 0
    for r in reads:
        name = ins.reg_name(r)
        if name in ("xzr", "wzr", "sp", "wsp", "nzcv"):
            continue
        if name in ("fp", "x29"):
            m |= 1 << 29
        elif name in ("lr", "x30"):
            m |= 1 << 30
        elif name[0] in "wx" and name[1:].isdigit():
            m |= 1 << int(name[1:])
    return m


def live_at(start):
    node, todo = {}, [start]
    while todo:
        a = todo.pop()
        if a in node:
            continue
        if len(node) >= LIMIT:
            node[a] = (ALL, 0, [])
            continue
        b = _c.read(a, 4)
        ins = next(_md.disasm(b, a), None) if b else None
        if ins is None:
            node[a] = (ALL, 0, [])
            continue
        mn, op = ins.mnemonic, ins.op_str
        base = mn.split(".")[0]
        if base in EXIT:
            node[a] = (ALL, 0, [])
            continue
        rs = _regs(op)
        use = dfn = 0
        succ = [a + 4]
        if base in BR:
            tgt = int(op.rsplit("#", 1)[1], 16)
            succ = [tgt] if mn == "b" else [a + 4, tgt]
            for r in rs:
                use |= 1 << r
        elif base in DEFS and rs and op.split(",")[0].strip() in (f"w{rs[0]}", f"x{rs[0]}", "fp", "lr"):
            k = 2 if base in ("ldp", "ldpsw") else 1
            d = rs[:k]
            if k == 2 and not op.split(",")[1].strip().startswith(("w", "x")):
                d = rs[:1]
            for r in rs[len(d):]:
                use |= 1 << r
            for r in d:
                if r in rs[len(d):] or rs[:len(d)].count(r) > 1:
                    use |= 1 << r
                else:
                    dfn |= 1 << r
        else:
            for r in rs:
                use |= 1 << r
        use |= _capstone_reads(ins)
        use &= ALL
        dfn &= ALL & ~use
        node[a] = (use, dfn, succ)
        todo += [s for s in succ if s not in node]
    live = {a: 0 for a in node}
    changed = True
    while changed:
        changed = False
        for a, (use, dfn, succ) in node.items():
            out = 0
            for s in succ:
                out |= live.get(s, ALL)
            v = use | (out & ~dfn)
            if v != live[a]:
                live[a] = v
                changed = True
    return live[start]


ORDER = list(range(9, 16)) + list(range(0, 9)) + [16, 17] + list(range(19, 29))


def analyse(va):
    w = _c.word(va)
    d = decode(w)
    if d is not None:
        live = live_at(va + 4)
        banned = {d["s"], d["t"], d["n"], 18, 29, 30, 31, *d.get("pairs", ())}
        dead = [r for r in ORDER if r not in banned and not live >> r & 1]
        k = need(d)
        if len(dead) >= k:
            return (va, w, "lse", d, (dead[:k], []))
        free = [r for r in list(range(9, 16)) + list(range(19, 29)) if r not in banned]
        tmp = dead + [r for r in free if r not in dead][:k - len(dead)]
        spill = tmp[len(dead):]
        if spill and d["n"] == 31:
            return None
        return (va, w, "lse", d, (tmp, spill))
    d = decode16(w)
    if d is not None:
        if d["kind"] == "fcmp":
            return (va, w, "fp16", d, (None, False))
        live = live_at(va + 4)
        dead = [r for r in ORDER if not live >> r & 1]
        return (va, w, "fp16", d, (dead[0], False) if dead else (9, True))
    return None


# ---------------------------------------------------------------- 计划与写入
PLACED_WARN = 0.95          # 任一类（LSE / FP16）放下率低于它就警告
WORST = 10                  # 统计里列出没放下最多的几个镜像
last_report = None          # 最近一次 apply 的放置统计（userland 收进 macos-userland.json）


def _stats(found, placed, unsupported, sites):
    """放置统计（可写进 JSON）：LSE 与 FP16 分开计数，另列没放下最多的镜像。
    found：analyse 认出的全部；placed：放下的；unsupported：认出是 LSE 但没法安全改写的（sp 基址又要往栈上保存寄存器）。"""
    out = {k: {"found": 0, "placed": 0, "no_zone": 0} for k in ("lse", "fp16")}
    out["lse"]["no_register"] = len(unsupported)
    out["lse"]["found"] += len(unsupported)
    per = {}

    def image(va):
        return per.setdefault(sites[va], {"lse": [0, 0], "fp16": [0, 0]})

    for va in unsupported:
        image(va)["lse"][0] += 1
    for va, _, kind, *_ in found:
        out[kind]["found"] += 1
        image(va)[kind][0] += 1
    for va, kind in placed:
        out[kind]["placed"] += 1
        image(va)[kind][1] += 1
    for k in ("lse", "fp16"):
        s = out[k]
        s["no_zone"] = s["found"] - s["placed"] - s.get("no_register", 0)
        s["ratio"] = round(s["placed"] / s["found"], 4) if s["found"] else 1.0
    missed = sorted(((sum(c[0] - c[1] for c in v.values()), p, v) for p, v in per.items()), key=lambda t: (-t[0], t[1]))
    out["worst_images"] = [{"image": p, "missed": m, **v} for m, p, v in missed[:WORST] if m]
    return out


def _log_stats(s):
    lse, fp16 = s["lse"], s["fp16"]
    log.log(f"lse_tramp 放置：LSE/CAS/CASP {lse['placed']}/{lse['found']}（{lse['ratio']:.1%}；没放下：无空闲区 "
            f"{lse['no_zone']}、无可用寄存器 {lse['no_register']}），FP16 {fp16['placed']}/{fp16['found']}"
            f"（{fp16['ratio']:.1%}；无空闲区 {fp16['no_zone']}）")
    worst = "；".join(f"{w['image'].rsplit('/', 1)[-1]} 差 {w['missed']}（LSE {w['lse'][1]}/{w['lse'][0]}、"
                     f"FP16 {w['fp16'][1]}/{w['fp16'][0]}）" for w in s["worst_images"][:5])
    if worst:
        log.log(f"lse_tramp 没放下最多的镜像：{worst}")
    low = [name for name, k in (("LSE/CAS/CASP", lse), ("FP16", fp16)) if k["ratio"] < PLACED_WARN]
    if low:
        log.warn(f"!!! lse_tramp：{'、'.join(low)} 放下率低于 {PLACED_WARN:.0%}，没放下的指令仍陷入内核模拟（约 450 ns 一条），"
                 f"界面会明显变慢；检查空闲区（free_zones）是否被前面的 DSC 补丁占用，或缓存版本是否变了")


def plan(paths, processes=None, stats=None):
    """返回 [(va, 原指令, 跳转指令, 跳板地址, 跳板各字, 种类, 解码, 临时寄存器信息, 镜像路径)]（先 LSE/CAS/CASP，后 FP16）。
    临时寄存器信息：LSE 为 (临时寄存器, 其中需保存到栈上的)，FP16 为 (FMOV 用的通用寄存器, 是否保存)。
    给了 stats（dict）就填入放置统计（见 _stats）。"""
    cache = Cache(paths)
    sites = {}
    for path, secs in images(cache):
        if not wanted(path):
            continue
        for b, e in secs:
            raw = cache.read(b, e - b)
            if raw is None:
                continue
            w = np.frombuffer(raw, dtype="<u4")
            hit = (((w & 0x3F200C00) == 0x38200000) | ((w & 0x3FA07C00) == 0x08A07C00) | ((w & 0xBFA07C00) == 0x08207C00)
                   | ((w & 0xFFE0FC07) == 0x1EE02000) | ((w & 0xFFE01FE0) == 0x1EE01000))
            for i in np.flatnonzero(hit):
                sites[b + 4 * int(i)] = path
    order = sorted(sites, key=lambda va: (tier(sites[va]), va))
    with get_context("spawn").Pool(processes or os.cpu_count(), initializer=_init, initargs=(list(paths),)) as pool:
        results = pool.map(analyse, order, chunksize=64)
    found = [r for r in results if r]
    # analyse 返回 None 的：多数是掩码误中（解码不出），其余是认出的 LSE 但没法安全改写（计入"没放下"）
    unsupported = [va for va, r in zip(order, results) if r is None and decode(cache.word(va)) is not None]
    found = [r for r in found if r[2] == "lse"] + [r for r in found if r[2] == "fp16"]
    zones = free_zones(cache)
    head, tail, used = 0x20, 0x10, {}
    out = []
    for va, w, kind, d, x in found:
        a = gen(d, *x) if kind == "lse" else gen16(d, *x)
        size = 4 * len(a.items)
        z = min((z for z in zones if abs(z[0] - va) < 120 << 20 and z[1] - tail - (z[0] + head + used.get(z[0], 0)) >= size),
                key=lambda z: abs(z[0] - va), default=None)
        if z is None:                               # 附近没有放得下的空闲区：不改，计入统计
            continue
        blk = z[0] + head + used.get(z[0], 0)
        used[z[0]] = used.get(z[0], 0) + (size + 15) // 16 * 16
        out.append((va, w, enc_b(va, blk), blk, a.words(blk, va + 4), kind, d, x, sites[va]))
    if stats is not None:
        stats.update(_stats(found, [(r[0], r[5]) for r in out], unsupported, sites))
    return out


def apply(paths):
    """DSC 补丁入口（同 patch_words 的约定）：返回 [(文件, 偏移)]。已经换过的指令不再是 LSE/FP16，不会重复处理。
    放置统计打进构建日志，并留在 last_report 给 userland 写进报告。"""
    global last_report
    last_report = None
    stats = {}
    sites = plan(paths, stats=stats)
    _log_stats(stats)
    last_report = stats
    cache = Cache(paths, write=True)
    changed = []
    for va, old, jump, blk, words, *_ in sites:
        writes = [(va, old, jump)] + [(blk + 4 * i, 0, w) for i, w in enumerate(words)]
        for addr, expect, new in writes:
            f, off = cache.loc(addr)
            if f is None or struct.unpack_from("<I", f, off)[0] != expect:
                raise ValueError(f"{addr:#x} 不是预期内容（{expect:#x}）")
        for addr, _, new in writes:
            f, off = cache.loc(addr)
            struct.pack_into("<I", f, off, new)
            changed.append((cache.paths[cache.f.index(f)], off))
    for f in cache.f:
        f.flush()
    return changed
