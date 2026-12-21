"""Home 键与电源键：refract-homed（homed.m）+ LaunchAgent com.refract.homed。

按键链路（内核 iPadOS 15.8.8 的 kc 里核对过）：AppleM68Buttons 驱动设备树 /buttons（compatible "buttons"，
button-names = hold、menu、voldown、volup、halleffect…），按下、松开各发一笔 IOHIDEvent 键盘事件：
hold（电源键）= 0x0C/0x30，menu（Home 键）= 0x0C/0x40，音量 = 0x0C/0xE9、0xEA。macOS 的 HID 事件系统（WindowServer）
照常收到，但 Menu 在 macOS 上没有动作，Power 上机也不睡眠。代理以监听方式（不拦截）收这两个键，自己做动作：
Home 单击显示桌面、双击调度中心、长按启动台（只在桌面）；电源键短按锁屏并睡眠、长按弹关机对话框（登录窗口、锁屏也管）。

端口配置开关（ctx.t，写在 ports/j81.py 的 macos12 项里）："hardware_buttons"（默认 True）。关掉时这一层为空，
补丁会删掉之前装过的代理。运行时开关在偏好域 com.refract.homebutton / com.refract.powerbutton（见 homed.m 文件头）。

授权（平台二进制，进信任缓存）：
- com.apple.private.hid.client.event-monitor：以监听类型连 HID 事件系统（WindowServer 自己也带这一条）；
- com.apple.private.tcc.allow：kTCCServiceListenEvent（"输入监控"：收键盘类事件）、kTCCServicePostEvent（Dock 接口
  不可用时发快捷键的后备）、kTCCServiceAppleEvents（给 loginwindow 发关机对话框/睡眠的苹果事件），免弹窗放行，
  同 ipados.TRACKPAD_ENTITLEMENTS 的做法。
"""
import plistlib
import shutil
import subprocess
from pathlib import Path

from patches.system.macos12.impl.rootfs import ios_binary

SRC = Path(__file__).with_name("homed.m")
DAEMON = "usr/libexec/refract-homed"
PLIST = "System/Library/LaunchAgents/com.refract.homed.plist"
LABEL = "com.refract.homed"
SETTING = "hardware_buttons"
# 同 ipados.CLANG_A8（那边 import 链较重，这里不引）
CLANG_A8 = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]
ENTITLEMENTS = {
    "com.apple.private.hid.client.event-monitor": True,
    "com.apple.private.tcc.allow": ["kTCCServiceListenEvent", "kTCCServicePostEvent", "kTCCServiceAppleEvents"],
}
# LoginWindow 与 Aqua 会话各一个（电源键在登录窗口也要管）；只在控制台上的那个会话动作（homed.m 的 session_state）。
# Interactive：按键响应不受后台节流；没有按键时阻塞在运行循环上，不占 CPU。
# 退出码 0（不是 iPad 按键驱动）不再拉起；非零（WindowServer、HID 事件系统还没就绪）隔 ThrottleInterval 重来。
AGENT = dict(Label=LABEL, ProgramArguments=["/" + DAEMON], RunAtLoad=True, KeepAlive={"SuccessfulExit": False},
             ThrottleInterval=10, ProcessType="Interactive", LimitLoadToSessionType=["Aqua", "LoginWindow"])


def enabled(ctx):
    return bool(ctx.t.get(SETTING, True))


def build(ctx):
    """返回 (覆盖层根目录, cdhash 列表)；同一次运行里只编一次。"""
    cached = getattr(ctx, "_refract_homed", None)
    if cached:
        return cached
    work = Path(ctx.wk("macos-homed"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    hashes = []
    if enabled(ctx):
        # 在层外编译、签名（ios_binary.sign 会在二进制旁边留 .entitlements 文件），签好再拷进层里
        stage = work / "stage" / "refract-homed"
        stage.parent.mkdir(parents=True)
        sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                             text=True).stdout.strip()
        # __CGPreLoginApp：登录窗口会话里也能连 WindowServer（同 autobrightness、oscar 的 refract-rotate）
        subprocess.run([*CLANG_A8, "-isysroot", sdk, "-fobjc-arc",
                        "-framework", "AppKit", "-framework", "ApplicationServices", "-framework", "CoreServices",
                        "-framework", "CoreGraphics", "-framework", "IOKit",
                        "-Wl,-sectcreate,__CGPreLoginApp,__cgpreloginapp,/dev/null",
                        str(SRC), "-o", str(stage)], check=True)
        stage.chmod(0o755)
        hashes.append(ios_binary.sign(stage, plistlib.dumps(ENTITLEMENTS), identifier=LABEL))
        binary = root / DAEMON
        binary.parent.mkdir(parents=True)
        shutil.copy2(stage, binary)
        (root / PLIST).parent.mkdir(parents=True)
        (root / PLIST).write_bytes(plistlib.dumps(AGENT))
        for d in [root, *(p for p in root.rglob("*") if p.is_dir())]:
            d.chmod(0o755)
        (root / PLIST).chmod(0o644)
    ctx._refract_homed = (root, hashes)
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
