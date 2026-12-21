"""把 iPhone 8 Plus 16.7.16 的 USB 设备功能驱动移植进 tvOS 16.6 KC，让 iPhone 能作为 USB 设备上总线。

IOUSBDeviceController 的上总线条件（IOUSBDeviceFamily 0xfffffff005ff0a9c gated_handleUSBCableConnect、
0xfffffff005fefd94 registerFunction）：createUSBDevice 把描述里所有配置的所有接口放进待注册列表（controller+0x168），
每个 function 驱动 registerFunction 时移除一项，列表清空才 startUSBStack（"starting usb stack"）；否则一直
"cable connected, but not all interface drivers have registered yet"。

N56 DT usb-device configuration-string=stdMuxPTPEthValIDA，iOS 16 configd 据此描述了 USBAudioControl/
USBAudioStreaming（iPod USB Interface）、AppleUSBEthernet、USBAudio2Control/StreamIN/StreamOUT + IDAMInterface
（Interdevice Audio）。tvOS KC 没有提供它们的 kext，第 32 轮只注册了 AppleUSBMux/NCM×4/IapOverUsbHid/Valeria。
iOS 14 串口（同一台机）：这些全部注册、最后 PTP（ptpd）注册后 startUSBStack，随即 SetAddress。

移植（顺序有依赖：AppleUSBDeviceAudioController 的类继承自 AppleUSBAudio）：
  AppleUSBAudio、AppleUSBDeviceAudioController、AppleUSBMike、AppleIDAMInterface、AppleUSBEthernetDevice。
依赖 family 两边版本相同（IOUSBDeviceFamily 2.0.0、IOUSBHostFamily 1.2、IOAudio2Family 1.0、AppleAudioClockLibs 240.1、
IONetworkingFamily 3.4、AppleUSBHostCompositeDevice 1.2、AppleUSBCommon 1.0）；__DATA_CONST 逐槽对齐后，
每个指针槽按代码对齐映射都与 tvOS 相同（IOUSBHostFamily 仅 __got 排序、IORPC 分派表、kalloc_type 有增减，
vtable 槽位一致；8 Plus 有几个 DriverKit Dispatch 覆写，tvOS 同槽为 IOService::Dispatch）。

OVERRIDES：core 判 ambiguous/none 的地址，按整段对齐确定（证据：两边同名段长度相同、遮掉 pc 相对字段后逐字一致）。
  AppleAudioClockLibs / IOAudio2Family __TEXT_EXEC  +0xc0e000（IOAudio2Family 4197 字整段一致；AppleAudioClockLibs
                                                   438 字同长，5 个对齐块平移量都是 +0xc0e000）
  AppleUSBHostCompositeDevice __TEXT_EXEC          +0xdff000（2052 字整段一致）
  IOAudio2Family __DATA_CONST                      +0x143140（492 槽整段一致）
  IONetworkingFamily __DATA_CONST                  +0x169880（3211 槽整段一致）
AppleUSBDeviceAudioController 对 AppleUSBAudio 的引用按本步刚放置的 AppleUSBAudio 段布局整段平移。
"""
import json
from pathlib import Path

from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext

AUDIO = "com.apple.driver.AppleUSBAudio"
OVERRIDES = {
    AUDIO: {
        0xfffffff0059352d8: 0xfffffff0065432d8,   # AppleAudioClockLibs（2 个相同候选）
        0xfffffff005b81038: 0xfffffff006980038,   # AppleUSBHostCompositeDevice（6 个相同候选）
        0xfffffff006d4de98: 0xfffffff006e90fd8,   # IOAudio2Family __DATA_CONST
    },
    "com.apple.driver.AppleUSBDeviceAudioController": {},   # 由 AppleUSBAudio 布局补齐
    "com.apple.driver.AppleUSBMike": {
        0xfffffff00594788c: 0xfffffff00655588c,   # IOAudio2Family（4 个相同候选）
        0xfffffff006d4de98: 0xfffffff006e90fd8,   # IOAudio2Family __DATA_CONST
    },
    "com.apple.driver.AppleIDAMInterface": {},
    "com.apple.driver.AppleUSBEthernetDevice": {
        0xfffffff006c5c860: 0xfffffff006dc60e0,   # IONetworkingFamily __DATA_CONST
    },
}
AUDIO_REFS = (0xfffffff005fa79a0, 0xfffffff005fa79c0, 0xfffffff006e52cc8, 0xfffffff007ac7708)


def _moved(layout, address):
    for piece in layout:
        old, size = piece["old"], piece["size"]
        if old <= address < old + size:
            return piece["new"] + address - old
    raise ValueError(f"{address:#x} 不在 AppleUSBAudio 的段里")


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    donor, current, reports = donor_8plus(), Path(input_path), {}
    for bundle, overrides in OVERRIDES.items():
        overrides = dict(overrides)
        if bundle == "com.apple.driver.AppleUSBDeviceAudioController":
            overrides.update({a: _moved(reports[AUDIO]["layout"], a) for a in AUDIO_REFS})
        out = output_dir / f"kernel.{bundle.rsplit('.', 1)[1]}.raw"
        reports[bundle] = transplant_kext(current, donor, bundle, out, overrides=overrides,
                                          cache_dir=output_dir.parent / "transplant-cache", verified_weak=LEGACY_WEAK)
        current = out
    report = dict(output_kernel=str(current),
                  kexts={b: dict(header_slot=r["header_slot"], verify=r["verify"]) for b, r in reports.items()})
    (output_dir / "port_usb_functions.json").write_text(json.dumps(reports, indent=1, default=hex))
    return report
