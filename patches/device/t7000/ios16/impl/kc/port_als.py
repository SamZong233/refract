"""把 iPhone 8 Plus 16.7.16 的 AppleEmbeddedLightSensor 移植进 tvOS 16.6 KC（N56 环境光：/arm-io/i2c2/als，als,ct819）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

8 Plus 16 的这个 kext 仍带 AppleCT819（IONameMatch als,ct819 / AppleARMIICDevice，与 N56 DT 一致），
类链 AppleCT819 → AppleEmbeddedI2CLightSensor → AppleEmbeddedHIDEventService（IOHIDFamily），16 布局，不用改 vtable。

同一 kext 里还有三个 SPU 类（AppleSPUCBLite、AppleSPUALSLuxDriver、AppleSPUCT836），父类 AppleSPUHIDDriver 在
AppleSPU 里，目标 KC 没有 AppleSPU（A8 无 AOP）。处理：
  - OSBundleLibraries 去掉 com.apple.driver.AppleSPU，删掉 AppleSPUCBLite / AppleSPUCT836 两条 personality
    （AppleSPUALSLuxDriver 本来就没有），三类永不实例化；
  - 它们引用的 AppleSPU 地址：AppleSPUHIDDriver::gMetaClass 在 kext 加载时的元类构造里就会用到（父类指针），
    映射成目标的 AppleEmbeddedHIDEventService::gMetaClass（AppleSPUHIDDriver 的父类）；
    其余（AppleSPUHIDDriver 的虚函数槽、构造/析构等经 __got 的调用、vtable 头）只在 SPU 类的方法里出现，
    映射到 ___cxa_pure_virtual——万一被调到就 panic，而不是跑进错的代码。
build 里复核：这些引用只落在 SPU 类的 vtable 或 SPU 类代码区（全部 I2C 类代码之前）里。
"""
import json
from pathlib import Path

from .transplant import align
from .transplant.align import auto_overrides
from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext
from .transplant.core import KC, RefIndex, imports

BUNDLE = "com.apple.driver.AppleEmbeddedLightSensor"
SPU = "com.apple.driver.AppleSPU"
HID = "com.apple.iokit.IOHIDFamily"
SPU_CLASSES = ("AppleSPUCBLite", "AppleSPUALSLuxDriver", "AppleSPUCT836")
PERSONALITIES = {"AppleSPUCBLite": None, "AppleSPUCT836": None}
MATCH = "als,ct819"


def _class(kc, owner, name):
    return next(r for r in align._classes(kc, owner) if r["name"] == name)


def spu_overrides(donor, target, left):
    """auto_overrides 剩下的 AppleSPU 地址 -> 目标地址，并复核只被 SPU 类用到。"""
    parent = _class(donor, SPU, "AppleSPUHIDDriver")
    aehes = _class(target, HID, "AppleEmbeddedHIDEventService")
    if parent["parent_meta"] != _class(donor, HID, "AppleEmbeddedHIDEventService")["metaclass"]:
        raise ValueError("AppleSPUHIDDriver 的父类不是 AppleEmbeddedHIDEventService")
    pure = target.name_to_addr["___cxa_pure_virtual"]
    classes = align._classes(donor, BUNDLE)
    spu = [r for r in classes if r["name"] in SPU_CLASSES]
    if len(spu) != len(SPU_CLASSES) or any(r["parent_meta"] not in {parent["metaclass"]} | {s["metaclass"] for s in spu}
                                           for r in spu):
        raise ValueError("SPU 类与预期不符")
    spu_vtables = [(r["vtable"], r["vtable"] + 8 * len(r["slots"])) for r in spu]
    lo = min(a for a, _ in donor.exec_ranges(BUNDLE))
    others = [r for r in classes if r["name"] not in SPU_CLASSES]
    boundary = min(min([r["registration"], r["getter"]] + [s for s in r["slots"] if donor.owner(s)[0] == BUNDLE])
                   for r in others)
    ext, _ = imports(donor, BUNDLE)
    refs = RefIndex(donor, BUNDLE)
    out = {}
    for va, method, owner in left:
        if owner != SPU:
            raise ValueError(f"{va:#x}: 未解出且不属于 AppleSPU（{method}, {owner}）")
        for kind, slot, section in ext[va]["refs"]:
            if section.endswith("__got"):
                sites = list(refs.by_target.get(slot, []))
                for stub in [s for s in sites if s >= boundary]:          # 经 __stubs 的调用看调用点
                    sites.remove(stub)
                    sites += refs.by_target.get(stub, [])
                if va == parent["metaclass"]:
                    continue
                bad = [s for s in sites if not lo <= s < boundary]
            else:
                bad = [] if any(a <= slot < b for a, b in spu_vtables) or va == parent["metaclass"] else [slot]
            if bad:
                raise ValueError(f"AppleSPU 地址 {va:#x} 被非 SPU 类用到: {[hex(b) for b in bad]}")
        out[va] = aehes["metaclass"] if va == parent["metaclass"] else pure
    if parent["metaclass"] not in out:
        raise ValueError("没有见到 AppleSPUHIDDriver::gMetaClass 引用")
    return out


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    out = output_dir / "kernel.port_als.raw"
    donor, target = KC(donor_8plus(), cache), KC(Path(input_path), cache)
    auto, left = auto_overrides(donor, target, BUNDLE)
    spu = spu_overrides(donor, target, left)
    report = transplant_kext(input_path, donor_8plus(), BUNDLE, out, personalities=PERSONALITIES,
                             overrides={**auto, **spu}, cache_dir=cache, drop_libraries=(SPU,), verified_weak=LEGACY_WEAK)
    entry = KC(out, cache).k.kexts[BUNDLE]
    if entry["IOKitPersonalities"]["AppleCT819"]["IONameMatch"] != MATCH or SPU in entry["OSBundleLibraries"]:
        raise ValueError("输出 plist 不对")
    report["spu_overrides"] = {hex(a): hex(b) for a, b in spu.items()}
    (output_dir / "port_als.json").write_text(json.dumps(report, indent=1, default=hex))
    return dict(report, output_kernel=str(out))
