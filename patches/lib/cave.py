"""在内核可执行段的零填充区里找一段不与已有内容重叠的代码空间。

只看“全零”会把先前 cave 内部或尾部的零（.space 表、零常量、未用完的恢复表行）当成空闲，
后面的步骤再分配就会覆盖它们。所以本进程内分配过的区间记账，每条记录带上分配时的内核对象和
内核身份（主 Mach-O 的 LC_UUID；打补丁不改它，同一份原版内核的各步输出身份相同）：
- 同一个 Kernel 对象上分配过的区间一律不再给（调用方可能还没写入，区间仍是零）；
- 身份相同的其它 Kernel 对象（后续步骤重新读入的输出内核）上，账本区间里只要还有非零字节，
  就说明那块 cave 已经用上了，整段（含内部的零）都不给。全零说明这条谱系没用它，不挡；
- 身份不同的内核（同一进程里构建的另一份内核）的记录与本内核无关，直接忽略，
  免得别的内核在同一地址的已有内容把这里的空闲区挡掉。
读不到 LC_UUID 的一方按“身份未知”处理，退回到上面第二条的检查（保守）。
账本只在一次构建进程里有效；从缓存的中间内核续建时，先前进程分配的 cave 只能靠非零内容识别。
"""
import re
import struct
import weakref

_LEDGER = []        # (lo, hi, weakref(kernel), 内核身份或 None)
_LC_UUID = 0x1b
_UNKNOWN = object()  # _taken 的调用方没先算身份


def _identity(kernel):
    """主 Mach-O 的 LC_UUID；不是能解析的 Mach-O（或没有 LC_UUID）时返回 None。"""
    try:
        for cmd, raw in kernel.commands(0):
            if cmd == _LC_UUID and len(raw) >= 24:
                return bytes(raw[8:24])
    except (AttributeError, ValueError, struct.error):
        pass
    return None


def reserve(kernel, lo, hi):
    """登记一段已占用的 cave（自行找空间的调用方也可以登记）。"""
    _LEDGER.append((lo, hi, weakref.ref(kernel), _identity(kernel)))


def _taken(kernel, lo, hi, identity=_UNKNOWN):
    if identity is _UNKNOWN:
        identity = _identity(kernel)
    for a, b, ref, owner in _LEDGER:
        if not (lo < b and a < hi):
            continue
        if ref() is kernel:
            return True
        if owner is not None and identity is not None and owner != identity:
            continue               # 另一份内核的账，与本内核无关
        try:
            if any(kernel.read(a, b - a)):
                return True
        except ValueError:
            return True
    return False


def _grant(kernel, address, size):
    reserve(kernel, address, address + size)
    return address


def allocate_hook(kernel, size):
    host = next(s for s in kernel.segs if s["name"] == "__TEXT_EXEC")
    start = max(s["addr"] + s["size"] for s in host["sections"])
    end = host["vm"] + host["fs"]
    claims = kernel.claims()
    identity = _identity(kernel)
    for gap in re.finditer(rb"\0{%d,}" % size, kernel.read(start, end - start)):
        address = (start + gap.start() + 15) & ~15
        while address + size <= start + gap.end():
            if (not any(address < hi and lo < address + size for lo, hi, _ in claims)
                    and not _taken(kernel, address, address + size, identity)):
                return _grant(kernel, address, size)
            address += 16
    raise ValueError("内核执行段没有可用的代码空间")


def allocate_section_padding(kernel, size, segment="__TEXT_EXEC"):
    """段内节与节之间的零填充（如 __hib_text 与 __text 之间）；离前一节尾留 0x100，权限按段（RX）。"""
    host = next(s for s in kernel.segs if s["name"] == segment)
    sections = sorted((s["addr"], s["addr"] + s["size"]) for s in host["sections"])
    identity = _identity(kernel)
    for (_, end), (start, _) in zip(sections, sections[1:]):
        lo = (end + 0x10F) & ~0xF
        if lo + size <= start and not any(kernel.read(lo, start - lo)) and not _taken(kernel, lo, start, identity):
            return _grant(kernel, lo, size)
    raise ValueError(f"{segment} 节间没有 {size:#x} 字节的零填充")


def allocate_prelink(kernel, size, near=None, reach=1 << 20):
    """Use only unclaimed, file-backed, zero padding of executable prelink text.

    Existing nonzero hooks are skipped, including hooks inserted by other
    stages. No metadata/pointer slides are needed: payloads are PC-relative.
    near: the cave must be within reach of this address (b.cond/cbz reach ±1MB).
    """
    host = next(s for s in kernel.segs if s["name"] == "__PLK_TEXT_EXEC")
    if not host["prot"] & 4:
        raise ValueError("__PLK_TEXT_EXEC 不可执行")
    lower, upper = host["vm"], host["vm"] + host["fs"]
    if near is not None:
        lower, upper = max(lower, near - reach + 16), min(upper, near + reach - size)
    claims = sorted((max(lower, lo), min(upper, hi)) for lo, hi, _ in kernel.claims()
                    if lo < upper and lower < hi)
    cursor = lower
    identity = _identity(kernel)
    for lo, hi in claims + [(upper, upper)]:
        start = (cursor + 15) & ~15
        if start + size <= lo:
            gap = kernel.read(start, lo - start)
            # A previously allocated cave can occupy a prefix of the same gap.
            for offset in range(0, len(gap) - size + 1, 16):
                if not any(gap[offset:offset + size]) and not _taken(kernel, start + offset, start + offset + size, identity):
                    return _grant(kernel, start + offset, size)
        cursor = max(cursor, hi)
    raise ValueError(f"__PLK_TEXT_EXEC 没有 {size:#x} 字节的空闲代码空间")
