"""把 iPhone 8 Plus 16.7.16 的 Touch ID / Mesa 栈移植进 tvOS 16.6 KC（五个 kext，纯内核重定位，不含 SEP 收发桥）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

同为 iOS 16，父类 ABI 不用换算。顺序（后者依赖前者）：AppleSEPGenericTransfer -> IOBiometricFamily ->
AppleBiometricSensor -> AppleMesaSEPDriver -> AppleBiometricServices。personality 不改：
  AppleMesa / AppleSandDollar  biosensor,mesa  AppleARMSPIDevice        DT /arm-io/spi3/mesa
  AppleMesaSEPDriver           sep-endpoint,sbio                        DT /arm-io/sep（端点 sbio=8）
同批 kext 之间的引用按已写入的布局换算（moved），其余解不出的外部地址交给 auto_overrides。
"""
import json
from pathlib import Path

from .transplant.align import auto_overrides
from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext
from .transplant.core import KC, imports

ORDER = ("com.apple.iokit.AppleSEPGenericTransfer", "com.apple.iokit.IOBiometricFamily",
         "com.apple.driver.AppleBiometricSensor", "com.apple.driver.AppleMesaSEPDriver",
         "com.apple.driver.AppleBiometricServices")


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    donor, current, reports, moved = donor_8plus(), Path(input_path), {}, []
    for bundle in ORDER:
        out = output_dir / f"kernel.{bundle.rsplit('.', 1)[1]}.raw"
        donor_kc = KC(donor, cache)
        ours = {va for va in imports(donor_kc, bundle)[0]
                if any(p["old"] <= va < p["old"] + p["size"] for p in moved)}
        auto, left = auto_overrides(donor_kc, KC(current, cache), bundle, skip=ours)
        if left:
            raise ValueError(f"{bundle}: 还有没解出的外部地址: {[(hex(a), m, o) for a, m, o in left]}")
        reports[bundle] = transplant_kext(current, donor, bundle, out, overrides=auto, cache_dir=cache,
                                          moved=list(moved), verified_weak=LEGACY_WEAK)
        moved += reports[bundle]["layout"]
        current = out
    (output_dir / "port_mesa.json").write_text(json.dumps(reports, indent=1, default=hex))
    return dict(output_kernel=str(current),
                kexts={b: dict(header_slot=r["header_slot"], verify=r["verify"]) for b, r in reports.items()})
