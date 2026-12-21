"""tvOS 16.6 J42d KC 上的 N56 移植步骤（实现在 patches/device/t7000/ios16/impl/kc/<名字>.py）。

顺序固定，与上机验证过的组合一致：前面的步骤给后面腾空间、建依赖（strip_tv 腾出的头桩槽与
__PLK_TEXT_EXEC 给 sandbox_collection / port_usb_functions，kc_expand 扩容后才放得下音频等移植）。
每步 build(input, workdir) -> report，report["output_kernel"] 是输出内核。
"""
import importlib

from core.patch import Patch
from patches.device.t7000.impl.model import device_model

# (步骤, feature, 硬依赖, 说明)
STEPS = (
    ("boot_volumes", "core", (), "System16/Data16 显式选卷"),
    ("rtbuddy_legacy", "ans", (), "RTBuddy 旧版 ANS 桥"),
    ("legacy_sep", "sep", (), "12 SEP 端点与凭据通道"),
    ("sks_rpc", "sep", ("legacy_sep",), "新式 SKS → 12 v0 封装"),
    ("sks_data", "sep", ("legacy_sep",), "APFS 媒体密钥走旧式记录"),
    ("art_wait", "core", (), "ARTStorage 等 SEP 加载不超时"),
    ("strip_tv", "core", (), "剥 tvOS 专用 kext 腾空间"),
    ("lse_emul", "core", (), "A8 上模拟 LSE 原子指令"),
    ("apfs_unenc", "core", (), "允许未加密 Data 卷"),
    ("pmu_null", "core", (), "AppleARMPMU 采样判空"),
    ("port_lmbacklight", "chestnut", (), "背光 AppleLMBacklight"),
    ("port_ipappender", "baseband", (), "AppleIPAppender"),
    ("touch_personality", "touch", (), "原机触摸 personality"),
    ("port_panel", "chestnut", (), "Chestnut 显示 PMU + Pinot 面板"),
    ("port_sn2400", "charging", (), "SN2400 充电器"),
    ("sandbox_builtin", "core", (), "内置 profile 缺失按无 profile 放行"),
    ("sandbox_protobox", "core", (), "关 Protobox"),
    ("sandbox_platform", "core", (), "平台 profile 换 iPhone 版"),
    ("sandbox_collection", "core", ("strip_tv",), "内置 profile 集合换 iPhone 版"),
    ("usb_device", "usb", (), "按不支持 TRM 处理"),
    ("port_usb_functions", "usb", ("strip_tv",), "USB 设备功能驱动"),
    ("port_baseband", "baseband", ("port_ipappender",), "HSIC 基带驱动"),
    ("wlan_4345", "wifi", (), "BCM4345 Wi-Fi"),
    ("kc_expand", "core", (), "kext 区扩容"),
    ("port_audio15", "audio", ("kc_expand",), "15 音频栈 + CS42L67"),
    ("port_vibration", "vibration", ("kc_expand",), "DRV2604 马达"),
    ("port_stockholm", "nfc", ("kc_expand",), "Stockholm NFC 控制器"),
    ("port_camera", "camera", ("kc_expand",), "H6 ISP 相机"),
    ("port_hdq", "charging", ("kc_expand",), "HDQ 电量计"),
    ("port_als", "als", ("kc_expand",), "环境光传感器"),
    ("port_oscar", "motion", ("kc_expand",), "M8 Oscar"),
    ("port_mesa", "touchid", ("kc_expand",), "Touch ID / Mesa"),
    ("paleinfo_runtime", "palera1n", (), "AMFI 私有调用 0x1000 导出运行时 paleinfo（照 15）"),
    ("palera1n", "palera1n", (), "palera1n KPF"),
)

# 这几步按机型取参数（models/<名>.py）
MODEL_STEPS = {"touch_personality", "wlan_4345"}

# 这几步对照本次构建的设备树核对 personality（Flow 先建 DT 再建 KC）
DT_CHECKED = {"port_panel", "port_sn2400", "port_stockholm", "port_hdq"}


class KcStep(Patch):
    layer = "kc"
    step = None

    def apply(self, ctx, art):
        impl = ("patches.lib.kc_expand" if self.step == "kc_expand"
                else f"patches.device.t7000.ios16.impl.kc.{self.step}")
        module = importlib.import_module(impl)
        from patches.device.t7000.ios16.impl.kc.transplant.apply import set_donor_ipsw
        set_donor_ipsw(lambda: ctx.ipsw_input("d21"))   # 施主 IPSW 走 ctx（显式输入 + build 校验），只在缓存缺失时解析
        if self.step == "palera1n":
            from core.jailbreak_mode import selected_mode
            report = module.build(art, ctx.wk(self.step), mode=selected_mode(ctx.t))
        elif self.step == "paleinfo_runtime":
            from core.jailbreak_mode import selected_mode
            report = module.build(art, ctx.wk(self.step), ctx.t["mounts"]["system_b"],
                                  0x81 if selected_mode(ctx.t) == "rootful" else 0x82)
        elif self.step in DT_CHECKED:
            report = module.build(art, ctx.wk(self.step), ctx.wk("DeviceTree.jsonc"))
        elif self.step in MODEL_STEPS:
            report = module.build(art, ctx.wk(self.step), model=device_model(ctx))
        else:
            report = module.build(art, ctx.wk(self.step))
        ctx.patch_reports[self.id] = report
        return report["output_kernel"]


_done = []
for _step, _feature, _deps, _note in STEPS:
    type(_step, (KcStep,), dict(
        id=f"kc.{_step}", step=_step, feature=_feature, note=_note,
        requires=("kc.j42d_clean",) + tuple(f"kc.{d}" for d in _deps),
        after=tuple(_done)))
    _done.append(f"kc.{_step}")
