"""窗口按钮触摸放大：refract-winbuttons（winbuttons.m）+ LaunchAgent com.refract.winbuttons（Aqua 会话）。

代理用辅助功能 API 取前台窗口三个标准按钮（关闭、最小化、缩放）的外接矩形，按 Darwin 通知 com.refract.winbuttons
发布（格式同屏幕键盘区域，见 winbuttons.m 文件头），WindowServer 里的触摸插件（touch_plugin.c）把附近的点按吸到
按钮上。按钮外观不变，只是触摸目标变大。

授权：辅助功能（kTCCServiceAccessibility）。程序并入 TrustCache（平台二进制），签名带
com.apple.private.tcc.allow，tccd 直接放行（同 ipados.TRACKPAD_ENTITLEMENTS 的 kTCCServiceListenEvent），
不必像 refract-osk 那样开机由 root 守护进程写 TCC 库。

端口配置开关（ctx.t，写在 ports/j81.py 的 macos12 项里）："window_button_targets"（默认 True）。关掉时这一层为空，
安装时删掉旧的代理；运行时另有偏好 com.refract.winbuttons Enabled（默认 YES），见 winbuttons.m。
"""
import plistlib
import shutil
import subprocess
from pathlib import Path

from patches.system.macos12.impl.rootfs import ios_binary

SRC = Path(__file__).with_name("winbuttons.m")
AGENT_BINARY = "usr/libexec/refract-winbuttons"
PLIST = "System/Library/LaunchAgents/com.refract.winbuttons.plist"
LABEL = "com.refract.winbuttons"
SETTING = "window_button_targets"
# 同 ipados.CLANG_A8（那边 import 链较重，这里不引）
CLANG_A8 = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]
# 辅助功能授权：平台二进制带这个 entitlement，tccd 对 AXIsProcessTrusted 和目标应用的 AX 客户端检查都直接放行
ENTITLEMENTS = {"com.apple.private.tcc.allow": ["kTCCServiceAccessibility"]}


def enabled(ctx):
    return bool(ctx.t.get(SETTING, True))


def agent():
    # 只在 Aqua 会话：登录窗口没有可用的标准窗口按钮。正常退出（Enabled = NO）不再拉起，崩溃时 10 秒后重来
    return dict(Label=LABEL, ProgramArguments=["/" + AGENT_BINARY],
                RunAtLoad=True, KeepAlive={"SuccessfulExit": False}, ThrottleInterval=10,
                ProcessType="Adaptive", LimitLoadToSessionType=["Aqua"])


def build(ctx):
    """返回 (覆盖层根目录, cdhash 列表)；同一次运行里只编一次。"""
    cached = getattr(ctx, "_refract_winbuttons", None)
    if cached:
        return cached
    work = Path(ctx.wk("macos-winbuttons"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    hashes = []
    if enabled(ctx):
        binary = root / AGENT_BINARY
        binary.parent.mkdir(parents=True)
        sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                             text=True).stdout.strip()
        subprocess.run([*CLANG_A8, "-isysroot", sdk, "-fobjc-arc", "-framework", "AppKit",
                        "-framework", "ApplicationServices", "-framework", "CoreGraphics",
                        str(SRC), "-o", str(binary)], check=True)
        binary.chmod(0o755)
        hashes.append(ios_binary.sign(binary, plistlib.dumps(ENTITLEMENTS), identifier=LABEL))
        (root / PLIST).parent.mkdir(parents=True)
        (root / PLIST).write_bytes(plistlib.dumps(agent()))
    ctx._refract_winbuttons = (root, hashes)
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
