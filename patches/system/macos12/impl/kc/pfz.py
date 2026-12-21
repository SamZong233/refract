"""把 macOS 的 PFZ（OSAtomicFifo 入队/出队）代码放进 iOS 内核建好但空着的 commpage 文本页，见 pfz.S。

定位：commpage 初始化引用 "commpage 64-bit"；它前面调 pmap_create_sharedpages(&data, &text_kernel,
&text_user)，第二个出参（add x1, sp, #K）随后被 ldr xA, [sp, #K]; adrp; str xA, [xB, #…] 存进全局。
挂钩点就是这条 str：iOS 只存不用，macOS 的 commpage_text_populate 用它拷 PFZ 代码。
"""
import json
import struct
from pathlib import Path

from core.assembly import assemble
from patches.lib.cave import allocate_prelink
from patches.lib.kernel import Kernel, text_refs

NOP = 0xd503201f
MARK = b"commpage 64-bit\0"


def _branch(pc, target):
    delta = target - pc
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError(f"branch out of range: {pc:#x}->{target:#x}")
    return 0x14000000 | ((delta >> 2) & 0x3ffffff)


def _hook_from(kernel, word, site):
    call = next(pc for pc in range(site, site - 0x80, -4) if word(pc) >> 26 == 0x25)
    x1 = word(call - 8)
    if x1 & 0xffc003ff != 0x910003e1:                       # add x1, sp, #K
        raise ValueError("pmap_create_sharedpages 第二个出参不是 sp 相对")
    k = (x1 >> 10) & 0xfff
    for pc in range(call + 4, site, 4):
        ldr, adrp, st = word(pc), word(pc + 4), word(pc + 8)
        if ldr & 0xffc003e0 == 0xf94003e0 and ((ldr >> 10) & 0xfff) * 8 == k \
                and adrp & 0x9f000000 == 0x90000000 and st & 0xffc00000 == 0xf9000000 \
                and (st >> 5) & 31 == adrp & 31 and st & 31 == ldr & 31 == 8:
            return pc + 8
    raise ValueError("commpage 文本页内核地址的保存点没找到")


def locate(kernel):
    """特征必须唯一：字符串只出现一次；它的各处引用里恰好一处能定位到保存点。"""
    word = lambda va: struct.unpack_from("<I", kernel.data, kernel.offset(va, 4))[0]
    s = kernel.data.find(MARK)
    if s < 0 or kernel.data.find(MARK, s + 1) >= 0:
        raise ValueError(f"{MARK!r} 不存在或不唯一")
    seg = next(g for g in kernel.segs if g["fo"] <= s < g["fo"] + g["fs"])
    hooks, errors = set(), []
    for site in text_refs(kernel, seg["vm"] + s - seg["fo"]):
        try:
            hooks.add(_hook_from(kernel, word, site))
        except (ValueError, StopIteration) as e:
            errors.append(f"{site:#x}: {e or 'bl 没找到'}")
    if len(hooks) != 1:
        raise ValueError(f"commpage 文本页保存点定位到 {len(hooks)} 处 {sorted(map(hex, hooks))} {errors}")
    return hooks.pop()


def build(input_path, output_dir):
    work = Path(output_dir)
    work.mkdir(parents=True, exist_ok=True)
    kernel = Kernel(input_path)
    data = bytearray(kernel.data)
    hook = locate(kernel)
    code, labels = assemble(Path(__file__).with_suffix(".S"), work / "pfz.o")
    labels = {k.lstrip("_"): v for k, v in labels.items() if not k.startswith("$")}
    base = allocate_prelink(kernel, len(code))
    code = bytearray(code)
    original = struct.unpack_from("<I", kernel.data, kernel.offset(hook, 4))[0]
    for label, word in (("pfz_hook", original), ("pfz_back", _branch(base + labels["pfz_back"], hook + 4))):
        if struct.unpack_from("<I", code, labels[label])[0] != NOP:
            raise ValueError(label)
        struct.pack_into("<I", code, labels[label], word)
    off = kernel.offset(base, len(code))
    data[off:off + len(code)] = code
    struct.pack_into("<I", data, kernel.offset(hook, 4), _branch(hook, base + labels["pfz_hook"]))
    out = work / "kc.pfz.raw"
    out.write_bytes(data)
    report = dict(hook=hex(hook), cave=hex(base), size=len(code),
                  pfz_bytes=labels["pfz_end"] - labels["pfz_start"], output_kernel=str(out))
    (work / "pfz.json").write_text(json.dumps(report, indent=2) + "\n")
    return report
