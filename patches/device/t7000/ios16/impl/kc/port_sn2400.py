"""把 iOS 15（19H422，N66）的 SN2400 充电器驱动 AppleSN2400Charger 移植进 tvOS 16.6 KC。

N56 的充电器是 SN2400（DT 节点 tigris，compatible=charger,sn2400，device_type=usb-charger）。tvOS KC 没有充电器驱动，8 Plus 16
用的是 AppleC26Charger，不适用。缺了它，IOAccessoryManager 的 IOAccessoryUSBPower 永远为假：
第 30/31 轮串口 "USB Power (VBUS) Present: 0, Physical Connection (CON_DET): 1" → "AppleUSBCableType Detached"，
Mac 枚举不到设备，也没有充电状态。iOS 13/14/15 同样是移植这个驱动（15 见 patches/device/t7000/ios15/impl/kc/sn2400.py）。

跨版本核对（xnu-8020 → xnu-8796）：
- 施主两张 vtable：主类（IOService 子类，168 槽）和充电功能类（46 槽，父类在 AppleARMPMU）。
  IOService / IORegistryEntry / OSObject 的 vtable 两边槽数相同（168/75/15），逐槽同名；
  AppleARMPMU 里的父类 vtable（15 0xfffffff006dbf9f8 / 16 0xfffffff006dfda38）46 槽，纯虚位置相同，
  有实现的槽遮掉 pc 相对字段后代码逐字相同。
- 225 个外部地址：205 个符号精确；其余 20 个都已人工核对（见 OVERRIDES 与下面的说明），
  AppleARMPMU 那段代码两边整体平移 +0x23f028，遮掉后逐字相同；AppleARMPlatform 的几项与 port_panel
  的 AppleARMFunction / AppleARMIICDevice::metaClass 映射同一目标。
personality 不改：Tigris IONameMatch=charger,sn2400 / IOProviderClass=AppleARMIICDevice。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

from patches.lib.devicetree import load_jsonc
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR = REPO / "ipsw/cache/derived/ios15-19H422/n66/kernel.raw"
BUNDLE = "com.apple.driver.AppleSN2400Charger"

OVERRIDES = {
    # AppleARMPMU 父类代码段（15 0x5d6236c.. ↔ 16 0x5fa1394..，+0x23f028，整段遮掉后逐字相同）
    0xfffffff005d62348: 0xfffffff005fa1370,   # core 报 ambiguous（9 个字节相同候选），按平移量取
    0xfffffff005d62368: 0xfffffff005fa1390,   # core 报 anchor-gap，平移量与 core 选的一致
}


def _node_compatibles(tree, name):
    out = []

    def walk(node):
        if not isinstance(node, list):
            return
        props = {p["name"]: p.get("value") for p in node if isinstance(p, dict) and "name" in p}
        if props.get("name") == name:
            out.append(str(props.get("compatible", "")).split("\\x00"))
        for child in node:
            if isinstance(child, list):
                walk(child)
    walk(tree)
    return out


def personality_check(kernel_path, dt_path):
    entry = Kernel(kernel_path).kexts[BUNDLE]["IOKitPersonalities"]["Tigris"]
    if entry["IONameMatch"] != "charger,sn2400" or entry["IOProviderClass"] != "AppleARMIICDevice":
        raise ValueError(f"SN2400 personality 与预期不符: {entry}")
    tree = load_jsonc(dt_path)["device-tree"]
    if not any("charger,sn2400" in c for c in _node_compatibles(tree, "tigris")):
        raise ValueError("N56 DT 的 tigris 节点 compatible 不含 charger,sn2400")
    return entry


def build(input_path, output_dir, dt_path):
    """dt_path：本次构建的 N56 设备树（dt 层先于 kc 层生成，在工作目录的 DeviceTree.jsonc）。"""
    from .transplant.apply import LEGACY_WEAK, transplant_kext

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / "kernel.port_sn2400.raw"
    report = transplant_kext(input_path, DONOR, BUNDLE, out, personalities=None, overrides=OVERRIDES,
                             cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
    report["personality_check"] = personality_check(out, dt_path)
    report["output_kernel"] = str(out)
    (output_dir / "port_sn2400.json").write_text(json.dumps(report, indent=1, default=hex))
    return report
