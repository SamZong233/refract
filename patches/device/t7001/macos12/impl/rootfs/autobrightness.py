"""亮度下限与可选的自动亮度：refract-autobrightnessd（autobrightness.m）+ LaunchAgent com.refract.autobrightness。

端口配置开关（ctx.t，写在 ports/j81.py 的 macos12 项里）：
- "brightness_floor"（默认 True）：装这个代理做亮度下限（滑块到 0 时 CoreBrightness 会关背光，iPad 没有亮度键，
  黑屏后找不回滑块）。
- "auto_brightness"（默认 False）：代理带 --auto，按环境光自动调亮度。默认不开：上机日志里 WindowServer 的
  commitBrightness 已带 ambient/filtered ambient 读数，system_profiler 也显示"Automatically Adjust Brightness: Yes"，
  CoreBrightness 自己的自动亮度可能已经在工作；两边同时调会抢。开了之后，CoreBrightness 的自动亮度开着时
  代理也会让路（见 autobrightness.m）。没有环境光传感器时 --auto 什么都不做，只剩下限。
两个都关时这一层为空（不装代理）。
"""
import plistlib
import shutil
import subprocess
from pathlib import Path

from patches.system.macos12.impl.rootfs import ios_binary

SRC = Path(__file__).with_name("autobrightness.m")
DAEMON = "usr/libexec/refract-autobrightnessd"
PLIST = "System/Library/LaunchAgents/com.refract.autobrightness.plist"
FLOOR_SETTING, AUTO_SETTING = "brightness_floor", "auto_brightness"
# 同 ipados.CLANG_A8（那边 import 链较重，这里不引）
CLANG_A8 = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]


def enabled(ctx):
    """(装不装代理, 开不开自动亮度)。"""
    auto = bool(ctx.t.get(AUTO_SETTING, False))
    return bool(ctx.t.get(FLOOR_SETTING, True)) or auto, auto


def agent(auto):
    return dict(Label="com.refract.autobrightness",
                ProgramArguments=["/" + DAEMON, *(["--auto"] if auto else [])],
                RunAtLoad=True, KeepAlive={"SuccessfulExit": False}, ThrottleInterval=30,
                ProcessType="Adaptive", LimitLoadToSessionType=["Aqua", "LoginWindow"])


def build(ctx):
    """返回 (覆盖层根目录, cdhash 列表)；同一次运行里只编一次。"""
    cached = getattr(ctx, "_refract_autobrightness", None)
    if cached:
        return cached
    work = Path(ctx.wk("macos-autobrightness"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    install, auto = enabled(ctx)
    hashes = []
    if install:
        binary = root / DAEMON
        binary.parent.mkdir(parents=True)
        sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                             text=True).stdout.strip()
        # __CGPreLoginApp：登录窗口会话里也能连 WindowServer（同 oscar 的 refract-rotate）
        subprocess.run([*CLANG_A8, "-isysroot", sdk, "-fobjc-arc", "-framework", "AppKit", "-framework", "CoreGraphics",
                        "-framework", "IOKit", "-Wl,-sectcreate,__CGPreLoginApp,__cgpreloginapp,/dev/null",
                        str(SRC), "-o", str(binary)], check=True)
        binary.chmod(0o755)
        hashes.append(ios_binary.sign(binary, identifier="com.refract.autobrightness"))
        (root / PLIST).parent.mkdir(parents=True)
        (root / PLIST).write_bytes(plistlib.dumps(agent(auto)))
    ctx._refract_autobrightness = (root, hashes)
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
