"""把 iPhone 6s Plus（N66）iOS 15.8 的 AppleHDQGasGaugeControl 移植进 tvOS 16.6 KC（N56 电量计：uart5/gas-gauge，bq27540 over HDQ）。

  build(input_path, output_dir) -> report  (report["output_kernel"])

施主用 N66：ios15-19H422/n56 的 KC 里 HDQ 只有 plist 条目，没有可执行体（无 _PrelinkExecutableLoadAddr，
__PRELINK_TEXT 为空），不能当代码施主；两边 plist 里的 personality 逐键相同（N56 的 IOUserClientClass/IOCFPlugInTypes/
HIDServiceSupport 也都在），所以 personality 不改。

personality 与 N56 DT 一致：IONameMatch=gas-gauge,hdq、IOProviderClass=IOService，DT /arm-io/uart5/gas-gauge 的 compatible 含 gas-gauge,hdq。
外部引用：244 个里 239 个是内核符号精确匹配；其余 5 个（AppleARMPlatform 2 函数 + 2 个 OSSymbol 全局、
AppleOnboardSerial 1 个 metaClass 指针）不是符号精确，逐项反汇编核过（见 OVERRIDES 注释），写成 overrides。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant.apply import LEGACY_WEAK, transplant_kext

BUNDLE = "com.apple.driver.AppleHDQGasGaugeControl"
from patches.lib.devicetree import load_jsonc
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR = REPO / "ipsw/cache/derived/ios15-19H422/n66/kernel.raw"

# 施主（N66 iOS 15.8 KC）地址 -> tvOS 16.6 J42d 地址。逐项核过，依据见注释。
OVERRIDES = {
    # AppleARMPlatform 包装函数：空参数返回 kIOReturnBadArgument，否则 x0->vcall(+0x108)(_gIODTPHandleKey, x1)。
    # 整函数（156 字节）遮掉 pc 相对字段后逐字相同；引用的 kernel 全局两边都是 _gIODTPHandleKey。
    # 8 Plus 版 AppleARMPlatform 的同一函数映射到同址（port_panel 的 0xfffffff0055e7100 -> 0xfffffff005d72100）。
    0xfffffff005b2e4d0: 0xfffffff005d72100,
    # AppleARMPlatform 包装函数（84 字节）：遮掉 pc 相对字段后逐字相同；8 Plus 版同址见 port_panel 的 0xfffffff0055e7238。
    0xfffffff005b2e608: 0xfffffff005d72238,
    # AppleOnboardSerial::metaClass 指针：两边都在 __DATA_CONST __const 偏移 0x1370，指向 gMetaClass（__common 偏移 0x98）。
    # HDQ 用它做 safeMetaCast，之后对该对象调 vtable 槽 168..178；这些槽的函数逐字相同，只有槽 178 的空参检查顺序不同（语义等价）。
    0xfffffff006d9e458: 0xfffffff006dd9418,
    # OSSymbol* "newAppleARMFunction"：两边 AppleARMFunction 初始化里赋值同一串、同一结构的代码位置
    # （donor 0xfffffff005b2efc8 / target 0xfffffff005d72bf8，同函数内同时出现 callAppleARMFunction 与 AppleARMFunction 串）。
    0xfffffff0079a6c00: 0xfffffff0079d8f98,
    # OSSymbol* "callAppleARMFunction"（donor 0xfffffff005b2efdc / target 0xfffffff005d72c0c）。
    0xfffffff0079a6c08: 0xfffffff0079d8fa0,
}


def _node(tree, path):
    node = tree
    for name in path:
        node = next(c for c in node if isinstance(c, list)
                    and any(p.get("name") == "name" and str(p.get("value")) == name for p in c if isinstance(p, dict)))
    return {p["name"]: p.get("value") for p in node if isinstance(p, dict)}


def personality_check(kernel_path, dt_path):
    """输出内核里的 personality 与 N56 DT 的 gas-gauge 节点匹配。"""
    entry = Kernel(kernel_path).kexts[BUNDLE]["IOKitPersonalities"]["AppleHDQGasGaugeControl"]
    tree = load_jsonc(dt_path)["device-tree"]
    compatible = str(_node(tree, ("arm-io", "uart5", "gas-gauge"))["compatible"]).split("\\x00")
    if entry["IONameMatch"] not in compatible or entry["IOProviderClass"] != "IOService":
        raise ValueError(f"{BUNDLE} personality 与 N56 DT 不匹配: {entry}")
    return dict(entry, dt_node="/arm-io/uart5/gas-gauge")


def build(input_path, output_dir, dt_path):
    """dt_path：本次构建的 N56 设备树（dt 层先于 kc 层生成，在工作目录的 DeviceTree.jsonc）。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "kernel.port_hdq.raw"
    report = transplant_kext(input_path, DONOR, BUNDLE, out, overrides=OVERRIDES,
                             cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    report["personality_check"] = personality_check(out, dt_path)
    (output_dir / "port_hdq.json").write_text(json.dumps(report, indent=1, default=hex))
    return report
