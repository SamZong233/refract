"""马达（DRV2604）：走 15 的路子，再按 15 → 16 移植。

N56 DT 有 vibrator,drv2604（AppleARMIICDevice 上）。驱动只有 12 的 1.0.1 版；iOS 15 已有经上机验证的
12 → 15 适配（patches/device/t7000/impl/kc/j96/vibration.py：父类 AppleARMPWM 181→182 槽、IICDevice 173→174 槽，
50 处虚调用槽号、10 个覆写槽、外部符号逐个核对）。它的产物是 J96 15 KC 里一个正规 kext
（自带 Mach-O 头、KASLR 槽、plist 条目），所以：
  1. 在原版 J96 上跑 15 的适配，得到 15 版 DRV2604（中间件，只作施主，不上机）；
  2. 用 transplant 把它从 15 KC 搬进 16 KC（外部引用按符号/遮掩代码在同名属主里解析）。
15 与 16 的父类 ABI 相同：AppleARMPWM 136 字节 182 槽、AppleARMIICDevice 160 字节 174 槽（8 Plus 16 与 J96 15 逐项一致）。

transplant 要求施主 __TEXT_EXEC 是一整段：15 适配因 J96 空间零碎把代码切成 __TEXT_EXEC/__TEXT_EXEC2。
这里让两段在中间件里首尾相接（同一块空隙），再把中间件的头规整成一个 __TEXT_EXEC
（段表 __TEXT、__TEXT_EXEC、__DATA_CONST、__DATA、空 __LINKEDIT）。代码字节、指针、槽都不动。
"""
import json
import struct
from pathlib import Path

from patches.device.t7000.impl.kc.j96 import vibration as v15
from patches.lib.kernel import Kernel
from patches.device.t7000.impl.kc.vibration.transplant import BUNDLE

from .transplant.apply import LEGACY_WEAK, transplant_kext

REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
J96 = REPO / "ipsw/cache/derived/ios15-19H422/j96/kernel.raw"
NATIVE12 = REPO / "ipsw/cache/derived/ios15-19H422/n56/kernel.raw"


def _contiguous_allocate(original):
    """__TEXT_EXEC 与 __TEXT_EXEC2 在同一块空隙里首尾相接。"""
    state = {}

    def allocate(kernel, host, size, occupied, *args, **kwargs):
        if host != "__PLK_TEXT_EXEC":
            return original(kernel, host, size, occupied, *args, **kwargs)
        if "next" in state:
            address = state.pop("next")
            if address + size > state["end"]:
                raise ValueError("DRV2604 第二段超出预留")
            return address
        total = size + state.setdefault("second", 0)
        address = original(kernel, host, total, occupied, *args, **kwargs)
        state.update(next=address + size, end=address + total)
        return address
    return allocate, state


def intermediate(output_dir):
    """15 版 DRV2604（J96 KC 里的正规 kext，代码连续，头规整成单 __TEXT_EXEC）。"""
    from patches.device.t7000.impl.kc.vibration.analyze_abi import CODE_END
    from patches.device.t7000.impl.kc.vibration.transplant import SPLIT
    output_dir = Path(output_dir)
    original = v15.allocate
    allocate, state = _contiguous_allocate(original)
    state["second"] = CODE_END - SPLIT + 12
    v15.allocate = allocate
    try:
        raw, audit = v15.adapt_vibration(J96, NATIVE12, output_dir / "v15", j96=J96)
    finally:
        v15.allocate = original
    layout = {p["name"]: p for p in audit["layout"]}
    code1, code2 = layout["__TEXT_EXEC"], layout["__TEXT_EXEC2"]
    if code1["new"] + code1["size"] != code2["new"]:
        raise ValueError("15 中间件的两段代码不相接")
    k = Kernel(raw)
    data = bytearray(k.data)
    header = k.kexts[BUNDLE]["_PrelinkExecutableLoadAddr"]
    hoff = k.offset(header)
    ncmds, sizeofcmds = struct.unpack_from("<II", data, hoff + 16)
    commands, cursor = [], hoff + 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, cursor)
        commands.append(bytearray(data[cursor:cursor + size]))
        cursor += size
    segs = {bytes(c[8:24]).rstrip(b"\0").decode(): c for c in commands if struct.unpack_from("<I", c)[0] == 0x19}
    rest = [c for c in commands if struct.unpack_from("<I", c)[0] != 0x19]
    exec1 = segs["__TEXT_EXEC"]
    total = code1["size"] + code2["size"]
    struct.pack_into("<QQQQ", exec1, 24, code1["new"], total, k.offset(code1["new"]), total)
    struct.pack_into("<Q", exec1, 72 + 40, total)               # __text 节大小
    linkedit = struct.pack("<II16sQQQQiiII", 0x19, 72, b"__LINKEDIT", 0, 0, 0, 0, 1, 1, 0, 0)
    new = [segs["__TEXT"], exec1, segs["__DATA_CONST"], segs["__DATA"], bytearray(linkedit)] + rest
    encoded = b"".join(new)
    if len(encoded) > sizeofcmds:
        raise ValueError("规整后的头变长了")
    struct.pack_into("<II", data, hoff + 16, len(new), len(encoded))
    data[hoff + 32:hoff + 32 + sizeofcmds] = encoded + bytes(sizeofcmds - len(encoded))
    out = output_dir / "kernel.j96-drv2604.raw"
    out.write_bytes(data)
    return out, audit


PWM15 = dict(ctor=0xfffffff005b2d114, dtor=0xfffffff005b2d134, vtable=0xfffffff006d16cf8)   # J96 15


def _pwm_targets(path):
    """目标 KC 里 AppleARMPWM 的构造/析构与 vtable 头（resolver 对这几个短函数判 ambiguous）。
    vtable 由元类 getter 找到（182 槽、136 字节，与 15 一致）；构造函数是唯一一处 adrp+add 引用 vtable 的函数，
    形状与 15 的相同（stp ; mov ; bl IOService 构造 ; adrp ; add ; str ; ldp ; ret），析构紧随其后（b IOService 析构）。"""
    from patches.device.t7000.impl.kc.j96 import audio_support
    k = Kernel(path)
    rows = [r for r in audio_support.classes(k, k.symbols()) if r["name"] == "AppleARMPWM"]
    if len(rows) != 1 or rows[0]["size"] != 136 or len(rows[0].get("slots", ())) != 182:
        raise ValueError("目标 AppleARMPWM 不是 136 字节 182 槽")
    slot0 = rows[0]["vtable"]
    seg = next(s for s in k.ksegments("com.apple.driver.AppleARMPlatform") if s["name"] == "__TEXT_EXEC")
    words = struct.unpack("<%dI" % (seg["fs"] // 4), k.read(seg["vm"], seg["fs"] & ~3))
    hits = []
    for i, w in enumerate(words[:-1]):
        if (w & 0x9f00001f) != 0x90000008:
            continue
        pc = seg["vm"] + 4 * i
        imm = (((w >> 5) & 0x7ffff) << 2) | ((w >> 29) & 3)
        page = (pc & ~0xfff) + ((imm - (1 << 21) if imm >> 20 else imm) << 12)
        y = words[i + 1]
        if (y & 0xffc003ff) == 0x91000108 and page + ((y >> 10) & 0xfff) == slot0:
            hits.append(pc - 12)
    if len(hits) != 1:
        raise ValueError(f"AppleARMPWM vtable 的 adrp+add 引用不唯一: {[hex(h) for h in hits]}")
    ctor = hits[0]
    w = struct.unpack("<8I", k.read(ctor, 32))
    if w[0] != 0xa9bf7bfd or w[1] != 0x910003fd or w[2] >> 26 != 0x25 or w[5] != 0xf9000008 \
            or w[6] != 0xa8c17bfd or w[7] != 0xd65f03c0:
        raise ValueError("AppleARMPWM 构造函数形状与 15 不同")
    if struct.unpack("<I", k.read(ctor + 32, 4))[0] >> 26 != 0x05:
        raise ValueError("AppleARMPWM 析构不是紧随的 b")
    return {PWM15["ctor"]: ctor, PWM15["dtor"]: ctor + 32, PWM15["vtable"]: slot0 - 16}


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    donor, audit = intermediate(output_dir)
    out = output_dir / "kernel.port_vibration.raw"
    report = transplant_kext(Path(input_path), donor, BUNDLE, out, overrides=_pwm_targets(input_path),
                             cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    (output_dir / "port_vibration.json").write_text(json.dumps(dict(intermediate=dict(
        layout=audit["layout"]), transplant=report), indent=1, default=hex))
    return dict(output_kernel=str(out), layout=report["layout"], verify=report["verify"])
