"""把 iPhone 6s Plus（N66）iOS 15.8 的 AppleStockholmControl（NFC 控制器）移植进 tvOS 16.6 KC（N56 的 /arm-io/uart3/stockholm）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

施主用 N66，不用 N56：ios15-19H422/n56/kernel.raw 是合并链接的 KC（__PRELINK_TEXT 大小为 0，194 个 kext 的 plist
里没有 _PrelinkExecutableLoadAddr / _PrelinkKmodInfo），transplant 的 classic split 假设读不了；任务写的备选 n66 是 classic split。
两者 AppleStockholmControl 都是 1.0.0，primary personality 的 IONameMatch 都是 nfc,primary,gpio。

personality 不改：施主有 4 条（AppleStockholmControl 的 nfc,primary,gpio / IOService 与 N56 DT 的 compatible 一致，
build 里核对）；其余三条 nfc,secondary,spmi、nfc,primary,spmi、nfc,secondary,gpio，N56 DT 没有对应节点，不会匹配。

外部引用：291 个外部地址里 289 个是内核符号精确匹配（method=symbol），剩下 2 个是 AppleARMPlatform 的非符号地址，
写成 OVERRIDES（依据见下面注释）。施主与 tvOS 的 AppleARMPlatform 都是 1.0.2（兼容 1.0.0），版本一致。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant.apply import LEGACY_WEAK, transplant_kext

BUNDLE = "com.apple.driver.AppleStockholmControl"
from patches.lib.devicetree import load_jsonc
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR = REPO / "ipsw/cache/derived/ios15-19H422/n66/kernel.raw"

OVERRIDES = {
    # AppleARMPlatform 私有函数（无导出符号；Stockholm 经 GOT 槽 0x6f31f20 的 stub 调用）。
    # 施主 0x5b2e608 与 tvOS 0x5d72238 的 0x54 字节、0x100 窗口遮掉 pc 相对字段后逐字相同；直接 callee
    # 0x5b2e664 / 0x5b5db80 也逐字相同。它的外部引用两边一致：OSSymbol::withCString、safeMetaCast、
    # IOService::waitForMatchingService 经 stub 解析到同名内核符号；OSData::metaClass 同名；
    # OSSymbol 缓存 newAppleARMFunction 两边都在 init 里 str 进同一类变量。
    # 8 Plus 16.7.16 的 0x55e7238 与 tvOS 0x5d72238 也逐字相同（port_panel 已用），三个版本一致。
    0xfffffff005b2e608: 0xfffffff005d72238,
    # AppleARMSPMIDevice::metaClass 指针变量（AppleARMPlatform __DATA_CONST）。
    # 施主 0x6d228b0 内容为 gMetaClass 0x79a7088，其构造函数写入类名 AppleARMSPMIDevice（size 0xa8）；
    # tvOS 同名 gMetaClass 0x79d9470（构造名 AppleARMSPMIDevice），__DATA_CONST 里唯一持有它的是 0x6d87be8。
    # 用途：Stockholm 对 SPMI 设备做 OSDynamicCast；N56 DT 只有 nfc,primary,gpio，没有 SPMI 节点。
    0xfffffff006d228b0: 0xfffffff006d87be8,
}
PERSONALITIES = None
MATCH = "nfc,primary,gpio"


def personality_check(kernel_path, dt_path):
    """输出内核里 AppleStockholmControl 的 primary personality 与 N56 DT /arm-io/uart3/stockholm 的 compatible 对得上。"""
    entry = Kernel(kernel_path).kexts[BUNDLE]["IOKitPersonalities"]["AppleStockholmControl"]
    if entry["IONameMatch"] != MATCH or entry["IOProviderClass"] != "IOService":
        raise ValueError(f"AppleStockholmControl personality 与 N56 DT 不匹配: {entry}")
    node = load_jsonc(dt_path)["device-tree"]
    for name in ("arm-io", "uart3", "stockholm"):
        node = next(c for c in node if isinstance(c, list)
                    and any(p.get("name") == "name" and str(p.get("value")) == name for p in c if isinstance(p, dict)))
    compatible = str(next(p["value"] for p in node if isinstance(p, dict) and p.get("name") == "compatible"))
    if MATCH not in compatible.split("\\x00"):
        raise ValueError(f"N56 DT /arm-io/uart3/stockholm 的 compatible {compatible} 不含 {MATCH}")
    return dict(entry, dt_node="/arm-io/uart3/stockholm")


def build(input_path, output_dir, dt_path):
    """dt_path：本次构建的 N56 设备树（dt 层先于 kc 层生成，在工作目录的 DeviceTree.jsonc）。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "kernel.port_stockholm.raw"
    report = transplant_kext(input_path, DONOR, BUNDLE, out, personalities=PERSONALITIES,
                             overrides=OVERRIDES, cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    report["personality_check"] = personality_check(out, dt_path)
    (output_dir / "port_stockholm.json").write_text(json.dumps(report, indent=1, default=hex))
    return report
