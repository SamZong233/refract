"""OpenGL 走 GPU：A8X 的加速器（iOS 内核）不声明 IOGLBundleName，libGFXShared 于是找不到 GL 渲染器插件，只剩软件渲染。

macOS 的 OpenGL（libGFXShared）枚举 IOAccelerator 时读 IOGLBundleName，按它加载 /System/Library/Extensions/<名>.bundle；
Apple Silicon 上是 "AppleMetalOpenGLRenderer"（OpenGL 跑在 Metal 上）。iOS 版 AGX 驱动只声明 IOGLESBundleName，属性也不让
用户态补（IORegistryEntrySetCFProperty 返回 kIOReturnUnsupported）。这里在 libGFXShared 读完属性后的分支处接一个跳板：
读到了就照旧；读不到就用 CFStringCreateWithCString 造 "AppleMetalOpenGLRenderer"（与 IORegistryEntryCreateCFProperty
一样是 +1 引用，后面的 CFRelease 不变），再走原来的路径。

0x1E1ABCBE4  bl  IORegistryEntryCreateCFProperty(entry, CFSTR("IOGLBundleName"), …)
0x1E1ABCBE8  cbz x0, 0x1E1ABCDC4          ← 换成 b 跳板（读不到属性就跳过这块显卡）
跳板放在代码映射里的全零区（与 lse_tramp 同一套找法，排在它前面）。调用返回点之后 x1–x17 本来就是可破坏的，
blr 改掉的 x30 函数尾声会从栈上恢复。

配套（ipados.py、agx_shim.c）：iPadOS 的 GLVM 插件与中继、MTLCompiler 片元输入格式一处、baseInstance 与 dispatchThreads。
"""
import struct

from patches.device.t7001.macos12.impl.rootfs import lse_tramp as L

SITE = 0x1E1ABCBE8
SITE_WORD = 0xB4000EE0                   # cbz x0, 0x1E1ABCDC4
SKIP = 0x1E1ABCDC4
CF_STRING_CREATE = 0x180376FF0           # CFStringCreateWithCString（21G115）
NAME = b"AppleMetalOpenGLRenderer\0"
UTF8 = 0x08000100                        # kCFStringEncodingUTF8


def _adrp(pc, target, rd):
    imm = (target >> 12) - (pc >> 12)
    assert -(1 << 20) <= imm < (1 << 20)
    imm &= (1 << 21) - 1
    return 0x90000000 | (imm & 3) << 29 | (imm >> 2) << 5 | rd


def _add_lo12(target, rd, rn):
    return 0x91000000 | (target & 0xFFF) << 10 | rn << 5 | rd


def _cbz_x0(pc, target):
    off = (target - pc) >> 2
    assert -(1 << 18) <= off < (1 << 18)
    return 0xB4000000 | (off & 0x7FFFF) << 5


def block(at):
    """跳板各字（含末尾的字符串，按 4 字节补零）。"""
    back = SITE + 4
    w = [0] * 13
    w[0] = _cbz_x0(at, at + 8)                         # 读到属性 → 回原处
    w[1] = L.enc_b(at + 4, back)
    w[2] = 0xD2800000                                  # movz x0, #0（kCFAllocatorDefault）
    s = at + 4 * len(w)
    w[3] = _adrp(at + 12, s, 1)
    w[4] = _add_lo12(s, 1, 1)
    w[5] = 0x52800002 | (UTF8 & 0xFFFF) << 5           # movz w2, #0x100
    w[6] = 0x72A00002 | (UTF8 >> 16) << 5              # movk w2, #0x800, lsl #16
    w[7] = _adrp(at + 28, CF_STRING_CREATE, 16)
    w[8] = _add_lo12(CF_STRING_CREATE, 16, 16)
    w[9] = 0xD63F0200                                  # blr x16
    w[10] = _cbz_x0(at + 40, at + 48)
    w[11] = L.enc_b(at + 44, back)
    w[12] = L.enc_b(at + 48, SKIP)
    data = NAME + b"\0" * (-len(NAME) % 4)
    return w + list(struct.unpack(f"<{len(data) // 4}I", data))


def _branch_target(pc, word):
    off = word & 0x3FFFFFF
    if off & (1 << 25):
        off -= 1 << 26
    return pc + 4 * off


def _write(cache, at, words, allow):
    """把 words 写到 at 起；每个位置原来的字必须满足 allow(i, 原字)。返回改动的 (文件, 偏移)。"""
    changed = []
    for i, x in enumerate(words):
        bf, bo = cache.loc(at + 4 * i)
        cur = struct.unpack_from("<I", bf, bo)[0]
        if cur == x:
            continue
        if not allow(i, cur):
            raise ValueError(f"{at + 4 * i:#x} 不是空闲区，也不是本跳板")
        struct.pack_into("<I", bf, bo, x)
        changed.append((cache.paths[cache.f.index(bf)], bo))
    return changed


def _old_length(cache, at):
    """已写入的跳板有多少字：以 NAME 结尾（按 4 字节补零）。找不到说明 at 处不是本跳板。"""
    data = cache.read(at, 4 * 32)
    end = bytes(data).find(NAME) if data is not None else -1
    if end < 0 or (struct.unpack_from("<I", data, 0)[0] & 0xFF00001F) != 0xB4000000:   # 开头是 cbz x0
        raise ValueError(f"{at:#x} 处不是 gl_renderer 的跳板（找不到 {NAME!r}）")
    return (end + len(NAME) + 3) // 4


def apply(paths):
    cache = L.Cache(paths, write=True)
    f, off = cache.loc(SITE)
    word = struct.unpack_from("<I", f, off)[0]
    if word != SITE_WORD:
        if (word >> 26) != 5:
            raise ValueError(f"{SITE:#x} 原指令不符（缓存版本不对）")
        # 已打过：按现在的 block() 重新生成原处的跳板（缓存层复用时 gen 的修正也要落到盘上）。
        # 原跳板以外只许覆盖全零字（不碰后来 lse_tramp 放进同一空闲区的东西）。
        at = _branch_target(SITE, word)
        words = block(at)
        old = _old_length(cache, at)
        changed = _write(cache, at, words, lambda i, cur: i < old or cur == 0)
        if len(words) < old:                           # 新跳板变短：清掉旧的尾巴
            changed += _write(cache, at + 4 * len(words), [0] * (old - len(words)), lambda i, cur: True)
    else:
        zone = min((z for z in L.free_zones(cache) if abs(z[0] - SITE) < 100 << 20 and z[1] - z[0] >= 0x30 + 4 * 20),
                   key=lambda z: abs(z[0] - SITE))
        at = zone[0] + 0x20
        changed = _write(cache, at, block(at), lambda i, cur: cur == 0)
        struct.pack_into("<I", f, off, L.enc_b(SITE, at))
        changed.append((cache.paths[cache.f.index(f)], off))
    for m in cache.f:
        m.flush()
    return changed
