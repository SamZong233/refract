"""Wi-Fi 扫描按 macOS 的约定工作（iOS IO80211ScanManager 和 macOS airportd 的两处差异）。

1. startScan 调 isScanDisallowedByAwdl：AWDL 活动且请求 flags（scan_data+0x648）不带 0x20（SCAN_LOW_LATENCY）
   时把 scan_type 改成 FAST_SCAN（只读缓存）。macOS airportd 开机就拉起 awdl0，请求从不带 0x20，
   缓存为空 → 0 个网络。改成恒返回 0（不降级）。
2. getScanResult 结果取完时返回 0xe0820446（Family Last Scan Result）。iOS 的 Apple80211Scan 认它和 EIO，
   macOS airportd 内置的 Apple80211Scan 只认 EIO(5)，其它值当失败并丢掉已取到的结果。改成返回 5
   （错误表里这个码对应的 errno 本来就是 5）。
   改的这条 orr 前面紧挨着 mov w8, #0x444; movk w8, #0xe082, lsl #16，三条连着只产出 0xe0820446 这一个值，
   而且是 w19（返回值）在这条路径上唯一的赋值：只有"取完"这条出口受影响，其它返回值原样。三条一起核对，
   前两条原样写回，常量的来源变了就拒绝打补丁。
"""
import struct

from core.patch import Patch
from patches.lib.kernel import Kernel

SITES = (
    (0xfffffff0062649e8, (0xD10343FF, 0xA9076FFC), (0x52800000, 0xD65F03C0)),   # isScanDisallowedByAwdl → mov w0,#0; ret
    (0xfffffff006266948, (0x52808888, 0x72BC1048, 0x321F0113),                 # mov w8,#0x444; movk w8,#0xe082,lsl#16;
     (0x52808888, 0x72BC1048, 0x528000B3)),                                    # orr w19,w8,#2 → mov w19,#5
)


class WlanScan(Patch):
    id = "kc.wlan_scan"
    layer = "kc"
    feature = "macos"
    requires = ("kc.j81_clean",)
    note = "Wi-Fi 扫描不因 AWDL 降级成只读缓存，结果取完返回 EIO（macOS airportd 的约定）"

    def apply(self, ctx, art):
        kernel = Kernel(art)
        data = bytearray(kernel.data)
        for site, old, new in SITES:
            off = kernel.offset(site, 4 * len(old))
            if struct.unpack_from(f"<{len(old)}I", data, off) != old:
                raise ValueError(f"IO80211 扫描补丁位置 {site:#x} 变化")
            struct.pack_into(f"<{len(new)}I", data, off, *new)
        out = ctx.wk("kc.wlan-scan.raw")
        with open(out, "wb") as f:
            f.write(data)
        return out
