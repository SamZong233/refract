"""摄像头：DAL 插件 + appleh6camerad 守护进程 + iOS 15 的 H6ISP，分层仿 Mac 的 H13（AppleH13CameraInterface + appleh13camerad）。

内核的 AppleH6CamIn 是 iPadOS 的，用户态 ISP 驱动 H6ISP.mediacapture 从 iPadOS 缓存派生（ipados.LIBRARIES），
镜头校准表 adc-athena.bin.gz 原样拷。守护进程（appleh6camerad.m）加载 H6ISP，把帧（IOSurface）经 XPC 发给
DAL 插件（camera_plugin.c）；插件跑在用摄像头的 App 里，App 沙盒只放行 com.apple.appleh13camerad 这个服务名，
守护进程借用它，苹果的 appleh13camerad 的 launchd 项（等 H13 硬件的 IOKit 事件才起）整个换成我们的。
守护进程权限 = appleh13camerad 的权限 + AppleH6CamInUserClient。
守护进程空闲 30 秒自行退出（launchd 按 MachServices 按需再拉起），所以 launchd 项不设 KeepAlive。
两份源码与 build 自身的源码都计入 ipados._camera_digest，改了就会增量重编。
"""
import plistlib
import shutil
import subprocess
from pathlib import Path

H6ISP = "/System/Library/MediaCapture/H6ISP.mediacapture"
H6ISP_SKIP = {("__DATA", "__data")}           # ISP 固件编在 __data 里，不当指针扫
CALIBRATION = "System/Library/PrivateFrameworks/H6ISPServices.framework/adc-athena.bin.gz"
DAEMON = "usr/sbin/appleh6camerad"
DAEMON_ID = "com.apple.appleh6camerad"
H13_DAEMON = "usr/sbin/appleh13camerad"
H6_USER_CLIENT = "AppleH6CamInUserClient"
SERVICE = "com.apple.appleh13camerad"
LAUNCHD = "System/Library/LaunchDaemons/com.apple.appleh13camerad.plist"
LAUNCHD_PLIST = dict(Label=DAEMON_ID, ProgramArguments=[f"/{DAEMON}"], MachServices={SERVICE: True},
                     UserName="_cmiodalassistants", GroupName="_cmiodalassistants", ProcessType="Interactive",
                     ThrottleInterval=5)
PLUGIN = "System/Library/Frameworks/CoreMediaIO.framework/Versions/A/Resources/AppleH6CameraInterface.plugin"
PLUGIN_FACTORY = "6A1F0C2E-00F6-4A81-9F00-4836A8F1F600"
PLUGIN_INFO = dict(
    CFBundleDevelopmentRegion="English", CFBundleExecutable="AppleH6CameraInterface",
    CFBundleIdentifier="com.apple.cmio.DAL.AppleH6CameraInterface", CFBundleInfoDictionaryVersion="6.0",
    CFBundleName="Apple Camera", CFBundlePackageType="BNDL", CFBundleShortVersionString="1.0", CFBundleVersion="1",
    CFPlugInFactories={PLUGIN_FACTORY: "AppleH6CameraInterfaceNewPlugIn"},
    CFPlugInTypes={"30010C1C-93BF-11D8-8B5B-000A95AF9C6A": [PLUGIN_FACTORY]},   # kCMIOHardwarePlugInTypeID
    CMIOHardwareAssistantServiceNames=[SERVICE],
    # 只在有 A8X ISP 的机器上加载
    CMIOHardwarePlugInLazyLoadingInfo=[dict(IONameMatch="isp,s5l8960x", IOProviderClass="AppleARMIODevice")],
)
# 与 ipados.CLANG_A8 相同（不能 import：ipados 顶层就 import 本模块，循环导入）。A8X 没有 LSE 等 v8.1+ 指令，按 A8 生成代码
CLANG = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]


def build(ipad, mac, root, sign, entitlements):
    """H6ISP 之外的部件写进 root；sign/entitlements 用 ipados 的。返回 cdhash 列表。
    可在已有的层上重跑（ipados._add_camera 增量重编）：旧的守护进程和插件包先删掉。"""
    here = Path(__file__).parent
    (root / CALIBRATION).parent.mkdir(parents=True, exist_ok=True)
    (root / CALIBRATION).write_bytes((ipad / CALIBRATION).read_bytes())

    daemon = root / DAEMON
    daemon.parent.mkdir(parents=True, exist_ok=True)
    daemon.unlink(missing_ok=True)
    # IOKit：界面角度在 refract-rotate 发布之前取 DT /chosen display-rotation
    subprocess.run([*CLANG, "-fobjc-arc", *(f for n in ("Foundation", "CoreMedia", "CoreVideo", "IOSurface", "Accelerate",
                                                      "Security", "IOKit")
                                            for f in ("-framework", n)), "-lbsm",   # 来访者校验：SecTask、audit_token_to_*
                    str(here / "appleh6camerad.m"), "-o", str(daemon)], check=True)
    rights = plistlib.loads(entitlements(mac / H13_DAEMON))
    rights["com.apple.security.iokit-user-client-class"].append(H6_USER_CLIENT)
    hashes = [sign(daemon, plistlib.dumps(rights), DAEMON_ID)]

    (root / LAUNCHD).parent.mkdir(parents=True, exist_ok=True)
    (root / LAUNCHD).write_bytes(plistlib.dumps(LAUNCHD_PLIST))

    shutil.rmtree(root / PLUGIN, ignore_errors=True)
    contents = root / PLUGIN / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps(PLUGIN_INFO))
    subprocess.run([*CLANG, "-bundle", "-Wno-deprecated-declarations",
                    *(f for n in ("CoreFoundation", "CoreMediaIO", "CoreMedia", "CoreVideo", "IOSurface")
                      for f in ("-framework", n)),
                    str(here / "camera_plugin.c"), "-o", str(contents / "MacOS/AppleH6CameraInterface")], check=True)
    hashes.append(sign(root / PLUGIN))
    return hashes
