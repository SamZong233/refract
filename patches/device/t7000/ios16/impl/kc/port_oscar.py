"""M8（Oscar）：把 iPad mini 4（J96）iOS 15.8 的 AppleOscar 移植进 tvOS 16.6 KC（N56 /arm-io/uart8/oscar，
下挂 gyro / accelerometer / compass / pressure / cma）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

16 的 iOS 已没有 Oscar 驱动，只有 J96 15 有（施主）。父类 ABI：IOSlaveProcessor 的 IOSlaveFirmware/Processor/CPU/Endpoint
15 与 16 槽数、大小逐个相同；IOHIDEventService 与 AppleEmbeddedHIDEventService 大小相同（0xc8），但 16 的
IOHIDEventService 在槽 217 新增一个虚函数，AppleEmbeddedHIDEventService 自己的虚函数从 217..228 挪到 218..229。
AppleOscarHIDEventService 及其 5 个子类（加速度计、陀螺仪、指南针、气压、CMA）继承 AppleEmbeddedHIDEventService，
所以先在 J96 副本上把它们改成 16 布局（中间件，只作施主），再用 transplant 搬进 16：
  1. 6 个 vtable：槽 0..216 不变，插入槽 217，原 217..231 后移一格；多出的末槽落在紧随其后的 vtable 头
     offset-to-top 字（全零、非 KASLR 槽；内核无 RTTI/dynamic_cast，不读它），并给它登记 KASLR 槽。
     插入的槽先填施主槽 216 的值（空 ret），搬完后写成目标 AppleEmbeddedHIDEventService 槽 217 的值。
     16 里对任意 IOHIDEventService 调槽 217 的只有 IOHIDFamily 一处，port_audio15 已去虚化。
  2. Oscar 代码里对这 6 类的虚调用（槽 ≥217）偏移 +8，共 10 处（含 CMA 经 adrp 直读父类 vtable 的 1 处）（HID_SITES）。驱动里槽 ≥217 的类只有
     这 6 个和 AppleOscarProcessor（272 槽），其余 0x6c8..0x740 的读取逐处核过、不动（KEEP_SITES）。
"""
import base64
import json
import re
import struct
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant import align
from .transplant.align import auto_overrides
from .transplant.apply import LEGACY_WEAK, transplant_kext
from .transplant.core import KC

BUNDLE = "com.apple.driver.AppleOscar"
HID = "com.apple.iokit.IOHIDFamily"
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
J96 = REPO / "ipsw/cache/derived/ios15-19H422/j96/kernel.raw"
HID_CLASSES = ("AppleOscarHIDEventService", "AppleOscarAccelerometer", "AppleOscarGyro", "AppleOscarCompass",
               "AppleOscarPressure", "AppleOscarCMA")
INSERT = 217            # 16 IOHIDEventService 新增槽
DONOR_SLOTS = 232

# 对 6 个 HID 类对象的虚调用：donor 地址 -> 原偏移（ldr Xt, [Xn, #imm]，改成 imm+8）
HID_SITES = {
    0xfffffff006620cd4: 0x738,   # HID 公共方法（调用者是 6 类共用的槽函数），x19 = this
    0xfffffff006620dc0: 0x728,   # HID 类槽 155，取 this 的槽 229 作 runAction 回调
    0xfffffff00662133c: 0x730,   # HID 公共方法（HID/CMA 槽函数调用），this->槽 230
    0xfffffff006622b40: 0x6c8,   # 加速度计包处理（AppleOscarAccelerometer 槽函数调用）
    0xfffffff006623ae4: 0x6d0,   # 陀螺仪包处理
    0xfffffff006624914: 0x6d8,   # 指南针包处理
    0xfffffff0066256ac: 0x708,   # 气压包处理
    0xfffffff00662a100: 0x700,   # CMA 包处理
    0xfffffff00662a95c: 0x700,   # CMA 槽 132
    0xfffffff00662a3ec: 0x738,   # CMA 槽 229 经 adrp 直调父类 AppleOscarHIDEventService 槽 229（上电门控）
}
# 核过不改的：AppleOscarProcessor 对象（处理器代码区与其 user client 的偶数槽门控包装）、adrp 数据读取
KEEP_SITES = (
    0xfffffff006618c60, 0xfffffff006619e68, 0xfffffff00661d450, 0xfffffff00661d590, 0xfffffff00661d6ac,
    0xfffffff00661db98, 0xfffffff00661ddc8, 0xfffffff00661de1c, 0xfffffff00661deac, 0xfffffff00661df9c,
    0xfffffff00662638c, 0xfffffff0066263c4, 0xfffffff006626468, 0xfffffff006626488, 0xfffffff0066264b4,
    0xfffffff0066264f8, 0xfffffff006626504,
)
LDR = re.compile(r"x(\d+), \[x(\d+), #0x([0-9a-f]+)\]")


def _ldr_sites(k):
    """AppleOscar 代码里所有 ldr Xt,[Xn,#0x6c8..0x740)（不含 x16 的 __stubs）。"""
    import capstone
    md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    seg = next(s for s in k.ksegments(BUNDLE) if s["name"] == "__TEXT_EXEC")
    out = {}
    for i in md.disasm(k.read(seg["vm"], seg["vs"]), seg["vm"]):
        m = LDR.match(i.op_str) if i.mnemonic == "ldr" else None
        if m and m.group(2) != "16" and 0x6c8 <= int(m.group(3), 16) < 0x740:
            out[i.address] = int(m.group(3), 16)
    return out


def _kaslr_append(k, data, added):
    blob = k.info["_PrelinkLinkKASLROffsets"]
    base = next(s["vm"] for s in k.segs if s["name"] == "__PRELINK_TEXT")
    words = list(struct.unpack("<%dI" % (len(blob) // 4), blob))
    words = [words[0] + len(added)] + words[1:] + [a - base for a in added]
    xml = k.xml
    start = xml.index(b"<data>", xml.index(b"_PrelinkLinkKASLROffsets")) + 6
    end = xml.index(b"</data>", start)
    xml = xml[:start] + base64.b64encode(struct.pack("<%dI" % len(words), *words)) + xml[end:]
    pi = next(s for s in k.segs if s["name"] == "__PRELINK_INFO")
    if len(xml) > pi["fs"]:
        raise ValueError("J96 plist 放不下新增 KASLR 槽")
    data[pi["fo"]:pi["fo"] + pi["fs"]] = xml.ljust(pi["fs"], b"\0")


def intermediate(output_dir, cache):
    """J96 副本：6 个 HID 类 vtable 与 9 处虚调用改成 16 布局。返回 (路径, [(类名, donor vtable)])。"""
    k = Kernel(J96)
    data = bytearray(k.data)
    classes = {r["name"]: r for r in align._classes(KC(J96, cache), BUNDLE)}
    parent = {r["name"]: r for r in align._classes(KC(J96, cache), HID)}["AppleEmbeddedHIDEventService"]["metaclass"]
    metas = {parent} | {classes[n]["metaclass"] for n in HID_CLASSES}
    slots = set(k.slide_slots())
    added, tables = [], []
    for name in HID_CLASSES:
        r = classes[name]
        if len(r["slots"]) != DONOR_SLOTS or r["parent_meta"] not in metas:
            raise ValueError(f"{name}: 槽数/父类与预期不符")
        vt = r["vtable"]
        words = list(struct.unpack("<%dQ" % DONOR_SLOTS, k.read(vt, 8 * DONOR_SLOTS)))
        spill = vt + 8 * DONOR_SLOTS
        if struct.unpack("<Q", k.read(spill, 8))[0] or spill in slots:
            raise ValueError(f"{name}: vtable 后一字不是空闲的 offset-to-top")
        new = words[:INSERT] + [words[INSERT - 1]] + words[INSERT:]
        off = k.offset(vt, 8 * len(new))
        data[off:off + 8 * len(new)] = struct.pack("<%dQ" % len(new), *new)
        added.append(spill)
        tables.append((name, vt))
    found = _ldr_sites(k)
    if set(found) != set(HID_SITES) | set(KEEP_SITES) or any(found[a] != imm for a, imm in HID_SITES.items()):
        raise ValueError(f"Oscar 槽 ≥217 读取点与核过的清单不符: {sorted(hex(a) for a in found)}")
    for site, imm in HID_SITES.items():
        off = k.offset(site, 4)
        w = struct.unpack_from("<I", data, off)[0]
        if (w >> 10) & 0xfff != imm // 8:
            raise ValueError(f"{site:#x}: 指令不对")
        struct.pack_into("<I", data, off, (w & ~(0xfff << 10)) | ((imm // 8 + 1) << 10))
    _kaslr_append(k, data, added)
    out = Path(output_dir) / "kernel.j96-oscar16.raw"
    out.write_bytes(data)
    return out, tables


def hid_overrides(donor, target):
    """AppleEmbeddedHIDEventService 自己的实现（施主槽 k）-> 目标同一实现：k<217 同槽，k≥217 为 k+1。
    "同类同槽"的自动映射在这里会差一格，所以全部按 vtable 显式给出（同一施主函数占多槽时取最小槽，均为空 ret 一类）。"""
    d = {r["name"]: r for r in align._classes(donor, HID)}["AppleEmbeddedHIDEventService"]
    t = {r["name"]: r for r in align._classes(target, HID)}["AppleEmbeddedHIDEventService"]
    if len(d["slots"]) != INSERT + 12 or len(t["slots"]) != INSERT + 13:
        raise ValueError("AppleEmbeddedHIDEventService 槽数与预期（229 / 230）不符")
    out = {}
    for k, fn in enumerate(d["slots"]):
        if donor.owner(fn)[0] == HID:
            out.setdefault(fn, t["slots"][k if k < INSERT else k + 1])
    return out


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    donor, tables = intermediate(output_dir, cache)
    out = output_dir / "kernel.port_oscar.raw"
    target = KC(Path(input_path), cache)
    aehes = {r["name"]: r for r in align._classes(target, HID)}["AppleEmbeddedHIDEventService"]
    hid = hid_overrides(KC(donor, cache), target)
    auto, left = auto_overrides(KC(donor, cache), target, BUNDLE, skip=set(hid))
    if left:
        raise ValueError(f"还有没解出的外部地址: {[(hex(a), m, o) for a, m, o in left]}")
    report = transplant_kext(input_path, donor, BUNDLE, out, overrides={**auto, **hid}, cache_dir=cache, verified_weak=LEGACY_WEAK)
    # 插入的槽 217 写成目标 AppleEmbeddedHIDEventService 槽 217 的值
    value = aehes["slots"][INSERT]
    data = bytearray(out.read_bytes())
    k = Kernel(out)
    written = {}
    for name, vt in tables:
        n = lambda v: int(v, 0) if isinstance(v, str) else v
        piece = next(p for p in report["layout"] if n(p["old"]) <= vt < n(p["old"]) + n(p["size"]))
        new_vt = n(piece["new"]) + vt - n(piece["old"])
        off = k.offset(new_vt + 8 * INSERT, 8)
        struct.pack_into("<Q", data, off, value)
        written[name] = hex(new_vt)
    out.write_bytes(data)
    report["slot217"] = dict(value=hex(value), vtables=written)
    (output_dir / "port_oscar.json").write_text(json.dumps(report, indent=1, default=hex))
    return dict(report, output_kernel=str(out))
