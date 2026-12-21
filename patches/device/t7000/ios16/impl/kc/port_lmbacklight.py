"""把 iPhone 8 Plus 16.7.16 的 AppleLMBacklight 移植进 tvOS 16.6 KC（N56 背光：i2c0/lm3534、i2c1/lm3534-1）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

personality 不改：AppleLMBacklight 的 IONameMatch 含 backlight,lm3534、IOProviderClass=AppleARMIICDevice，
与 N56 DT 的 lm3534 节点一致（逐项对照见 verify 里的 personality_check）。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext

BUNDLE = "com.apple.driver.AppleLMBacklight"


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "kernel.port_lmbacklight.raw"
    report = transplant_kext(input_path, donor_8plus(), BUNDLE, out, cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    report["personality_check"] = personality_check(out)
    (output_dir / "port_lmbacklight.json").write_text(json.dumps(report, indent=1, default=hex))
    return report


def personality_check(kernel_path):
    pers = Kernel(kernel_path).kexts[BUNDLE]["IOKitPersonalities"]
    entry = pers["AppleLMBacklight"]
    if "backlight,lm3534" not in entry["IONameMatch"] or entry["IOProviderClass"] != "AppleARMIICDevice":
        raise ValueError(f"AppleLMBacklight personality 与 N56 DT 不匹配: {entry}")
    return pers
