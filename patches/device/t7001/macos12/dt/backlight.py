"""背光节点加 force-brightness-control：让亮度滑块下发到 AppleARMBacklight。

亮度链路 corebrightnessd → SkyLight → QuartzCore → IOMobileFramebufferSwapSetBrightness →
BrightnessControl 的 BCAppleBacklightBrtControl -setNits:error:。setNits 入口要求背光服务或父节点带
dfr-brightness-control / force-brightness-control（IORegistryEntrySearchCFProperty 选项 3），否则直接
返回 NO，不发 IOKit。命中后写 brightness-nits（16.16 nits），iOS AppleARMBacklight 在
use-AAB-architecture 下接受。不用 dfr-brightness-control：内核会因此开 entitlement 检查并走 DFR 分支。
内核里没有引用 force-brightness-control，对 iOS 驱动无副作用。

最低亮度：J81 设备树 /backlight 自带 LminProduct 4 nits、LmidProduct 140 nits、LmaxProduct 400 nits（16.16）。
没有证据表明 iOS 的 AppleARMBacklight 会把下发的 brightness-nits 夹到 Lmin（iOS 上是 backboardd 按 Lmin 算），
而 macOS 的滑块到 0 时 CoreBrightness 会关背光，所以下限不放在设备树里，由用户态 refract-autobrightnessd
（t7001 rootfs.autobrightness）按 LmaxProduct 换算、事件驱动地拉回；这里不加属性。
"""
import json
import subprocess
from pathlib import Path

from core.patch import Patch
from core.tools import run
from patches.lib.devicetree import add_prop, find_node_by_path, load_jsonc

NODE = ["backlight"]


class BacklightForceControl(Patch):
    id = "dt.backlight_force_control"
    layer = "dt"
    role = "transform"
    feature = "macos"
    requires = ("dt.bluetooth_uart",)
    note = "背光节点加 force-brightness-control（macOS 亮度滑块生效）"

    def apply(self, ctx, art):
        path = Path(ctx.wk("DeviceTree.jsonc"))
        path.write_bytes(subprocess.run([ctx.tool("devicetree-parse"), str(art)], check=True,
                                        capture_output=True).stdout)
        tree = load_jsonc(path)
        node = find_node_by_path(tree["device-tree"], NODE)
        if node is None:
            raise ValueError("DeviceTree 缺少 /" + "/".join(NODE))
        add_prop(node, "force-brightness-control", 1, 4, 1)
        path.write_text(json.dumps(tree, ensure_ascii=False, indent=2) + "\n")
        output = ctx.wk("DeviceTree.backlight.raw")
        run([ctx.tool("devicetree-repack"), str(path), output])
        return output
