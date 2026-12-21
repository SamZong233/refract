"""系统信息里两处 iPad 硬件的显示（只改显示，不动行为）。偏移是改写层里 arm64e 瘦二进制的文件偏移。

Wi-Fi 固件版本：SPAirPortReporter -[SPAirPortInterface getIORegistryInfo:] 对网卡节点
IORegistryEntryCreateCFProperties 后取 "IO80211DriverVersion"。Mac 驱动在这里放固件串（wl0: … FWID），
iOS 的 AppleBCMWLANV3 放驱动版本，固件串在父节点 controller 的 "FirmwareVersion"。保留原来的存在性检查，
取值改成 IORegistryEntrySearchCFProperty(网卡, "IOService", "FirmwareVersion", NULL, 递归|向上)；
"FirmwareVersion\\0" 放在重排后腾出的 16 字节里，前面一条 b 跳过。原来缓存选择子的 x22 不再用，
后两处改成直接 ldr 选择子；网卡节点存进序言已保存、原本闲置的 w24。
IORegistryEntrySearchCFProperty 返回 +1 引用，这里交给 setFwVersion: 后没有 CFRelease，每次取 Wi-Fi 信息漏一个
CFString（几十字节）。不补：腾出的空间正好放下 "FirmwareVersion"，原函数里再塞一条调用要另找桩和指令位置，为一个
短命进程（系统信息报告器，取完就退出）的几十字节不值得多改一段 arm64e 改写过的代码。
（Locale: Unknown 不改：Mac 驱动 getLOCALE 的国家码表里没有 CN，真 Mac 在国内也是 Unknown。）

蓝牙芯片组名不在 bluetoothd 里改：它存在系统钥匙串里的根密钥等条目按程序 cdhash 设访问控制，改了二进制就读不出，
已有配对时判定"有配对却生成了新根密钥"而中止，蓝牙起不来。
"""

FIRMWARE = b"FirmwareVersion\0"
PATCHES = {
    "System/Library/SystemProfiler/SPAirPortReporter.spreporter/Contents/MacOS/SPAirPortReporter": (
        (0x6784, "1f2003d5", "f803022a"),       # mov w24, w2（网卡节点）
        (0x67b8, "1f2003d5", "d4fe3c58"),       # ldr x20, sel objectForKey:
        (0x67bc, "b4fe3c58", "62873710"),       # adr x2, CFSTR "IO80211DriverVersion"（存在性检查不变）
        (0x67c0, "42873710", "e10314aa"),       # mov x1, x20
        (0x67c4, "1f2003d5", "f5bc0094"),       # bl objc_msgSend
        (0x67c8, "e10314aa", "000900b4"),       # cbz x0, 0x68e8
        (0x67cc, "f3bc0094", "d70300d0"),       # adrp x23, NSString 类引用页
        (0x67d0, "c00800b4", "e0be45f9"),       # ldr x0, [x23, #0xb78]
        (0x67d4, "f50340f9", "e1183d58"),       # ldr x1, sel stringWithCString:encoding:
        (0x67d8, "d70300d0", "62010010"),       # adr x2, "FirmwareVersion"
        (0x67dc, "e0be45f9", "83008052"),       # mov w3, #4
        (0x67e0, "1f2003d5", "eebc0094"),       # bl objc_msgSend
        (0x67e4, "76183d58", "e20300aa"),       # mov x2, x0
        (0x67e8, "42be3250", "e003182a"),       # mov w0, w24
        (0x67ec, "1f2003d5", "61c03250"),       # adr x1, "IOService"
        (0x67f0, "e10316aa", "030080d2"),       # mov x3, #0
        (0x67f4, "83008052", "64008052"),       # mov w4, #3（kIORegistryIterateRecursively|Parents）
        (0x67f8, "e8bc0094", "d0bb0094"),       # bl IORegistryEntrySearchCFProperty
        (0x6800, "e00315aa", "05000014"),       # b 0x6814 → setFwVersion:
        (0x6804, "e10314aae4bc0094e20300aa1f2003d5", FIRMWARE.hex()),
        (0x6830, "e10316aa", "01163d58"),       # ldr x1, sel stringWithCString:encoding:（原 mov x1, x22）
        (0x6870, "e10316aa", "01143d58"),       # 同上
    ),
}


def apply(rel, data):
    for off, old, new in PATCHES[rel]:
        old, new = bytes.fromhex(old), bytes.fromhex(new)
        if data[off:off + len(old)] != old:
            raise ValueError(f"{rel} 不是 21G115 版本（{off:#x}）")
        data[off:off + len(new)] = new
