"""把 iOS 15（19H422，J96，同为 A8）的 HSIC 基带内核驱动移植进 tvOS 16.6 KC。

N56 基带是 HSIC Mav10（DT baseband 节点 + usb-ehci2 下的 hsic-baseband）。iOS 16 已不带 HSIC 蜂窝驱动
（8 Plus 16 KC 只有 PCIe 的 AppleBaseband*），15 的 J96/N56 KC 是：
  AppleBasebandN61         IONameMatch=baseband（复位/上电/GPIO，AppleOnboardSerial 子类）
  usb.hsic.cellular        AppleUSBHSICCellularManager on hsic-baseband + Qualcomm PDP/QMAP 网络接口
第 32/34 轮：CommCenter "Baseband Chipset = mav10"，但内核无基带服务 → kNoBaseband / Service is not available。

跨版本（xnu-8020 → 8796）核对：所有依赖在 tvOS KC 里且版本满足；两个 kext 的每个 vtable 按结构找到父类，
父类在 16 里逐槽一致（继承槽移植后与 16 父类同槽函数相同，覆写槽没有落在变了的槽上），只有一处例外：
  IONetworkController（IONetworkingFamily，15 有 231 槽、16 有 233 槽，前 231 槽一致，16 末尾新增 2 个虚函数；
  16 的 IONetworkInterface ioctl 路径（SIOCGIFCAP/hwCtrAssists，0xfffffff005ecf2f0）对控制器调槽 232）。
  usb.hsic.cellular 的 PDP 控制器类（238 槽）自有方法在 231–237，会被新槽覆盖 → 见 _splice：
  新 vtable 240 槽 = 前 231 槽 + 16 父类槽 231/232 + 自有方法 233–239；6 处 adrp+add 引用改指新表，
  13 处取自有方法的 ldr（blr 调用 10 处、作 IOCommandGate::runAction 参数 3 处，接收者都是该类）槽号 +2。

OVERRIDES（core 判 ambiguous/none）：
  AppleARMPlatform 0x5b3beb0 → 0x5d9e7fc   两个候选遮掉后相同；所选处在 316 字连续一致区内，且其 bl 目标
                                            0x5d72238 正是施主 bl 目标 0x5b12608 按对齐映射的地址
  AppleUSBHSIC __DATA_CONST 0x6e7b620 → 0x6f43240   两边都是 vtable 头（0x6e7b630 ↔ 0x6f43250）前 0x10，573 槽连续一致
  IONetworkingFamily 0x5b4c4ac/0x5b4c4b8/0x5b4c5b0 → 0x5ecc508/0x5ecc514/0x5ecc5ec
                                            return kIOReturnUnsupported / ret 的桩，所选处在 207/43 字连续一致区
                                            （8 Plus 16 移植的 AppleUSBEthernetDevice 也解析到同三处）
  usb.networking __DATA_CONST 0x6e7cba0 → 0x6ffb520   194 槽整段一致
"""
import base64
import json
import struct
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant.apply import LEGACY_WEAK, _alloc, _claims, transplant_kext
from .transplant.core import KC

REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR = REPO / "ipsw/cache/derived/ios15-19H422/j96/kernel.raw"
N61, CELL = "com.apple.driver.AppleBasebandN61", "com.apple.driver.usb.hsic.cellular"
OVERRIDES = {
    N61: {
        0xfffffff005b3beb0: 0xfffffff005d9e7fc,
        0xfffffff006e7b620: 0xfffffff006f43240,
    },
    CELL: {
        0xfffffff005b4c4ac: 0xfffffff005ecc508,
        0xfffffff005b4c4b8: 0xfffffff005ecc514,
        0xfffffff005b4c5b0: 0xfffffff005ecc5ec,
        0xfffffff006e7b620: 0xfffffff006f43240,
        0xfffffff006e7cba0: 0xfffffff006ffb520,
    },
}
VTABLE, OLD_SLOTS, OWN_FROM = 0xfffffff006e7d138, 238, 231          # 施主 PDP 控制器 vtable（头地址）
PARENT, PARENT_SLOTS = 0xfffffff006dc8480, 233                       # tvOS IONetworkController vtable（头地址）
VTABLE_REFS = (0xfffffff00611a044, 0xfffffff00611a064, 0xfffffff00611a134,
               0xfffffff00611a188, 0xfffffff00611a1cc, 0xfffffff00611a228)
VTABLE_CALLS = (0xfffffff00611b438, 0xfffffff00611bf08, 0xfffffff00611bfe4, 0xfffffff00611f08c,
                0xfffffff00611f1e8, 0xfffffff00611f47c, 0xfffffff00611f76c, 0xfffffff006120bd0,
                0xfffffff006121430, 0xfffffff006121b78, 0xfffffff006122970, 0xfffffff006123018,
                0xfffffff006123498)


def _mover(layout):
    def move(va):
        for p in layout:
            if p["old"] <= va < p["old"] + p["size"]:
                return p["new"] + va - p["old"]
        raise ValueError(f"{va:#x} 不在移植段内")
    return move


def _word(data, k, va):
    return struct.unpack_from("<I", data, k.offset(va, 4))[0]


def _qword(data, k, va):
    return struct.unpack_from("<Q", data, k.offset(va, 8))[0]


def _add_slots(k, data, added):
    """只往 _PrelinkLinkKASLROffsets 追加槽（不动 kext 条目）。"""
    base = next(s["vm"] for s in k.segs if s["name"] == "__PRELINK_TEXT")
    old = k.slide_slots()
    if set(old) & set(added) or any(not 0 <= a - base < 1 << 32 for a in added):
        raise ValueError("新 KASLR 槽重复或越界")
    words = [len(old) + len(added)] + [a - base for a in old + added]
    blob = base64.b64encode(struct.pack("<" + "I" * len(words), *words))
    pi = next(s for s in k.segs if s["name"] == "__PRELINK_INFO")
    xml = bytes(data[pi["fo"]:pi["fo"] + pi["fs"]]).rstrip(b"\0")
    start = xml.index(b"<data>", xml.index(b"_PrelinkLinkKASLROffsets")) + 6
    xml = xml[:start] + blob + xml[xml.index(b"</data>", start):]
    if len(xml) > pi["fs"]:
        raise ValueError("prelink plist 超出 __PRELINK_INFO")
    data[pi["fo"]:pi["fo"] + pi["fs"]] = xml.ljust(pi["fs"], b"\0")


def _splice(path, layout, cache):
    kc = KC(path, cache)
    k, data = kc.k, bytearray(kc.k.data)
    move = _mover(layout)
    old = move(VTABLE)
    entries = [_qword(data, k, old + 16 + 8 * i) for i in range(OLD_SLOTS)]
    parent = [_qword(data, k, PARENT + 16 + 8 * i) for i in range(PARENT_SLOTS + 1)]
    slots = set(kc.slots())
    if PARENT + 16 + 8 * PARENT_SLOTS in slots or any(PARENT + 16 + 8 * i not in slots for i in range(PARENT_SLOTS)):
        raise ValueError("tvOS IONetworkController vtable 不是 233 槽")
    code = [p for p in layout if p["name"] == "__TEXT_EXEC"][0]
    if any(not code["new"] <= entries[i] < code["new"] + code["size"] for i in range(OWN_FROM, OLD_SLOTS)):
        raise ValueError("槽 231–237 不全是 PDP 控制器自有方法")
    table = entries[:OWN_FROM] + parent[OWN_FROM:PARENT_SLOTS] + entries[OWN_FROM:]
    size = 16 + 8 * len(table)
    new, _ = _alloc(kc, size, 16, ("__PLK_DATA_CONST",), _claims(kc))
    off = k.offset(new, size)
    data[off:off + size] = bytes(16) + struct.pack("<%dQ" % len(table), *table)
    for site in VTABLE_REFS:                                       # adrp xd ; add xd, xd, #lo12 → 新表 +0x10
        pc = move(site)
        adrp, add = _word(data, k, pc), _word(data, k, pc + 4)
        rd = adrp & 31
        imm = ((adrp >> 29) & 3) | (((adrp >> 5) & 0x7ffff) << 2)
        page = (pc & ~0xfff) + ((imm - (1 << 21) if imm & (1 << 20) else imm) << 12)
        if (add & 0xffc00000) != 0x91000000 or (add >> 5) & 31 != rd or page + ((add >> 10) & 0xfff) != old + 16:
            raise ValueError(f"{site:#x} 不是指向旧 vtable 的 adrp+add")
        delta = (((new + 16) & ~0xfff) - (pc & ~0xfff)) >> 12
        adrp = (adrp & 0x9f00001f) | ((delta & 3) << 29) | (((delta >> 2) & 0x7ffff) << 5)
        add = (add & ~(0xfff << 10)) | (((new + 16) & 0xfff) << 10)
        struct.pack_into("<II", data, k.offset(pc, 8), adrp, add)
    for site in VTABLE_CALLS:                                      # ldr xt, [xn, #slot*8]，slot 231..237 → +2
        pc = move(site)
        word = _word(data, k, pc)
        slot = (word >> 10) & 0xfff
        if (word & 0xffc00000) != 0xf9400000 or not OWN_FROM <= slot < OLD_SLOTS:
            raise ValueError(f"{site:#x} 不是取自有方法槽的 ldr")
        struct.pack_into("<I", data, k.offset(pc, 4), (word & ~(0xfff << 10)) | ((slot + 2) << 10))
    _add_slots(k, data, [new + 16 + 8 * i for i in range(len(table))])
    Path(path).write_bytes(data)
    out = Kernel(path)
    if out.slide_slots()[-len(table):] != [new + 16 + 8 * i for i in range(len(table))]:
        raise ValueError("新 vtable 槽没进 KASLR 表")
    return dict(old_vtable=old, new_vtable=new, slots=len(table), refs=len(VTABLE_REFS), calls=len(VTABLE_CALLS))


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    current, reports = Path(input_path), {}
    for bundle, overrides in OVERRIDES.items():
        out = output_dir / f"kernel.{bundle.rsplit('.', 1)[1]}.raw"
        reports[bundle] = transplant_kext(current, DONOR, bundle, out, overrides=overrides, cache_dir=cache, verified_weak=LEGACY_WEAK)
        current = out
    out = output_dir / "kernel.port_baseband.raw"
    out.write_bytes(current.read_bytes())
    splice = _splice(out, reports[CELL]["layout"], cache)
    (output_dir / "port_baseband.json").write_text(json.dumps(dict(reports, splice=splice), indent=1, default=hex))
    return dict(output_kernel=str(out), splice=splice,
                kexts={b: dict(header_slot=r["header_slot"], verify=r["verify"]) for b, r in reports.items()})
