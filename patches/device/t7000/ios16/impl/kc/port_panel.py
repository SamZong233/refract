"""把 iPhone 8 Plus 16.7.16 的显示面板驱动移植进 tvOS 16.6 KC：AppleChestnutDisplayPMU + ApplePinotLCD。

  build(input_path, output_dir) -> report  (report["output_kernel"])

先 Chestnut（i2c0/display-pmu，给 lcd_ldo 与触摸 power_ana 供电），再 Pinot（mipi-dsim/lcd，面板上电、复位、
DCS 休眠唤醒，发布 lcdE）。顺序固定：Pinot 的 lcd_ldo 提供者是 Chestnut。

不改 personality：Chestnut IONameMatch=display-pmu,chestnut / IOProviderClass=AppleARMIICDevice，
Pinot IONameMatch=lcd,pinot / IOProviderClass=AppleARMMIPIDSIDevice，与 N56 DT 一致，build 里再核一遍。

不需要代码补丁：15 的 N66 移植（patches/device/t7000/ios15/impl/kc/display.py）只做重定位，没有 N56 行为补丁；
8 Plus 版 Pinot 代码与 15 的 N66 版逐指令相同（遮掉 pc 相对字段后 0 处差异），Chestnut 只在
OSMetaClassBase::safeMetaCast 之后少一条 `cbz x0,<brk #1>`，行为一致。

外部引用 overrides：core 只对 AppleARMPlatform 里的 11 个地址不是“符号精确”，其中 1 个 core 报 none
（AppleARMMIPIDSIDevice::metaClass）。这 11 个都人工核过（见 OVERRIDES 注释），写成 overrides 不再依赖启发式。
"""
import json
from pathlib import Path

from patches.lib.kernel import Kernel

CHESTNUT = "com.apple.driver.AppleChestnutDisplayPMU"
PINOT = "com.apple.driver.ApplePinotLCD"
from patches.lib.devicetree import load_jsonc
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())

# 施主（8 Plus 的 AppleARMPlatform）地址 -> tvOS 16.6 的 AppleARMPlatform 地址。
# 施主 __TEXT_EXEC 与 __DATA 起始处的类相同：函数 +0x78b000，__DATA_CONST 里 vtable/metaClass +0x107e30，
# __DATA +(-0x30cc0)；151 个 vtable 的槽数逐个相同、槽内代码相同（仅 AppleARMBacklight 3 槽不同，与本任务无关）。
OVERRIDES = {
    # AppleARMFunction（Chestnut 的 AppleDisplayPMUFunctionLDOEnable 的父类）
    0xfffffff0055e6f48: 0xfffffff005d71f48,   # AppleARMFunction::AppleARMFunction，写 vtable+0x10
    0xfffffff0055e6f88: 0xfffffff005d71f88,   # vtable 槽 2 的 b/b 跳板
    0xfffffff0055e7100: 0xfffffff005d72100,   # 整函数遮掉 pc 相对字段后逐字相同
    0xfffffff0055e7238: 0xfffffff005d72238,   # 同上
    0xfffffff0055e75e4: 0xfffffff005d725e4,   # 同上（释放 +0x10 成员）
    0xfffffff006c77620: 0xfffffff006d7f450,   # AppleARMFunction vtable（ctor 写入 +0x10，槽 2 = 6f8c）
    0xfffffff007a09c68: 0xfffffff0079d8fa8,   # AppleARMFunction::gMetaClass（metaclass ctor 引用字符串 AppleARMFunction）
    0xfffffff007a09c58: 0xfffffff0079d8f98,   # OSSymbol* "newAppleARMFunction"（同函数里与 callAppleARMFunction 成对）
    0xfffffff007a09c60: 0xfffffff0079d8fa0,   # OSSymbol* "callAppleARMFunction"
    # IOProviderClass / OSDynamicCast 用的 metaClass 指针（按类名在两边找到持有 gMetaClass 的 __DATA_CONST 项）
    0xfffffff006c78178: 0xfffffff006d7ffa8,   # AppleARMIICDevice::metaClass（Chestnut）
    0xfffffff006c83cc8: 0xfffffff006d8baf8,   # AppleARMMIPIDSIDevice::metaClass（Pinot；core 报 none）
}
# personality 不改
PERSONALITIES = None

# (bundle, personality 名, 期望 IONameMatch, 期望 IOProviderClass, N56 DT 路径)
EXPECTED = (
    (CHESTNUT, "AppleChestnutDisplayPMU", "display-pmu,chestnut", "AppleARMIICDevice",
     ("arm-io", "i2c0", "display-pmu")),
    (PINOT, "ApplePinotLCD", "lcd,pinot", "AppleARMMIPIDSIDevice",
     ("arm-io", "mipi-dsim", "lcd")),
)


def _node(tree, path):
    node = tree
    for name in path:
        node = next(c for c in node if isinstance(c, list)
                    and any(p.get("name") == "name" and str(p.get("value")) == name for p in c if isinstance(p, dict)))
    return {p["name"]: p.get("value") for p in node if isinstance(p, dict)}


def personality_check(kernel_path, dt_path):
    """输出内核里两条 personality 与期望一致，且期望的 IONameMatch 确实出现在 N56 DT 对应节点的 compatible 里。"""
    kexts = Kernel(kernel_path).kexts
    tree = load_jsonc(dt_path)["device-tree"]
    checked = {}
    for bundle, name, match, provider, path in EXPECTED:
        entry = kexts[bundle]["IOKitPersonalities"][name]
        if entry["IONameMatch"] != match or entry["IOProviderClass"] != provider:
            raise ValueError(f"{bundle} personality 与预期不符: {entry}")
        compatible = str(_node(tree, path)["compatible"]).split("\\x00")
        if match not in compatible:
            raise ValueError(f"N56 DT /{'/'.join(path)} 的 compatible {compatible} 不含 {match}")
        checked[name] = dict(entry, dt_node="/" + "/".join(path))
    return checked


def build(input_path, output_dir, dt_path):
    """dt_path：本次构建的 N56 设备树（dt 层先于 kc 层生成，在工作目录的 DeviceTree.jsonc）。"""
    from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext   # apply.py 由别处维护，延迟导入

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    donor = donor_8plus()
    current, reports = Path(input_path), {}
    for bundle, final in ((CHESTNUT, output_dir / "kernel.port_panel.chestnut.raw"),
                          (PINOT, output_dir / "kernel.port_panel.raw")):
        reports[bundle] = transplant_kext(current, donor, bundle, final, personalities=PERSONALITIES,
                                          overrides=OVERRIDES, cache_dir=cache, verified_weak=LEGACY_WEAK)
        current = final
    report = dict(output_kernel=str(final), personality_check=personality_check(final, dt_path),
                  overrides=len(OVERRIDES), kexts=reports)
    (output_dir / "port_panel.json").write_text(json.dumps(report, indent=1, default=hex))
    return report
