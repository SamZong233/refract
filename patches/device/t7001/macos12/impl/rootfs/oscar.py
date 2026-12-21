"""M8（Oscar）传感器与自动旋转：搬 iPadOS 15.8.8 的 oscard、固件、启动项，加旋转代理。

加速度计/陀螺仪/罗盘（AppleOscarAccelerometer 等）挂在 Oscar 协处理器下，内核驱动（AppleOscar）已随 iOS 内核带着、也匹配了，
但 AppleOscarProcessor 是 started=No：它要用户态给固件（AppleOscarFirmware 的 firmware-image = coremotion-oscar2-ipad5b.image），
iOS 上由 oscard 查询 AppleOscarFirmware 后用 com_apple_oscar_firmware_userclient 送进去；macOS 没有 oscard，传感器永远没有事件。
oscard 只依赖 CoreFoundation / AggregateDictionary / IOKit / libSystem，路径与 macOS 相同，只需改平台、重签。
启动项按 IOKit 匹配 AppleOscarFirmware 拉起（com.apple.iokit.matching），原样搬。
自动旋转：refract-rotate（rotate.c，LaunchAgent，在 LoginWindow 与 Aqua 会话里运行）启动时及屏幕配置变更时同步
SkyLight 真实旋转角度，并读加速度计 → SLSSetDisplayRotation 转屏，把角度写进 Darwin 通知
com.refract.display-rotation 的状态，触摸插件（touch_plugin.c）据此换算触摸坐标。
"""
import plistlib
import shutil
import subprocess
from pathlib import Path

from patches.system.macos12.impl.rootfs import ios_binary

DAEMON = "usr/libexec/oscard"
PLIST = "System/Library/LaunchDaemons/com.apple.oscard.plist"
FIRMWARE = "usr/standalone/firmware/oscar"
ROTATE = "usr/libexec/refract-rotate"
ROTATE_PLIST = "System/Library/LaunchAgents/com.refract.rotate.plist"
ROTATE_AGENT = dict(Label="com.refract.rotate", ProgramArguments=["/" + ROTATE], RunAtLoad=True, KeepAlive=True,
                    LimitLoadToSessionType=["Aqua", "LoginWindow"])


def build(ctx):
    """返回 (改写层根目录, cdhash 列表)。"""
    work = Path(ctx.wk("macos-oscar"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    ipad = Path(ctx.mount_rootfs(ctx.t["gpu_source"]))
    (root / DAEMON).parent.mkdir(parents=True)
    shutil.copy2(ipad / DAEMON, root / DAEMON)
    (root / PLIST).parent.mkdir(parents=True)
    shutil.copyfile(ipad / PLIST, root / PLIST)
    shutil.copytree(ipad / FIRMWARE, root / FIRMWARE)
    binary = root / DAEMON
    ios_binary.retarget(binary, {path: path for path in ios_binary.loads(binary)})
    binary.chmod(0o755)
    hashes = [ios_binary.sign(binary, ios_binary.entitlements(ipad / DAEMON))]
    agent = root / ROTATE
    subprocess.run(["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2",   # 同 ipados.CLANG_A8
                    "-fobjc-arc", "-framework", "CoreFoundation", "-framework", "CoreGraphics", "-framework", "IOKit",
                    "-framework", "AppKit", "-framework", "QuartzCore",   # 转屏遮罩（rotate_overlay.m）
                    "-Wl,-sectcreate,__CGPreLoginApp,__cgpreloginapp,/dev/null",
                    str(Path(__file__).with_name("rotate.c")), str(Path(__file__).with_name("rotate_overlay.m")),
                    "-o", str(agent)], check=True)
    hashes.append(ios_binary.sign(agent))
    (root / ROTATE_PLIST).parent.mkdir(parents=True, exist_ok=True)
    (root / ROTATE_PLIST).write_bytes(plistlib.dumps(ROTATE_AGENT))
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
