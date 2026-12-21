"""把 iPhone 8 Plus 16.7.16 的 AppleIPAppender 移植进 tvOS 16.6 KC（基带数据路径辅助，IOResources 上的单例）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

personality 不改：AppleIPAppender 的 IOProviderClass=IOResources、IOResourceMatch=IOKit，不依赖 N56 DT 节点
（N56 的 hsic-baseband 驱动 usb.hsic.cellular 会链接它，该驱动不在本步骤内）。

外部引用 overrides：core 对 IONetworkingFamily 1 个、IOSkywalkFamily 4 个地址用的是代码签名/锚点匹配，
不是符号精确，写成 overrides 不再依赖启发式。证据（逐项实测，见 evidence 注释）：
  IOSkywalkFamily  8 Plus 与 tvOS 的 __TEXT_EXEC 同为 0x2d814 字节，遮掉 pc 相对字段后 100% 逐字相同，
                   整段搬移 +0x942000；4 个地址都按同一搬移量落在同一函数上。
  IONetworkingFamily  __TEXT_EXEC 8 Plus 0x15e38、tvOS 0x15e60；前 0xc2e4 字节逐字相同，之后（含 0xfd74）整体
                   后移 +0x28 并一直到段尾逐字相同；映射 = +0x942028。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext

BUNDLE = "com.apple.driver.AppleIPAppender"

OVERRIDES = {
    0xfffffff00558fd74: 0xfffffff005ed1d9c,   # IONetworkingFamily（__TEXT_EXEC +0xfd74 -> +0xfd9c）
    0xfffffff0055a2e1c: 0xfffffff005ee4e1c,   # IOSkywalkFamily（+0x942000）
    0xfffffff0055a3f3c: 0xfffffff005ee5f3c,   # IOSkywalkFamily
    0xfffffff0055a3f7c: 0xfffffff005ee5f7c,   # IOSkywalkFamily
    0xfffffff0055a72a4: 0xfffffff005ee92a4,   # IOSkywalkFamily
}
PERSONALITIES = None


def personality_check(kernel_path):
    pers = Kernel(kernel_path).kexts[BUNDLE]["IOKitPersonalities"]
    entry = pers["AppleIPAppender"]
    if entry["IOProviderClass"] != "IOResources" or entry["IOResourceMatch"] != "IOKit" \
            or entry["IOClass"] != "AppleIPAppender":
        raise ValueError(f"AppleIPAppender personality 不符预期: {entry}")
    return pers


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "kernel.port_ipappender.raw"
    report = transplant_kext(input_path, donor_8plus(), BUNDLE, out, personalities=PERSONALITIES,
                             overrides=OVERRIDES, cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    report["personality_check"] = personality_check(out)
    (output_dir / "port_ipappender.json").write_text(json.dumps(report, indent=1, default=hex))
    return report
