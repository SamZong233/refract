"""从原机 iPadOS 15.8.8 搬到 macOS 系统卷的用户态部件：A8X 显卡驱动与编译器、带 BCM4350 固件的 BlueTool、触摸屏插件与固件、
软件 HEVC 解码器（见 HEVC_DECODER）、摄像头（见 camera）。

显卡：从 iPadOS 的 DSC 派生 AGX 驱动与编译器。

内核就是 iPadOS 的（AGXG4G + IOAcceleratorFamily2，IORegistry 声明 MetalPluginName = AGXMetalA8X），
缺的只是用户态。依赖两边是同一代：libLLVM 31001.255（版本同，但编译器一套用 iOS 的，见 LIBRARIES）/ IOGPU 35.29 两边相同，IOAccelerator 462.7→462.8，
Metal 261.13→263.8；三个库的全部 bind 在 macOS 缓存里都能按名字解析（标准库的 re-export 除外）。

做法同 N56 iOS 16 的 AGX（cache_derive.build_one）：源是 iPadOS DSC，目标是 macOS DSC。两边库路径不同
（Versions/A|C、GPUCompiler/MTLCompiler 的 31001、OpenGL 的 libCoreFSCache），目标索引按源路径加别名，
产物的 LC_LOAD_DYLIB 改成 macOS 路径。iOS 15 的缓存没有合并 GOT，不需要 16 的 GOT 修补。
LC_BUILD_VERSION iOS → macOS 12、Info.plist 平台键同改，4K 页 ad-hoc 重签（保留原权限），cdhash 进信任缓存。
目录结构保持 iOS 的平铺（驱动/编译器里有按 bundle 路径拼资源名的代码，CFBundle 在 macOS 上也认平铺）。

蓝牙：macOS 的 bluetoothd/BlueTool 与 iOS 同为 MobileBluetooth，但 macOS 的 BlueTool 不带 BCM4350 固件
（iPadOS 的把 J81/J82 的脚本与固件编在程序里），换成 iPadOS 的。macOS bluetoothd 只找 /dev/cu.BLTH，
iOS 内核建的是 /dev/uart.bluetooth。软链接由 bluetoothd 自己的 launchd 项建：ProgramArguments 换成 /bin/sh 包一层，
先等节点出现、建 /dev/cu.BLTH、把节点收成 bluetoothd 的用户独占（IOSerialBSDClient 建的串口节点是 0666，
bluetoothd 没占着时谁都能直接发 HCI），再 exec 原程序。原先是另一个 RunAtLoad 守护进程建链接，和 bluetoothd
谁先起没有保证；launchd 按需拉起或重启 bluetoothd 时也都先走这一步。
macOS bluetoothd 按设备树根的 board-id 选传输方式，iPad 没有就默认 PCIe，干等 Mac 的 IOBluetoothHCIController，
同步连它的进程（Language Chooser 等）全卡死；launchd 配置里给 BT_HCI_TRANSPORT=<协议>:<驱动>，博通芯片走标准
H4（H4BC/H4DS 是 CSR 的），驱动 POSIX 即开 /dev/cu.BLTH 的串口驱动；协议栈初始化时还会再按 IOKit 名字判一次，
见设备树补丁 dt.bluetooth_uart。
BlueTool 的 J81 开机脚本最后让芯片进 UART 睡眠（bcm -s 0x01,…：BT_WAKE 拉低即睡）并留在 115200。iOS 的
bluetoothd 经 /dev/btwake 拉 BT_WAKE，macOS 的不认这个节点，芯片一直不应答 HCI Reset：脚本里睡眠模式改 0，
bluetoothd 的波特率按 com.apple.BTStack 偏好（键为 uname 机型名）给 115200。
它的沙盒只放行字面路径 /dev/cu.BLTH，沙盒按解析后的路径判，软链接指到的 /dev/uart.bluetooth 要另加放行。
触摸屏：内核的 AppleMultitouchN1SPI 是"HID Bootloadable"，要用户态 HID 服务插件灌固件并出触摸事件；它的
IOCFPlugInTypes 写的是 iOS 路径 AppleMultitouchSPI.kext/PlugIns/MultitouchHID.plugin，macOS 的同一插件
（5460 对 iOS 5100，同一套代码）在 AppleMultitouchDriver.kext 里、只在 DSC 中，在 iOS 路径放代理插件
（touch_plugin.c，触摸翻成指针/滚动/右键；WindowServer 沙盒另放行 AppleMultitouchSPIUserClient）；固件 J81.mtprops 两边逐字节相同，系统卷排除了 usr/share/firmware，从原机拷。
固件由驱动自己 bootload，但要用户态先把 mtprops 里按 mt-merge-personality 选中的字典（Constructed Firmware 等）
setProperties 给它：iOS 是开机 LaunchDaemon mtmergeprops 做的，macOS 没有这个程序，连 plist 一起从原机搬。
IOKit 延迟匹配：iOS 内核里标 IOMatchDefer 的 personality（HID 鼠标/键盘等 IOHIDEventDriver）要等用户态发
OSKext 的 File Set 请求才放行，根节点也一直忙着，IOKit 不安静（SCNetwork 建默认配置等它，设置助理卡住）。
iOS 发请求的是 driverkitd，macOS 由 kernelmanagerd 做，搬 iPadOS 的 driverkitd 与 plist；kernelmanagerd 只留
路径查询（kernelmanagerd.py），不碰内核的 IOCatalogue/KC，也不占 driverkitd 的 HostSpecialPort 15。
横屏：面板扫描是竖屏，SkyLight 内部开机就按 90° 合成、对外报 0°（native_rotation.py）；iBEC 把 DT display-rotation
设成 360-DISPLAY_ROTATION（logo 同向）。自动旋转由 refract-rotate（rotate.c）做：去抖后先发布"旋转中"标志与代次号，
等显示回调落定再发布新角度；触摸插件每帧经共享的 Darwin 通知状态读方向，旋转中丢弃触摸。
Wi-Fi 不用换程序：两边 wifiFirmwareLoader 同一份代码，文件由内核驱动给出；固件由收尾从原机系统卷拷。
"""
import hashlib
import inspect
import io
import json
import plistlib
import re
import shutil
import struct
import subprocess
from collections import Counter
from pathlib import Path

from core import log
from core import target as targets
from patches.lib import arm64e
from patches.system.macos12.impl.rootfs import ios_binary, userland

from patches.device.t7001.macos12.impl.rootfs import camera, kernelmanagerd, powerchime, sysinfo

IOS_CACHE = "System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64"
MAC_CACHE = "System/Library/dyld/dyld_shared_cache_arm64e"
# 从缓存派生的库（安装名即放置路径）与原样拷贝的 bundle 资源目录
# 编译器整套用 iPadOS 的（MTLCompiler 前端 + GPUCompiler 各库 + libLLVM）：macOS 的 GPUCompiler 31001 libLLVM
# 版本号相同但嵌入式 GPU 后端不全（少 600 多个导出），AGXCompiler::create("g4g-a1") 得到无效编译器，插件
# 不检查就用（写 +0x159 崩）；前端又把 LLVMContext/Module 直接交给插件，两边必须同一份 libLLVM。
# 放进独立目录 TOOLCHAIN_DIR（真目录；iOS 路径 GPUCompiler.framework/Libraries 在 macOS 上是指向
# Versions/31001 的符号链接，dyld 会解析到缓存里的 macOS 库），安装名/依赖一并改；按 31001 dlopen MTLCompiler
# 的两处（Metal 进程内：metal_compiler DSC 补丁；MTLCompilerService 自己的串：这里改盘上的 .xpc）都指过来，
# MTLCompiler 里按目录 dlopen 的串也改成这里。
TOOLCHAIN_DIR = "/System/Library/PrivateFrameworks/GPUCompiler.framework/iOS"
_GPUC = "/System/Library/PrivateFrameworks/GPUCompiler.framework/Libraries/"
IOS_TOOLCHAIN = (  # 跨版本缓存：非导出地址（libc++abi 的 typeinfo vtable+16 等）按最近导出 + 偏移绑定
    "/usr/lib/libLLVM.dylib",
    "/usr/lib/libllvm-flatbuffers.dylib",
    "/System/Library/PrivateFrameworks/MTLCompiler.framework/libMTLCompilerHelper.dylib",
    "/System/Library/PrivateFrameworks/MTLCompiler.framework/MTLCompiler",
    *(_GPUC + n for n in ("libGPUCompiler.dylib", "libGPUCompilerImpl.dylib", "libGPUCompilerImplLazy.dylib",
                          "libComposeFilters.dylib", "libGPUCompilerUtils.dylib", "libmetal_timestamp.dylib")),
    # GL 着色器插件（GL 程序 → AIR）：MTLCompiler 按 iOS 路径加载，那个路径上放的是中继 glvm_relay.c（见 GLVM_RELAY）
    "/System/Library/Frameworks/OpenGLES.framework/libGLVMPlugin.dylib",
)
GLVM_RELAY = "/System/Library/Frameworks/OpenGLES.framework/libGLVMPlugin.dylib"
# Metal 源码编译要的头文件、预编译模块与运行库（lib/darwin/libmetal_rt_ios.a：vector fract 等 ___metal_* 函数在里面）。
# MTLCompiler 在 TOOLCHAIN_DIR/lib/clang/<版本>/ 下找；必须用 iPadOS 自己这份（与其前端版本 31001.518 一致），
# 用 macOS 的（31001.525）缺 iOS 运行库，fract(float2/3/4) 等链接失败（MoltenVK/PPSSPP 的着色器）。
METAL_CLANG = "System/Library/PrivateFrameworks/GPUCompiler.framework/Libraries/lib/clang"
# OpenGL 窗口：macOS 自己的 GL 渲染器（改写层里的）追加依赖 gl_window_shim.m，内核没有 GL drawable 时在用户态模拟（见该文件）
GL_RENDERER = "System/Library/Extensions/AppleMetalOpenGLRenderer.bundle"
GL_WINDOW_SHIM = f"/{GL_RENDERER}/Contents/MacOS/refract-gl-window.dylib"
PLACE = {p: f"{TOOLCHAIN_DIR}/{p.rsplit('/', 1)[1]}" for p in IOS_TOOLCHAIN}
PLACE["/System/Library/VideoCodecs/VCPHEVC.videocodec"] = (
    "/System/Library/Video/Plug-Ins/VCPHEVCDecoder.bundle/Contents/MacOS/VCPHEVCDecoder")
PLACE["/System/Library/VideoDecoders/H264H6.videodecoder"] = (
    "/System/Library/Video/Plug-Ins/VXD393H264Decoder.bundle/Contents/MacOS/VXD393H264Decoder")
MTLCOMPILER_31001 = (b"/System/Library/PrivateFrameworks/MTLCompiler.framework/Versions/31001/MTLCompiler\0",
                     TOOLCHAIN_DIR.encode() + b"/MTLCompiler\0")
# MTLCompiler 只收 iOS 三元组的 AIR（Triple.getOS()==IOS 否则 "Target OS is incompatible."）；macOS 的
# SkyLight/CoreImage 着色器是 air64-apple-macosx，A8X 后端照样能编，放行
MTLCOMPILER_WORDS = {0x46e8: (struct.pack("<I", 0x54000721), struct.pack("<I", 0xD503201F)),   # b.ne → nop
                     # runVertexPasses 调 addVertexFetchingToModule 时固定传 true（把片元输入表从旧格式转成新格式）；
                     # Monterey 的 Metal 发来的已是新格式，再转一次类型变 0，getLLVMVectorType abort（OpenGL 的 GLSL 管线）
                     0xa9dc: (struct.pack("<I", 0x52800026), struct.pack("<I", 0x52800006))}  # mov w6, #1 → #0
COMPILER_SERVICE = "System/Library/Frameworks/Metal.framework/Versions/A/XPCServices/MTLCompilerService.xpc"
COMPILER_SERVICE_EXE = f"{COMPILER_SERVICE}/Contents/MacOS/MTLCompilerService"
MTLCOMPILER_LIBDIR = (_GPUC.encode() + b"\0", TOOLCHAIN_DIR.encode() + b"/\0")      # 按目录拼库名的串带结尾斜杠
LIBRARIES = (
    *IOS_TOOLCHAIN,
    "/System/Library/Extensions/AGXMetalA8X.bundle/AGXMetalA8X",
    "/System/Library/PrivateFrameworks/AGXCompilerCore-S2A8.framework/AGXCompilerCore-S2A8",
    "/System/Library/PrivateFrameworks/AGXCompilerConnection-S2A8.framework/AGXCompilerConnection-S2A8",
    "/System/Library/VideoCodecs/VCPHEVC.videocodec",
    "/System/Library/VideoDecoders/H264H6.videodecoder",
    "/System/Library/Extensions/AppleHDQGasGaugeControl.kext/PlugIns/AppleHDQGasGaugeHID.plugin/AppleHDQGasGaugeHID",
    "/System/Library/UserEventPlugins/AppleHDQGasGauge.plugin/AppleHDQGasGauge",
    camera.H6ISP,
)
# 电量计：内核的 AppleHDQGasGaugeControl（bq27540，HDQ）靠用户态 HID 服务插件轮询，读数再喂给 AppleARMPMUCharger；
# 它的 IOCFPlugInTypes 指向 iOS 路径 AppleHDQGasGaugeControl.kext/PlugIns/AppleHDQGasGaugeHID.plugin，macOS 没有，
# 没人读电量计：充电器只给估算电量（CapacityEstimated），没有电压/电流/温度/设计容量，powerd 报零容量、电池面板空白。
# 从 iPadOS 缓存派生（依赖只有 CoreFoundation/IOKit/CrashReporterSupport/libSystem），按 Contents/ 布局放在 iOS 登记的路径，由 hidd 加载。
GG_PLUGIN = "System/Library/Extensions/AppleHDQGasGaugeControl.kext/PlugIns/AppleHDQGasGaugeHID.plugin"
PLACE[f"/{GG_PLUGIN}/AppleHDQGasGaugeHID"] = f"/{GG_PLUGIN}/Contents/MacOS/AppleHDQGasGaugeHID"
# 它要 iOS 独有的 OSThermalNotificationCurrentLevel（libSystem），macOS 没有 → dlopen 失败。libSystem 依赖换成桩库。
GG_LIBRARY = f"/{GG_PLUGIN}/AppleHDQGasGaugeHID"
GG_SHIM = f"/{GG_PLUGIN}/Contents/Frameworks/refract-libsystem.dylib"
# 上面的 HID 插件只给热管理出电池温度事件；轮询电量计、把读数写给充电器（AppleARMPMUCharger）的线程由
# UserEventAgent 加载的 AppleHDQGasGauge.plugin 启动（XPCEventModuleInitializer GGEventInstall → startUpdateThread）。
# 同一套静态库，依赖相同（libSystem 同样换桩库）；UserEventAgent 要能开电量计用户客户端。
GG_UEA = "System/Library/UserEventPlugins/AppleHDQGasGauge.plugin"
PLACE[f"/{GG_UEA}/AppleHDQGasGauge"] = f"/{GG_UEA}/Contents/MacOS/AppleHDQGasGauge"
GG_LIBRARIES = (GG_LIBRARY, f"/{GG_UEA}/AppleHDQGasGauge")
# 软件 HEVC 解码器：macOS arm64 只有 AVD 硬件解码（GVA 只有 x86_64），A8X 没有 HEVC 硬件，HEIC（默认壁纸等）
# 解出来全空。iPadOS 给 A8 用的是 VCPHEVC.videocodec 里的软件解码器（含 HEIC 的 tile 解码），iOS 由 VideoToolbox
# 调 VCPHEVCRegisterDecoder 注册（hvc1、HEVCVideoDecoder_CreateInstance、IsHardwareAccelerated=false），
# macOS 按 Video/Plug-Ins 下 bundle 的 Info.plist 注册，照这个写。依赖里 CMCapture（macOS 没有，只有编码器用的
# 相机元数据键）与 IOSurface（iOS 的 IOSurfaceAccelerator* 在里面，macOS 在私有框架里）换成桩库 vcp_compat.c。
HEVC_DECODER = "/System/Library/VideoCodecs/VCPHEVC.videocodec"
HEVC_BUNDLE = "System/Library/Video/Plug-Ins/VCPHEVCDecoder.bundle"
HEVC_SHIMS = {   # iOS 依赖 → (桩库路径, 编译宏)
    "/System/Library/Frameworks/IOSurface.framework/IOSurface":
        (f"/{HEVC_BUNDLE}/Contents/Frameworks/refract-iosurface.dylib", "IOSURFACE"),
    "/System/Library/PrivateFrameworks/CMCapture.framework/CMCapture":
        (f"/{HEVC_BUNDLE}/Contents/Frameworks/refract-cmcapture.dylib", "CMCAPTURE"),
}
HEVC_INFO = dict(
    CFBundleExecutable="VCPHEVCDecoder", CFBundleIdentifier="com.refract.VCPHEVCDecoder",
    CFBundleInfoDictionaryVersion="6.0", CFBundleName="VCPHEVCDecoder", CFBundlePackageType="BNDL",
    CFBundleShortVersionString="1.0", CFBundleVersion="1", CFBundleSupportedPlatforms=["MacOSX"],
    CMClassImplementations=[dict(
        CMClassID="com.apple.videotoolbox.videodecoder",
        CMClassImplementationID="com.apple.videotoolbox.videodecoder.hevc.vcp",
        CMClassImplementationName="VCP HEVC Decoder", CMClassImplementationVersion=1,
        CMExecutableArchitectures=["arm64"], CMFactoryFunction="HEVCVideoDecoder_CreateInstance",
        CMManufacturer="Apple", CMMatchingInfo=dict(VTCodecType="hvc1", VTIsHardwareAccelerated=False))],
)
# H.264 硬件解码器：A8X 的解码硬件是 PowerVR VXD393，内核里的 AppleVXD393（含用户客户端）已随内核缓存在跑，
# 用户态是 iPadOS 缓存里的 H264H6.videodecoder（IMG 的 VXD 驱动库，经 AppleVXD393UserClient 收发码流/像素缓冲）。
# macOS 12 arm64 的 AppleVideoDecoder 找的是 AVD（IOAVDH264DecodeCapabilities），这里没有，只剩软解 AppleH264SW（评级 200）。
# iOS 由 VideoToolbox 调导出的 H264H6Register（检查平台后 VTRegisterVideoDecoder 注册六个类型，工厂是本地符号
# AppleVXD393WrapperH264DecoderCreateInstance）；macOS 按 Info.plist 找工厂函数，所以把这个本地符号补进导出表。
# 依赖只缺 CMCapture（只用到两个相机元数据键，同 HEVC 的桩库）；VideoToolbox/CoreMedia/CoreVideo/IOKit/IOSurface 的符号 macOS 12 都有。
H264_DECODER = "/System/Library/VideoDecoders/H264H6.videodecoder"
H264_BUNDLE = "System/Library/Video/Plug-Ins/VXD393H264Decoder.bundle"
H264_FACTORY = "AppleVXD393WrapperH264DecoderCreateInstance"
H264_EXPORTS = ("_H264H6Register", "_" + H264_FACTORY)
# VTDecoderXPCService 的沙盒（按 Info.plist 的 _SandboxProfile 读 Resources/VTDecoderSandboxProfile.sb）只放行 AVD、ProRes、
# JPEG 等 Mac 的用户客户端；不放行 AppleVXD393UserClient 时 IOServiceOpen 返回 kIOReturnNotPermitted（0xe00002be），
# 解码器建不起来，VideoToolbox 回退到软解。内核侧没有额外的 entitlement 限制（实测放行沙盒后即可打开）。
H264_SANDBOXES = tuple(
    f"System/Library/Frameworks/VideoToolbox.framework/Versions/A/XPCServices/{n}.xpc/Contents/Resources/VTDecoderSandboxProfile.sb"
    for n in ("VTDecoderXPCService", "VTDecoderXPCServiceZonto"))
H264_SANDBOX_RULE = (';; refract: A8X 的 H.264 硬解码（VXD393）\n(allow iokit-open-service\n\t\t(iokit-registry-entry-class "AppleVXD393"))\n'
                     '(allow iokit-open\n\t\t(iokit-user-client-class "AppleVXD393UserClient"))\n')
H264_SHIMS = {
    "/System/Library/PrivateFrameworks/CMCapture.framework/CMCapture":
        (f"/{H264_BUNDLE}/Contents/Frameworks/refract-cmcapture.dylib", "CMCAPTURE"),
}
H264_INFO = dict(
    CFBundleExecutable="VXD393H264Decoder", CFBundleIdentifier="com.refract.VXD393H264Decoder",
    CFBundleInfoDictionaryVersion="6.0", CFBundleName="VXD393H264Decoder", CFBundlePackageType="BNDL",
    CFBundleShortVersionString="1.0", CFBundleVersion="1", CFBundleSupportedPlatforms=["MacOSX"],
    CMClassImplementations=[dict(
        CMClassID="com.apple.videotoolbox.videodecoder",
        CMClassImplementationID="com.apple.videotoolbox.videodecoder.vxd393.avc",
        CMClassImplementationName="VXD393 AVC Decoder", CMClassImplementationVersion=1,
        CMExecutableArchitectures=["arm64"], CMFactoryFunction=H264_FACTORY, CMManufacturer="Apple",
        CMMatchingInfo=dict(VTCodecType=["avc1", "drmi", "eavc", "zavc", "cavc", "qavc"],
                            VTIsHardwareAccelerated=True, VTRating=400))],      # 软解 AppleH264SW 是 200
)
# 磁盘上的独立可执行文件（编译器 XPC 服务、BlueTool）
EXECUTABLES = (
    "System/Library/PrivateFrameworks/AGXCompilerConnection-S2A8.framework/XPCServices/"
    "AGXCompilerService-S2A8.xpc/AGXCompilerService-S2A8",
    "usr/sbin/BlueTool",
    "usr/libexec/mtmergeprops",
    "usr/libexec/driverkitd",
)
# 旧的独立建链接守护进程（现在由 bluetoothd 的启动包装建链接）。早先的层里有它：_bluetooth 从层里删掉，
# 但层只会往系统卷上加文件，已装系统上的那份要安装时显式删（见 OBSOLETE）。
BT_LINK = "System/Library/LaunchDaemons/com.refract.bluetooth-uart.plist"
# 早先版本装到系统卷上、现在不再产出的文件（相对卷根）：rootfs/ipados.py 部署本层之后 rm -f（不存在时什么都不做）
OBSOLETE = (BT_LINK,)
BT_DAEMON = "System/Library/LaunchDaemons/com.apple.bluetoothd.plist"
BT_TRANSPORT = "H4:POSIX"
BT_SLEEP = (b"bcm -s 0x01,0x00,0x00,0x01,0x01,0x00,0x01,0x00,0x00,0x00,0x00,0x01",
            b"bcm -s 0x00,0x00,0x00,0x01,0x01,0x00,0x01,0x00,0x00,0x00,0x00,0x01")
# A8X 的显示管线没有 ICC：IOMFB 没有 IOMFBSupportsICC 属性时 QuartzCore 默认当"支持"，之后下发 ICC 曲线/矩阵被内核回
# kIOReturnUnsupported（0xE00002C7）。系统级默认值里关掉 CAEnableDisplayICC（com.apple.coreanimation 域）。
CA_PREFS = "Library/Preferences/com.apple.coreanimation.plist"
CA_PREFS_PLIST = {"CAEnableDisplayICC": False}
BT_STACK = "Library/Preferences/com.apple.BTStack.plist"
BT_BAUD = "115200"
BT_SANDBOX = "usr/share/sandbox/bluetoothd.sb"
BT_SANDBOX_RULE = '\n(allow file-read* file-write-data file-ioctl\n(literal "/dev/uart.bluetooth"))\n'
# bluetoothd 的启动包装（sh -c 脚本 原程序 原参数…；$0 是原程序）：节点最多等 3 秒（内核通常开机早就建好，
# 不用等；没有蓝牙硬件/驱动时不再每次启动都干等 10 秒），没等到记一条 logger -t refract-bt 日志、照样 exec；
# chown/chmod 只在节点存在时做。包装以 root 运行（launchd 项带非 root 的 UserName 时构建直接报错，见 _bluetooth），
# 节点收成 root 独占，bluetoothd 同为 root。
BT_WAIT = 3
BT_WRAPPER = (f'i=0; while [ ! -c /dev/uart.bluetooth ] && [ $i -lt {BT_WAIT} ]; do /bin/sleep 1; i=$((i+1)); done; '
              '/bin/ln -sf /dev/uart.bluetooth /dev/cu.BLTH; '
              'if [ -c /dev/uart.bluetooth ]; then /usr/sbin/chown root:wheel /dev/uart.bluetooth; '
              '/bin/chmod 0600 /dev/uart.bluetooth; '
              f'else /usr/bin/logger -t refract-bt "no /dev/uart.bluetooth after {BT_WAIT}s, starting bluetoothd anyway"; fi; '
              'exec "$0" "$@"')
MT_PLUGIN = "System/Library/Extensions/AppleMultitouchSPI.kext/PlugIns/MultitouchHID.plugin"
MT_MAC_PLUGIN = "System/Library/Extensions/AppleMultitouchDriver.kext/Contents/PlugIns/MultitouchHID.plugin"
MT_PROXY_FACTORY = "5F1C2E7A-3B4D-4E8F-9A10-2B3C4D5E6F70"
MT_FIRMWARE = "usr/share/firmware/multitouch"
MT_MERGE_DAEMON = "System/Library/LaunchDaemons/com.apple.mtmergeprops.plist"
DISPLAY_ROTATION = 90            # 横屏：90 = 界面顶边在面板左边（Home 键在左）；Home 键在右用 270
# WindowServer 沙盒只放行 Mac 触控板的用户客户端（AppleMultitouchDeviceUserClient 等），iOS 驱动的另加
WS_SANDBOX = "System/Library/Sandbox/Profiles/com.apple.WindowServer.sb"
WS_SANDBOX_RULE = ('\n;; refract: iOS 内核的触摸屏驱动\n'
                   '(allow iokit-open (iokit-registry-entry-class "AppleMultitouchSPIUserClient"))\n'
                   '(allow iokit-set-properties (iokit-registry-entry-class "AppleMultitouchN1SPI"))\n'
                   ';; refract: 电量计插件（AppleHDQGasGaugeHID）直接读写 HDQ 串口，并开控制用户客户端\n'
                   '(allow file-read* file-write-data file-ioctl (literal "/dev/cu.gas-gauge"))\n'
                   '(allow iokit-open (iokit-registry-entry-class "AppleHDQGasGaugeControlUserClient"))\n'
                   ';; refract: 触摸插件的校准/参数覆盖文件（只读；插件自己校验 root 属主与权限）\n'
                   '(allow file-read* (literal "/Library/Preferences/com.refract.touch.plist"))\n')
DRIVERKIT_DAEMON = "System/Library/LaunchDaemons/com.apple.driverkitd.plist"
# 电量计插件由 WindowServer（macOS 的 HID 事件系统宿主）加载，它打开 AppleHDQGasGaugeControlUserClient 时
# 内核要 com.apple.gasgauge.user-access-device（iOS 上 backboardd 有），没有就 "is not entitled"、服务建不出来
WS_BINARY = "System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/Resources/WindowServer"
GG_ENTITLED = (WS_BINARY, "usr/libexec/UserEventAgent")       # 都要 com.apple.gasgauge.user-access-device
GG_ENTITLEMENTS = ["com.apple.gasgauge.user-access-device"]
# 同一块触控板冒充 USB 版妙控板 2，走苹果的触控板栈（偏好设置、手势）；personality 见 kc/trackpad_personality.py
# iOS 内核给 HID 设备（含蓝牙建的 IOHIDUserDevice）登记的 IOHIDLib 是 iOS 布局 IOHIDFamily.kext/PlugIns/IOHIDLib.plugin，
# macOS 在 Contents/PlugIns 下；找不到时 IOHIDDeviceCreate / IOHIDManager 打开设备报 0xe00002c7。补一个软链。
HIDLIB_LINK = ("System/Library/Extensions/IOHIDFamily.kext/PlugIns", "Contents/PlugIns")
# 设置向导给电脑名取 LaunchServices 里本机型号的类型描述（"<全名>的<描述>"），MobileDevices.bundle 里 AP
# 的三条（按机身颜色分）都是 "iPad Air 2 (Model A1566)"——给 Mac 区分外接 iOS 设备用的，本机名里不要型号号。
# CoreTypes.bundle/Contents/Library 是 firmlink 到 Data 卷的目录，首次开机由 Templates/Data 铺过去（cp -n），两处都写。
DEVICE_TYPES = "System/Library/CoreServices/CoreTypes.bundle/Contents/Library/MobileDevices.bundle/Contents/Info.plist"
DEVICE_TYPES_TEMPLATE = f"System/Library/Templates/Data/{DEVICE_TYPES}"
# 显示器偏好设置左上的机器图是内置屏的 display-resolution-preview-icon：WindowServer（SkyLight）开机按
# Icons.plist 的 vendors/<厂商>/products/<产品 "%x-c%d" 或 "%x"> 取，查不到就用写死的 MacBook Air 图（a03c-9d9da0）。
# 内置屏没有 externalDisplayAttributes 时 SkyLight 按机型给厂商 0x610、产品号，非 Mac 机型是 0x756e6b6e（'unkn'），
# MobileGestalt 机身色号恒 0；补一条 "756e6b6e" 指向从本机图标做的横屏图。
# 图 226×226、屏幕区挖透明（预览内容画在那），resolution-preview-* 是屏幕区矩形，原点左下。
# 机身色只在设备上有（设备树 device-colors 由 iBoot 从 syscfg 填），每种颜色各出一张 <PREVIEW>-<色>.tiff，
# <PREVIEW>.tiff 是软链，安装收尾按本机颜色改指（rootfs/finish.py）。
DISPLAY_ICONS = "System/Library/Displays/Contents/Resources/Overrides/Icons.plist"
DISPLAY_PREVIEW = "System/Library/Displays/Contents/Resources/Overrides/DisplayVendorID-610/DisplayProductID-756e6b6e"
# 系统信息"图形卡"的 Metal 系列：驱动对外声称 Apple5（macOS 框架要按 A12 分支走），A8X 硬件实际是 Apple 2，
# 只改显示文案（SPDisplaysReporter 只认 Apple 5/6/7 等几档，没有 Apple 2 的条目）
SP_DISPLAYS = "System/Library/SystemProfiler/SPDisplaysReporter.spreporter/Contents/Resources"
SP_FAMILY_KEY = "spdisplays_mtlgpufamilyapple5"
TRACKPAD_DAEMON = "usr/libexec/refract-trackpadd"
TRACKPAD_PLIST = "System/Library/LaunchDaemons/com.refract.trackpadd.plist"
TRACKPAD_PLIST_DATA = dict(Label="com.refract.trackpadd", RunAtLoad=True, KeepAlive=True,
                           ProgramArguments=[f"/{TRACKPAD_DAEMON}"])
TRACKPAD_ENTITLEMENTS = {"com.apple.developer.hid.virtual.device": True,
                         "com.apple.hid.manager.user-access-device": True,
                         "com.apple.hid.manager.user-access-keyboard": True,     # 源触控板挂在键盘设备上
                         "com.apple.hid.manager.user-access-protected": True,
                         "com.apple.hid.manager.user-access-privileged": True,
                         # 蓝牙键盘的 IOHIDUserDevice 带 RequiresTCCAuthorization，IOHIDLib 打开前要"输入监控"授权
                         # （不看上面的 entitlement），否则 TCC deny IOHIDDeviceOpen；平台二进制用这个免弹窗直接放行
                         "com.apple.private.tcc.allow": ["kTCCServiceListenEvent"]}
BUNDLES = (
    "System/Library/Extensions/AGXMetalA8X.bundle",
    "System/Library/PrivateFrameworks/AGXCompilerCore-S2A8.framework",
    "System/Library/PrivateFrameworks/AGXCompilerConnection-S2A8.framework",
)
# iOS 路径 → macOS 路径（框架的 Versions/A|C 按规则推）
MAC_PATHS = {
    "/System/Library/Frameworks/OpenGLES.framework/libCoreFSCache.dylib":
        "/System/Library/Frameworks/OpenGL.framework/Versions/A/Libraries/libCoreFSCache.dylib",
}
AGX_DRIVER = "/System/Library/Extensions/AGXMetalA8X.bundle/AGXMetalA8X"
# 补 macOS 专有 MTLDevice 方法的小库（agx_shim.c），作为驱动的附加依赖加载
AGX_SHIM = "/System/Library/Extensions/AGXMetalA8X.bundle/refract-agx-shim.dylib"   # 驱动包内：WindowServer 沙盒可读

# AGXMetalA8X 直接调 IOConnectCall* 发的是 iOS 编号的选择子，与 macOS 编号冲突（IOAccelerator 用的是 macOS 编号，
# 内核翻译）。约定：驱动直发的选择子一律 +0x1000，内核见到 >= 0x1000 就减回去原样放行。
# 表项：装载选择子的 mov w1,#imm 所在偏移（文本段 vmaddr==fileoff，= DSC VA - 0x1dadb1000）→ 原选择子。
# 25 处全是立即数，调用点：AsyncScalar 1、Scalar 1、Struct 23。
SELECTOR_BIAS = 0x1000
AGX_SELECTORS = {
    0x4b7b8: 0x10,                                  # IOConnectCallAsyncScalarMethod
    0x4c0ec: 0x8, 0x5fc78: 0xa,                     # Struct
    0x7a99c: 0x100,                                 # IOConnectCallScalarMethod
    **{a: 0xf for a in (0x4df40, 0x4df68, 0x4df98, 0x4dfc0, 0x4dfec, 0x4e070, 0x4e098, 0x51c90, 0x52254,
                        0x5249c, 0x53018, 0x53394, 0x53598, 0x535bc, 0x535ec, 0x539c0, 0x53b6c, 0x53bc0,
                        0x53be8, 0x53c10, 0x53e74)},  # Struct
}
# 内核（iogpu_compat.c 的 ios_selector_ok）只放行这几个 +0x1000 直通的 iOS 选择子，其余拒绝：改上表时两处一起改
KERNEL_PASSTHROUGH = frozenset({0x8, 0xa, 0xf, 0x10, 0x100})
assert set(AGX_SELECTORS.values()) == KERNEL_PASSTHROUGH, "AGX_SELECTORS 与 iogpu_compat.c ios_selector_ok 不一致"

# -[AGXA8XDevice featureProfile] 返回 iOS 的 A8 档 1；macOS Metal 的 -[_MTLDevice initLimits] 只认 6..9（A12 起）
# 和 0x2710/0x2711（Mac），不认就所有 limits 为 0，断言 maxColorAttachments > 0 失败。改成最低的 6（A12，
# 与 macOS AGXMetalA12 的 featureProfile 相同）；limits 比 A8X 实际能力偏高，先让设备建起来。
FEATURE_PROFILE_AT, FEATURE_PROFILE_IOS, FEATURE_PROFILE_MAC = 0x4cea8, 1, 6

# 本层自己编译的程序一律按 A8 生成代码：A8X 没有 LSE/v8.1+ 指令，默认的 apple-m1 目标里原子操作要陷入内核模拟（慢），
# v8.5 指令（CFINV/RMIF/FRINT32 等）直接 SIGILL。camera.py 有同样的一份（循环导入，不能 import）。
CLANG_A8 = ["clang", "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2"]

# 后台 GPU 分析：A8X 遇到 MMU 缺页（驱动按伪装的 A12 上限走到它不支持的路径时）会整块 GPU 卡死，没有恢复手段，
# WindowServer 跟着冻住。mediaanalysisd（照片/视频的 Vision、Espresso、MPS 计算）与 photoanalysisd 在空闲时
# 长时间跑 compute，是首次开机最可能撞上的（实测 mediaanalysisd 有 gpuEvent）。默认在系统卷上把它们的 launchd
# 配置标成 Disabled（只是默认值：用户可 launchctl enable 打开）。代价：照片的场景/人物识别、实况文本等后台分析不可用。
# 端口配置里写 "disable_background_gpu_analysis": False 可关掉这一项：重新构建、再装一次 rootfs 补丁，层里放的是
# 系统盘上的原版 plist，安装时把之前写上去的 Disabled 副本覆盖回原样（见 _gpu_analysis；光从层里删掉是撤不掉的）。
GPU_ANALYSIS_SETTING = "disable_background_gpu_analysis"
GPU_ANALYSIS_JOBS = (
    "System/Library/LaunchAgents/com.apple.mediaanalysisd.plist",
    "System/Library/LaunchDaemons/com.apple.mediaanalysisd.plist",
    "System/Library/LaunchAgents/com.apple.photoanalysisd.plist",
)


def _movz(reg, imm):
    return struct.pack("<I", 0x52800000 | imm << 5 | reg)


def _movz_w1(imm):
    return _movz(1, imm)


def _bias_selectors(binary):
    """选择子 +0x1000、featureProfile 改 6。"""
    words = {at: (_movz_w1(sel), _movz_w1(sel + SELECTOR_BIAS)) for at, sel in AGX_SELECTORS.items()}
    words[FEATURE_PROFILE_AT] = (_movz(0, FEATURE_PROFILE_IOS), _movz(0, FEATURE_PROFILE_MAC))
    _patch_words(binary, words)


def _patch_words(binary, words):
    """{偏移: (原指令, 新指令)}：逐字核对原指令，不符报错；已改过的跳过。"""
    data = bytearray(binary.read_bytes())
    for at, (old, new) in words.items():
        cur = bytes(data[at:at + 4])
        if cur == new:
            continue
        if cur != old:
            raise ValueError(f"{binary.name} +{at:#x} 原指令不符：{cur.hex()}")
        data[at:at + 4] = new
    binary.write_bytes(data)


def work_dir(ctx):
    return Path(ctx.wk("macos-ipados"))


def _mac_path(path, target, own):
    if path in own or path in target:
        return path
    if path in MAC_PATHS:
        return MAC_PATHS[path]
    directory, name = path.rsplit("/", 1)
    if directory.endswith(".framework"):
        for version in "AC":
            candidate = f"{directory}/Versions/{version}/{name}"
            if candidate in target:
                return candidate
    raise ValueError(f"macOS 没有 {path} 的对应库")


def _has_mac(path, target):
    try:
        return bool(_mac_path(path, target, ()))
    except ValueError:
        return False


def _display_preview(mac, root, icons):
    """icons：本机型各颜色的图标文件名（com.apple.ipad-air2-wifi-<色>.icns）。"""
    from PIL import Image, ImageChops, ImageFilter, TiffImagePlugin
    size = 226                                   # 点；和系统自带的一样再带一张 2 倍图（144 dpi）
    directory = root / DISPLAY_PREVIEW
    directory.parent.mkdir(parents=True, exist_ok=True)
    for name in icons:
        image = Image.open(mac / DEVICE_TYPES_TEMPLATE.rsplit("/", 1)[0] / "Resources" / name)
        image.load()                             # 取最大的 1024 图
        # 竖放图标 Home 键在下；PIL 逆时针转，Home 键在左（DISPLAY_ROTATION 90）要顺时针 90°
        image = image.convert("RGBA").rotate(DISPLAY_ROTATION - 180, expand=True)
        # 去掉投影：投影半透明，机身不透明；只留不透明区外扩 1 像素（1024 图上，给边缘抗锯齿）以内的部分，
        # 圆角处的投影也去得掉（只按外框裁会留在框内的圆角缺口里）
        alpha = image.getchannel("A")
        body = alpha.point(lambda a: 255 if a == 255 else 0).filter(ImageFilter.MaxFilter(3))
        image.putalpha(ImageChops.multiply(alpha, body))
        large = image.resize((size * 2, size * 2), Image.LANCZOS)
        pixels = large.load()
        blue = lambda x, y: pixels[x, y][3] > 200 and pixels[x, y][2] > pixels[x, y][0] + 40   # 图标里的蓝屏
        center = size                            # 屏幕是中间的矩形，从中心沿行列往外找边
        x0 = next(x for x in range(center, -1, -1) if not blue(x, center)) + 1
        x1 = next(x for x in range(center, size * 2) if not blue(x, center))
        y0 = next(y for y in range(center, -1, -1) if not blue(center, y)) + 1
        y1 = next(y for y in range(center, size * 2) if not blue(center, y))
        left, top, right, bottom = x0 // 2, y0 // 2, (x1 + 1) // 2, (y1 + 1) // 2
        large.paste((0, 0, 0, 0), (left * 2, top * 2, right * 2, bottom * 2))
        color = name.rsplit("-", 1)[1].removesuffix(".icns")
        buffer = io.BytesIO()                    # 直接写文件的话 Pillow 析构时会对已关的文件再收尾一次报错
        with TiffImagePlugin.AppendingTiffWriter(buffer, new=True) as tiff:
            for page, dpi in ((large.resize((size, size), Image.LANCZOS), 72), (large, 144)):
                page.save(tiff, format="TIFF", compression="tiff_lzw", dpi=(dpi, dpi))
                tiff.newFrame()
        Path(f"{directory}-{color}.tiff").write_bytes(buffer.getvalue())
    Path(f"{directory}.tiff").symlink_to(f"{directory.name}-{color}.tiff")     # 收尾按本机颜色改指
    plist = plistlib.loads((mac / DISPLAY_ICONS).read_bytes())
    plist["vendors"]["610"]["products"]["756e6b6e"] = {
        "display-resolution-preview-icon": f"/{DISPLAY_PREVIEW}.tiff",
        "resolution-preview-x": left, "resolution-preview-y": size - bottom,
        "resolution-preview-width": right - left, "resolution-preview-height": bottom - top}
    (root / DISPLAY_ICONS).write_bytes(plistlib.dumps(plist))


TRACKPAD_SRC = Path(__file__).with_name("trackpadd.c")
HELPER_SOURCES = ("touch_plugin.c", "vcp_compat.c", "gasgauge_compat.c")   # 本层编译的其余小程序（见 _helpers）


def _trackpadd(daemon):
    """编译并签名触摸板守护进程，返回 cdhash。"""
    daemon.parent.mkdir(parents=True, exist_ok=True)
    daemon.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-framework", "CoreFoundation", "-framework", "IOKit",
                    str(TRACKPAD_SRC), "-o", str(daemon)], check=True)
    return ios_binary.sign(daemon, plistlib.dumps(TRACKPAD_ENTITLEMENTS))


def _cdhash(path):
    info = subprocess.run(["codesign", "-dvvv", str(path)], capture_output=True, text=True).stderr
    found = re.search(r"CDHash=([0-9a-f]{40})", info)
    return found.group(1) if found else None


def _hashes_of(path):
    """path 现在进了信任缓存清单的 cdhash（重建它之前先从清单里删，被替换的旧二进制不再是受信任的平台代码）。
    薄 Mach-O 读出全部代码目录（rehash_macho 对没改过的文件不改任何东西；原版带 sha1+sha256 两份），bundle 用 codesign。"""
    path = Path(path)
    if not path.exists():
        return []
    hashes = []
    if path.is_file():
        data = bytearray(path.read_bytes())
        if data[:4] == b"\xcf\xfa\xed\xfe":
            try:
                hashes = [h.hex() for h, _ in arm64e.rehash_macho(data)]
            except (ValueError, struct.error, IndexError):
                pass
    found = _cdhash(path)
    return hashes + [found] if found and found not in hashes else hashes


def _swap_hashes(info, stale, fresh):
    """清单里去掉 stale（被替换的部件原来的 cdhash），加上 fresh。按次数删（同 userland._refresh）：stale 里出现几次就删
    几条，另一个内容完全相同、没被替换的二进制（同一 cdhash 在清单里另有一条）的条目留着。"""
    drop = Counter(stale)
    kept = []
    for h in info["cdhashes"]:
        if drop[h] > 0:
            drop[h] -= 1
            continue
        kept.append(h)
    return {**info, "cdhashes": kept + list(fresh)}


def _ws_sandbox(root, mac):
    """WindowServer 沙盒：原版加 WS_SANDBOX_RULE（触摸屏、电量计、触摸校准文件）。每次从系统盘原版重写，可重复执行。"""
    (root / WS_SANDBOX).parent.mkdir(parents=True, exist_ok=True)
    (root / WS_SANDBOX).write_text((mac / WS_SANDBOX).read_text() + WS_SANDBOX_RULE)


def _ws_sandbox_digest():
    return _digest(WS_SANDBOX, WS_SANDBOX_RULE, *_source(_ws_sandbox))


def _add_ws_sandbox(ctx, work, info):
    """早先生成的层：WindowServer 沙盒规则有变（如新加的触摸校准文件放行），从原版重写（文本配置，不进信任缓存）。"""
    log.log("ipados 层：更新 WindowServer 沙盒规则…")
    _ws_sandbox(work / "root", Path(ctx.mount_userland()))
    info = {**info, "ws_sandbox": _ws_sandbox_digest()}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _h264_sandboxes(root, mac):
    for rel in H264_SANDBOXES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text((mac / rel).read_text().rstrip("\n") + "\n\n" + H264_SANDBOX_RULE)


def _h264_bundle_files(root):
    """H.264 解码 bundle 里解码库以外的部分：CMCapture 桩库与 Info.plist。返回桩库的 cdhash。"""
    hashes = []
    (root / H264_BUNDLE / "Contents/Frameworks").mkdir(parents=True, exist_ok=True)
    for path, macro in H264_SHIMS.values():
        stub = root / path.lstrip("/")
        stub.unlink(missing_ok=True)
        subprocess.run([*CLANG_A8, "-dynamiclib",
                        f"-D{macro}", "-install_name", path, "-framework", "CoreFoundation",
                        str(Path(__file__).with_name("vcp_compat.c")), "-o", str(stub)], check=True)
        hashes.append(ios_binary.sign(stub))
    (root / H264_BUNDLE / "Contents/Info.plist").write_bytes(plistlib.dumps(H264_INFO))
    return hashes


def _touch_plugin(root, mac):
    """触摸屏代理插件（touch_plugin.c）：Info.plist、编译、封 bundle。返回 cdhash 列表。"""
    plugin = root / MT_PLUGIN / "Contents"
    (plugin / "MacOS").mkdir(parents=True, exist_ok=True)
    # 工厂 UUID 不能沿用原生的：CFPlugIn 按工厂 UUID 全进程登记，WindowServer 先给触摸屏载入代理，
    # 原生插件（妙控板服务用）再建就找不到工厂，_IOHIDServiceCreate 报 0xe00002c7。代理靠 dlsym 调原生工厂，
    # 不经 CF 的工厂表，换 UUID 不影响代理。
    info = plistlib.loads((mac / MT_MAC_PLUGIN / "Contents/Info.plist").read_bytes())
    info["CFBundleIdentifier"] = "com.refract.MultitouchHID.touch"
    info["CFPlugInFactories"] = {MT_PROXY_FACTORY: "IOHIDPlugInFactory"}
    info["CFPlugInTypes"] = {"0516B563-B15B-11DA-96EB-0014519758EF": [MT_PROXY_FACTORY]}  # kIOHIDServicePlugInTypeID
    (plugin / "Info.plist").write_bytes(plistlib.dumps(info))
    binary = plugin / "MacOS/MultitouchHID"
    binary.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-bundle", "-framework", "CoreFoundation", "-framework", "IOKit",
                    str(_HERE / "touch_plugin.c"), "-o", str(binary)], check=True)
    return [ios_binary.sign(root / MT_PLUGIN)]


def _hevc_stubs(root):
    """HEVC 解码 bundle 的桩库（vcp_compat.c）与 Info.plist。返回 cdhash 列表（bundle 本身由调用方在解码库就位后封）。"""
    hashes = []
    (root / HEVC_BUNDLE / "Contents/Frameworks").mkdir(parents=True, exist_ok=True)
    for path, macro in HEVC_SHIMS.values():
        stub = root / path.lstrip("/")
        stub.unlink(missing_ok=True)
        subprocess.run([*CLANG_A8, "-dynamiclib",
                        f"-D{macro}", "-install_name", path, "-framework", "CoreFoundation",
                        *(["-Wl,-reexport_framework,IOSurface"] if macro == "IOSURFACE" else []),
                        str(_HERE / "vcp_compat.c"), "-o", str(stub)], check=True)
        hashes.append(ios_binary.sign(stub))
    (root / HEVC_BUNDLE / "Contents/Info.plist").write_bytes(plistlib.dumps(HEVC_INFO))
    return hashes


def _gg_shim(root):
    """电量计插件的 libSystem 桩库（gasgauge_compat.c）。返回 cdhash 列表。"""
    shim = root / GG_SHIM.lstrip("/")
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-dynamiclib", "-install_name", GG_SHIM, "-Wl,-reexport-lSystem",
                    str(_HERE / "gasgauge_compat.c"), "-o", str(shim)], check=True)
    return [ios_binary.sign(shim)]


def _helper_paths(root):
    """_helpers 重建的各部件（换掉前从信任缓存清单里删它们的旧 cdhash）。"""
    return [root / MT_PLUGIN, *(root / p.lstrip("/") for p, _ in HEVC_SHIMS.values()), root / HEVC_BUNDLE,
            *(root / p.lstrip("/") for p, _ in H264_SHIMS.values()), root / H264_BUNDLE, root / GG_SHIM.lstrip("/")]


def _helpers(ctx, work, info):
    """早先生成的层重编本层的小程序（源码或编译参数有变，如补上 -mcpu=apple-a8），旧 cdhash 从清单删掉。"""
    log.log("ipados 层：重编触摸插件、解码桩库、电量计桩库…")
    root, mac = work / "root", Path(ctx.mount_userland())
    stale = [h for path in _helper_paths(root) for h in _hashes_of(path)]
    fresh = [*_touch_plugin(root, mac), *_hevc_stubs(root), ios_binary.sign(root / HEVC_BUNDLE),
             *_h264_bundle_files(root), ios_binary.sign(root / H264_BUNDLE), *_gg_shim(root)]
    info = {**_swap_hashes(info, stale, fresh), "helpers": _helpers_digest()}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _userland_patched():
    """[(相对路径, 改法)]：从用户态改写层拷来再改的 Mach-O。改法 None = 加电量计 entitlement，否则是补丁模块。"""
    return [*((rel, None) for rel in GG_ENTITLED),
            *((rel, m) for m in (sysinfo, powerchime, kernelmanagerd) for rel in m.PATCHES)]


def _patch_userland(ctx, root, mac):
    """加 entitlement / 打补丁的用户态二进制与 kernelmanagerd 的 launchd 配置。返回 cdhash 列表。"""
    hashes = []
    for rel, module in _userland_patched():
        data = bytearray((userland.out_dir(ctx) / rel).read_bytes())
        if module is None:
            arm64e.add_entitlements(data, GG_ENTITLEMENTS)
        else:
            module.apply(rel, data)
        hashes += [h.hex() for h, _ in arm64e.rehash_macho(data)]
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).unlink(missing_ok=True)
        (root / rel).write_bytes(data)
        (root / rel).chmod(0o755)
    (root / kernelmanagerd.DAEMON).parent.mkdir(parents=True, exist_ok=True)
    (root / kernelmanagerd.DAEMON).write_bytes(kernelmanagerd.daemon((mac / kernelmanagerd.DAEMON).read_bytes()))
    return hashes


def _compiler_service(ctx, root, mac):
    """macOS 的 MTLCompilerService（主程序取自改写层，已转成 arm64），只换 MTLCompiler 路径。返回 cdhash。"""
    service = root / COMPILER_SERVICE
    for src in (mac / COMPILER_SERVICE).rglob("*"):   # 只拷内容：系统卷文件带 restricted 标志，copystat 会被拒
        if src.is_file():
            dst = service / src.relative_to(mac / COMPILER_SERVICE)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.unlink(missing_ok=True)
            shutil.copyfile(src, dst)
    executable = root / COMPILER_SERVICE_EXE
    executable.unlink(missing_ok=True)
    shutil.copyfile(userland.out_dir(ctx) / COMPILER_SERVICE_EXE, executable)
    ios_binary.replace_cstring(executable, *MTLCOMPILER_31001)
    executable.chmod(0o755)
    return ios_binary.sign(service, ios_binary.entitlements(executable))


def _add_userland(ctx, work, info):
    """早先生成的层：改写层里的来源二进制或改法有变，重做这些文件，旧 cdhash 从清单删掉。"""
    log.log("ipados 层：用户态改写层有变，重做 WindowServer 等加 entitlement/补丁的二进制与 MTLCompilerService…")
    root, mac = work / "root", Path(ctx.mount_userland())
    stale = [h for path in (*(root / rel for rel, _ in _userland_patched()), root / COMPILER_SERVICE)
             for h in _hashes_of(path)]
    fresh = [*_patch_userland(ctx, root, mac), _compiler_service(ctx, root, mac)]
    info = {**_swap_hashes(info, stale, fresh), "userland": _userland_digest(ctx)}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _gpu_analysis_off(ctx):
    return bool(ctx.t.get(GPU_ANALYSIS_SETTING, True))


def _gpu_analysis(ctx, root, mac):
    """按 GPU_ANALYSIS_SETTING 往层里写后台 GPU 分析的 launchd 配置（不是 Mach-O，不进信任缓存）：
    关闭时写标成 Disabled 的副本；打开时写系统盘上的原版（逐字节拷贝）。层只会往系统卷上加/覆盖文件，
    光从层里删掉 Disabled 副本，已装系统上的那几份不会消失；放原版进去，安装时就把它们覆盖回原样（干净安装时与原文件相同）。"""
    off, done = _gpu_analysis_off(ctx), []
    for rel in GPU_ANALYSIS_JOBS:
        (root / rel).unlink(missing_ok=True)
        if not (mac / rel).exists():
            continue
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        if off:
            job = plistlib.loads((mac / rel).read_bytes())
            job["Disabled"] = True
            (root / rel).write_bytes(plistlib.dumps(job))
        else:
            (root / rel).write_bytes((mac / rel).read_bytes())
        done.append(rel.rsplit("/", 1)[1])
    if off:
        log.log(f"ipados 层：后台 GPU 分析默认关闭（{', '.join(done) or '系统盘上没有对应的 launchd 配置'}）")
    else:
        log.log(f"ipados 层：后台 GPU 分析保持开启，放入原版 launchd 配置以覆盖之前装过的 Disabled 副本"
                f"（{', '.join(done) or '系统盘上没有对应的 launchd 配置'}）")


def _gpu_analysis_digest(ctx):
    """开关值加写法：开关翻转、或写法变了（如改成"打开时放原版"）都要重做这一步。"""
    return _digest(_gpu_analysis_off(ctx), GPU_ANALYSIS_JOBS, *_source(_gpu_analysis))


def _add_gpu_analysis(ctx, work, info):
    _gpu_analysis(ctx, work / "root", Path(ctx.mount_userland()))
    info = {**info, "gpu_analysis_off": _gpu_analysis_off(ctx), "gpu_analysis": _gpu_analysis_digest(ctx)}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _bluetooth(root, mac):
    """bluetoothd 的 launchd 项（传输方式、启动包装）与沙盒放行；都是文本配置，不进信任缓存。
    包装依赖沙盒由 bluetoothd 自己在 exec 之后套（/usr/share/sandbox 下的按名字配置）：launchd 项若带
    SandboxProfile，sh 也会被关进沙盒、建不了链接，所以遇到就报错，不静默装一个起不来的蓝牙。"""
    (root / BT_LINK).unlink(missing_ok=True)
    daemon = plistlib.loads((mac / BT_DAEMON).read_bytes())
    if "SandboxProfile" in daemon:
        raise ValueError("bluetoothd 的 launchd 项带 SandboxProfile，启动包装会被沙盒拦住")
    argv = list(daemon.get("ProgramArguments") or [daemon["Program"]])
    program = daemon.get("Program", argv[0])
    if not program.endswith("/bluetoothd"):
        raise ValueError(f"bluetoothd 的 launchd 项程序不是 bluetoothd：{program}")
    # 包装要 chown/chmod 串口节点、建 /dev 下的软链接，只能以 root 跑；launchd 项改成别的用户时同样报错，不静默装坏
    if daemon.get("UserName", "root") != "root":
        raise ValueError(f"bluetoothd 的 launchd 项 UserName 是 {daemon['UserName']}，启动包装需要 root")
    daemon["Program"] = "/bin/sh"
    daemon["ProgramArguments"] = ["/bin/sh", "-c", BT_WRAPPER, program, *argv[1:]]
    daemon.setdefault("EnvironmentVariables", {})["BT_HCI_TRANSPORT"] = BT_TRANSPORT
    (root / BT_DAEMON).parent.mkdir(parents=True, exist_ok=True)
    (root / BT_DAEMON).write_bytes(plistlib.dumps(daemon))
    (root / BT_SANDBOX).parent.mkdir(parents=True, exist_ok=True)
    (root / BT_SANDBOX).write_text((mac / BT_SANDBOX).read_text() + BT_SANDBOX_RULE)


def _bt_digest():
    return _digest(BT_WRAPPER, BT_TRANSPORT, BT_SANDBOX_RULE, *_source(_bluetooth))


def _add_bluetooth(ctx, work, info):
    """早先生成的层：bluetoothd 的 launchd 项换成带启动包装的，删掉旧的建链接守护进程。"""
    log.log("ipados 层：bluetoothd 改由启动包装建 /dev/cu.BLTH 并收紧串口节点权限…")
    _bluetooth(work / "root", Path(ctx.mount_userland()))
    info = {**info, "bt": _bt_digest()}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _add_h264(ctx, work, info):
    """在已生成的层里补 H.264 硬解码 bundle（只派生 H264H6.videodecoder 一个库），cdhash 追加到 ipados.json。"""
    from patches.lib.dsc_derive.toolchain import setup
    setup()
    from patches.lib.dsc_derive import derive
    from patches.lib.dsc_derive.cache import CacheIndex

    root = work / "root"
    ipad, mac = Path(ctx.mount_rootfs(ctx.t["gpu_source"])), Path(ctx.mount_userland())
    tool = derive.extractor(work)
    log.log("ipados 层：补 H.264 硬件解码器（VXD393）…")
    _h264_sandboxes(root, mac)
    with CacheIndex(ipad / IOS_CACHE) as source, CacheIndex(mac / MAC_CACHE) as target:
        own, real = set(LIBRARIES), set(target.images)
        library = H264_DECODER
        mapping = {dep: PLACE.get(dep) or _mac_path(dep, real, own)
                   for dep in (l["path"] for l in source.images[library].loads)
                   if dep not in H264_SHIMS or _has_mac(dep, real)}
        for dep, path in mapping.items():
            if dep not in real and dep not in own:
                target.images[dep] = target.images[path]
        extracted = derive.extract(ipad / IOS_CACHE, tool, library, work / "extracted")
        derive.build_one(library, extracted, work / "libraries", work, source, target, derive.Resolver(source),
                         nearest_export=True)
    binary = root / PLACE[library].lstrip("/")
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(work / "libraries" / library.lstrip("/"), binary)
    ios_binary.retarget(binary, {**mapping, library: PLACE[library], **{d: p for d, (p, _) in H264_SHIMS.items()}})
    ios_binary.add_exports(binary, H264_EXPORTS)
    binary.chmod(0o755)
    hashes = [ios_binary.sign(binary), *_h264_bundle_files(root)]
    hashes.append(ios_binary.sign(root / H264_BUNDLE))
    info = {**info, "cdhashes": [*info["cdhashes"], *hashes], "h264": True}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


_HERE = Path(__file__).parent


def _digest(*parts):
    """增量标记：相关源码与参数的 sha256。源码改了标记就对不上，旧层会重做这一步（布尔标记做不到）。"""
    h = hashlib.sha256()
    for part in parts:
        h.update(part.read_bytes() if isinstance(part, Path) else repr(part).encode())
    return h.hexdigest()


def _source(*functions):
    """构建函数自己的源码（编译参数写在里面）：改了参数标记就对不上，增量构建会重做。"""
    return [inspect.getsource(f) for f in functions]


def _gl_digest():
    return _digest(_HERE / "agx_shim.c", _HERE / "glvm_relay.c", MTLCOMPILER_WORDS, CLANG_A8,
                   *_source(_agx_shim, _glvm_relay, _add_gl))


def _gl_renderer_binary(ctx):
    """GL 渲染器主程序取自用户态改写层（不是系统盘）：改写层重建后要跟着重做。"""
    return userland.out_dir(ctx) / GL_RENDERER / "Contents/MacOS/AppleMetalOpenGLRenderer"


def _gl_window_digest(ctx):
    return _digest(_HERE / "gl_window_shim.m", GL_WINDOW_SHIM, "整包取系统盘", CLANG_A8, _gl_renderer_binary(ctx),
                   *_source(_gl_window))


def _trackpadd_digest():
    return _digest(TRACKPAD_SRC, CLANG_A8, TRACKPAD_ENTITLEMENTS, *_source(_trackpadd))


def _helpers_digest():
    return _digest(*(_HERE / n for n in HELPER_SOURCES), CLANG_A8, HEVC_INFO, H264_INFO, MT_PROXY_FACTORY,
                   *_source(_touch_plugin, _hevc_stubs, _h264_bundle_files, _gg_shim))


def _camera_digest():
    """摄像头守护进程与 DAL 插件（camera.build）：源码、编译参数、launchd 项与插件 Info.plist。
    H6ISP.mediacapture 走 LIBRARIES 派生，不归这里。"""
    return _digest(_HERE / "appleh6camerad.m", _HERE / "camera_plugin.c", camera.CLANG, camera.LAUNCHD_PLIST,
                   camera.PLUGIN_INFO, *_source(camera.build))


def _add_camera(ctx, work, info):
    """早先生成的层重编摄像头守护进程与 DAL 插件（源码或编译参数有变；旧层没有这个标记时也重做一次），
    旧 cdhash 从清单删掉。"""
    log.log("ipados 层：重编摄像头守护进程与 DAL 插件…")
    root = work / "root"
    ipad, mac = Path(ctx.mount_rootfs(ctx.t["gpu_source"])), Path(ctx.mount_userland())
    stale = [h for path in (root / camera.DAEMON, root / camera.PLUGIN) for h in _hashes_of(path)]
    fresh = camera.build(ipad, mac, root, ios_binary.sign, ios_binary.entitlements)
    info = {**_swap_hashes(info, stale, fresh), "camera": _camera_digest()}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _userland_digest(ctx):
    """从用户态改写层拷来再改的二进制（WindowServer 等加 entitlement 的、sysinfo/powerchime/kernelmanagerd 打补丁的、
    MTLCompilerService）：改写层或改法变了要重做。"""
    out = userland.out_dir(ctx)
    return _digest(*(out / rel for rel, _ in _userland_patched()), out / COMPILER_SERVICE_EXE,
                   *(Path(m.__file__) for m in (sysinfo, powerchime, kernelmanagerd)), GG_ENTITLEMENTS, MTLCOMPILER_31001,
                   *_source(_patch_userland, _compiler_service))


def _agx_shim(root):
    """编译驱动垫片（agx_shim.c）；返回 cdhash。驱动包的签名由调用方在驱动主程序签完之后统一封。"""
    shim = root / AGX_SHIM.lstrip("/")
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-dynamiclib", "-Wl,-no_warn_inits", "-install_name", AGX_SHIM, "-lobjc",
                    str(_HERE / "agx_shim.c"), "-o", str(shim)], check=True)
    return ios_binary.sign(shim)


def _glvm_relay(root):
    """GL 插件中继（glvm_relay.c）编到 MTLCompiler 找的 iOS 路径上，返回 cdhash。"""
    relay = root / GLVM_RELAY.lstrip("/")
    relay.parent.mkdir(parents=True, exist_ok=True)
    relay.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-dynamiclib", "-install_name", GLVM_RELAY,
                    str(_HERE / "glvm_relay.c"), "-o", str(relay)], check=True)
    return ios_binary.sign(relay)


def _add_gl(ctx, work, info):
    """早先生成的层补 OpenGL 走 GPU 的部件：iPadOS 的 GL 插件、中继、MTLCompiler 一处、重编驱动垫片（agx_shim.c）并重签驱动包。"""
    from patches.lib.dsc_derive.toolchain import setup
    setup()
    from patches.lib.dsc_derive import derive
    from patches.lib.dsc_derive.cache import CacheIndex

    root = work / "root"
    ipad, mac = Path(ctx.mount_rootfs(ctx.t["gpu_source"])), Path(ctx.mount_userland())
    tool = derive.extractor(work)
    log.log("ipados 层：补 OpenGL 走 GPU（GL 插件、中继、MTLCompiler、驱动垫片）…")
    library = "/System/Library/Frameworks/OpenGLES.framework/libGLVMPlugin.dylib"
    compiler = root / PLACE["/System/Library/PrivateFrameworks/MTLCompiler.framework/MTLCompiler"].lstrip("/")
    driver_bundle = (root / AGX_SHIM.lstrip("/")).parent
    stale = [h for path in (root / PLACE[library].lstrip("/"), root / GLVM_RELAY.lstrip("/"), compiler,
                            root / AGX_SHIM.lstrip("/"), driver_bundle) for h in _hashes_of(path)]
    with CacheIndex(ipad / IOS_CACHE) as source, CacheIndex(mac / MAC_CACHE) as target:
        own, real = set(LIBRARIES), set(target.images)
        mapping = {dep: PLACE.get(dep) or _mac_path(dep, real, own) for dep in (l["path"] for l in source.images[library].loads)}
        for dep, path in mapping.items():
            if dep not in real and dep not in own:
                target.images[dep] = target.images[path]
        extracted = derive.extract(ipad / IOS_CACHE, tool, library, work / "extracted")
        derive.build_one(library, extracted, work / "libraries", work, source, target, derive.Resolver(source), nearest_export=True)
    binary = root / PLACE[library].lstrip("/")
    binary.unlink(missing_ok=True)
    shutil.copy2(work / "libraries" / library.lstrip("/"), binary)
    ios_binary.retarget(binary, {**mapping, library: PLACE[library]})
    binary.chmod(0o755)
    hashes = [ios_binary.sign(binary), _glvm_relay(root)]
    data = compiler.read_bytes()
    compiler.unlink()
    compiler.write_bytes(data)
    _patch_words(compiler, MTLCOMPILER_WORDS)          # 已打过的跳过
    compiler.chmod(0o755)
    hashes.append(ios_binary.sign(compiler))
    hashes.append(_agx_shim(root))
    hashes.append(ios_binary.sign(driver_bundle))   # 驱动包签名封住垫片
    info = {**_swap_hashes(info, stale, hashes), "gl": _gl_digest()}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def _metal_headers(ipad, root):
    """拷 iPadOS 的 Metal 头文件与运行库到 TOOLCHAIN_DIR/lib/clang（普通文件，不进信任缓存）。"""
    dst = root / TOOLCHAIN_DIR.lstrip("/") / "lib/clang"
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(ipad / METAL_CLANG, dst, symlinks=True)


def _add_metal_headers(ctx, work, info):
    """早先生成的层补 Metal 头文件与运行库。"""
    log.log("ipados 层：补 iPadOS 的 Metal 头文件与运行库…")
    _metal_headers(Path(ctx.mount_rootfs(ctx.t["gpu_source"])), work / "root")
    info = {**info, "metal_rt": True}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


class _SamePath(dict):
    """relink 的映射：依赖路径都不变。"""
    def __missing__(self, key):
        return key


def _gl_window(ctx, root, mac):
    """GL 渲染器包：整包取 macOS 系统盘（Info.plist、Resources 里的 metallib；改写层只有 Mach-O），主程序换成改写层的，
    追加窗口垫片依赖，编译垫片，重签渲染器包；返回 cdhash。"""
    dst = root / GL_RENDERER
    shutil.rmtree(dst, ignore_errors=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "-RX", str(mac / GL_RENDERER), str(dst)], check=True)       # -X：不带系统盘的扩展属性（com.apple.rootless 等，copytree / cp -R 复制失败）
    shutil.rmtree(dst / "Contents/_CodeSignature", ignore_errors=True)
    binary = dst / "Contents/MacOS/AppleMetalOpenGLRenderer"
    binary.unlink()
    shutil.copyfile(_gl_renderer_binary(ctx), binary)
    subprocess.run(["codesign", "--remove-signature", str(binary)], check=True, capture_output=True)
    data = bytearray(binary.read_bytes())
    binary.unlink()
    binary.write_bytes(ios_binary.relink(data, _SamePath(), (GL_WINDOW_SHIM,)))
    binary.chmod(0o755)
    shim = root / GL_WINDOW_SHIM.lstrip("/")
    shim.unlink(missing_ok=True)
    subprocess.run([*CLANG_A8, "-fno-objc-arc", "-dynamiclib",
                    "-Wl,-no_warn_inits", "-install_name", GL_WINDOW_SHIM, "-framework", "Foundation", "-framework", "IOSurface",
                    "-framework", "QuartzCore", "-framework", "OpenGL", "-framework", "IOKit", "-framework", "Metal", str(_HERE / "gl_window_shim.m"), "-o", str(shim)], check=True)
    return [ios_binary.sign(shim), ios_binary.sign(dst)]          # 包签名封住垫片，主程序 cdhash 随包


def _add_gl_window(ctx, work, info):
    """早先生成的层补 OpenGL 窗口垫片。"""
    log.log("ipados 层：补 OpenGL 窗口在 GPU 上显示（渲染器垫片）…")
    root = work / "root"
    stale = [h for path in (root / GL_WINDOW_SHIM.lstrip("/"), root / GL_RENDERER) for h in _hashes_of(path)]
    hashes = _gl_window(ctx, root, Path(ctx.mount_userland()))
    info = {**_swap_hashes(info, stale, hashes), "gl_window": _gl_window_digest(ctx)}
    (work / "ipados.json").write_text(json.dumps(info, indent=1) + "\n")
    return info


def build(ctx):
    """返回 (改写层根目录, cdhash 列表)；已生成则复用：各部件按自己的标记（源码、编译参数、改写层里的来源文件的
    sha256）只重做变了的那部分，被替换部件的旧 cdhash 从清单里删掉。"""
    work = work_dir(ctx)
    report = work / "ipados.json"
    if report.exists():
        info = json.loads(report.read_text())
        digest = _trackpadd_digest()
        if info.get("trackpadd") != digest:      # 源码或编译参数有变
            daemon = work / "root" / TRACKPAD_DAEMON
            info = {**_swap_hashes(info, _hashes_of(daemon), [_trackpadd(daemon)]), "trackpadd": digest}
            report.write_text(json.dumps(info, indent=1) + "\n")
            log.log("ipados 层：触摸板守护进程源码或编译参数有变，已重编")
        if not info.get("h264"):                 # 早先生成的层没有 H.264 硬解码 bundle：只补这一个
            info = _add_h264(ctx, work, info)
        if info.get("helpers") != _helpers_digest():   # 触摸插件/解码桩库/电量计桩库的源码或编译参数有变（如补 -mcpu=apple-a8）
            info = _helpers(ctx, work, info)
        if info.get("camera") != _camera_digest():   # 摄像头守护进程/DAL 插件的源码或编译参数有变（旧层没有这个标记）
            info = _add_camera(ctx, work, info)
        if info.get("userland") != _userland_digest(ctx):   # 改写层里的 WindowServer、MTLCompilerService 等有变
            info = _add_userland(ctx, work, info)
        if info.get("gl") != _gl_digest():       # 没有 OpenGL 走 GPU 的部件，或驱动垫片/中继/MTLCompiler/编译参数改动后要重做
            info = _add_gl(ctx, work, info)
        if not info.get("metal_rt"):             # 早先生成的层没有 iPadOS 的 Metal 头文件与运行库
            info = _add_metal_headers(ctx, work, info)
        if info.get("gl_window") != _gl_window_digest(ctx):   # 没有窗口垫片，或垫片/编译参数/改写层里的渲染器有变
            info = _add_gl_window(ctx, work, info)
        if info.get("gpu_analysis") != _gpu_analysis_digest(ctx):   # 开关翻转或写法有变（旧层只有 gpu_analysis_off）
            info = _add_gpu_analysis(ctx, work, info)
        if info.get("bt") != _bt_digest():       # bluetoothd 启动包装或其参数有变（旧层没有这个标记）
            info = _add_bluetooth(ctx, work, info)
        if info.get("ws_sandbox") != _ws_sandbox_digest():   # WindowServer 沙盒规则有变（旧层没有这个标记）
            info = _add_ws_sandbox(ctx, work, info)
        return work / "root", info["cdhashes"]
    from patches.lib.dsc_derive.toolchain import setup
    setup()
    from patches.lib.dsc_derive import derive
    from patches.lib.dsc_derive.cache import CacheIndex

    ipad, mac = Path(ctx.mount_rootfs(ctx.t["gpu_source"])), Path(ctx.mount_userland())
    shutil.rmtree(work, ignore_errors=True)
    root = work / "root"
    for bundle in BUNDLES:
        shutil.copytree(ipad / bundle, root / bundle, symlinks=True,
                        ignore=shutil.ignore_patterns("_CodeSignature", "PlugIns"))
    (root / "usr/sbin").mkdir(parents=True)
    shutil.copy2(ipad / "usr/sbin/BlueTool", root / "usr/sbin/BlueTool")
    ios_binary.replace_cstring(root / "usr/sbin/BlueTool", *BT_SLEEP)
    _bluetooth(root, mac)                        # 也建好 System/Library/LaunchDaemons，后面的 launchd 项要用
    (root / BT_STACK).parent.mkdir(parents=True)
    shutil.copytree(ipad / MT_FIRMWARE, root / MT_FIRMWARE)
    (root / "usr/libexec").mkdir(parents=True)
    shutil.copy2(ipad / "usr/libexec/mtmergeprops", root / "usr/libexec/mtmergeprops")
    shutil.copyfile(ipad / MT_MERGE_DAEMON, root / MT_MERGE_DAEMON)
    _ws_sandbox(root, mac)
    _h264_sandboxes(root, mac)
    for strings in sorted((mac / SP_DISPLAYS).glob("*.lproj/Localizable.strings")):
        table = json.loads(subprocess.run(["plutil", "-convert", "json", "-o", "-", str(strings)],
                                          check=True, capture_output=True).stdout)
        if table.get(SP_FAMILY_KEY, "").count("Apple 5") != 1:
            continue
        table[SP_FAMILY_KEY] = table[SP_FAMILY_KEY].replace("Apple 5", "Apple 2")
        target = root / strings.relative_to(mac)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plistlib.dumps(table, fmt=plistlib.FMT_BINARY))
    entitled_hashes = _patch_userland(ctx, root, mac)     # 含 kernelmanagerd 的 launchd 配置
    _gpu_analysis(ctx, root, mac)
    for bundle in (GG_PLUGIN, GG_UEA):
        (root / bundle / "Contents").mkdir(parents=True)
        shutil.copyfile(ipad / bundle / "Info.plist", root / bundle / "Contents/Info.plist")
    uea_info = root / GG_UEA / "Contents/Info.plist"
    info = plistlib.loads(uea_info.read_bytes())
    if isinstance(info.get("LimitLoadToSessionType"), str):        # macOS 的系统 UEA 插件写成数组
        info["LimitLoadToSessionType"] = [info["LimitLoadToSessionType"]]
    uea_info.write_bytes(plistlib.dumps(info))
    shutil.copy2(ipad / "usr/libexec/driverkitd", root / "usr/libexec/driverkitd")
    shutil.copyfile(ipad / DRIVERKIT_DAEMON, root / DRIVERKIT_DAEMON)
    (root / CA_PREFS).write_bytes(plistlib.dumps(CA_PREFS_PLIST))
    (root / BT_STACK).write_bytes(plistlib.dumps({targets.device(targets.current())["product"]: {"BaudRate": BT_BAUD}}))
    for plist in root.rglob("Info.plist"):                 # 先改：签名会封住 bundle 的 Info.plist
        ios_binary.retarget_plist(plist)
    types = plistlib.loads((mac / DEVICE_TYPES_TEMPLATE).read_bytes())
    model_code = targets.device(targets.current())["model"].upper()
    renamed = 0
    for decl in types["UTExportedTypeDeclarations"]:
        codes = decl.get("UTTypeTagSpecification", {}).get("com.apple.device-model-code", [])
        if model_code in codes and " (Model " in decl.get("UTTypeDescription", ""):
            decl["UTTypeDescription"] = decl["UTTypeDescription"].split(" (Model ")[0]
            renamed += 1
    if not renamed:
        raise ValueError(f"MobileDevices.bundle 里没有 {model_code} 的带型号描述")
    for rel in (DEVICE_TYPES, DEVICE_TYPES_TEMPLATE):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(plistlib.dumps(types, fmt=plistlib.FMT_BINARY))
    _display_preview(mac, root, sorted({d["UTTypeIconFile"] for d in types["UTExportedTypeDeclarations"]
                                        if model_code in d.get("UTTypeTagSpecification", {}).get("com.apple.device-model-code", [])}))
    tool = derive.extractor(work)
    log.log("搬 iPadOS 用户态部件：A8X 显卡驱动与编译器、BlueTool…")
    hashes = entitled_hashes
    with CacheIndex(ipad / IOS_CACHE) as source, CacheIndex(mac / MAC_CACHE) as target:
        own, real = set(LIBRARIES), set(target.images)
        mapping = {dep: PLACE.get(dep) or _mac_path(dep, real, own)
                   for library in LIBRARIES for dep in (l["path"] for l in source.images[library].loads)
                   if dep not in {**HEVC_SHIMS, **H264_SHIMS} or _has_mac(dep, real)}   # CMCapture 只走桩库
        for dep, path in mapping.items():
            if dep not in real and dep not in own:
                target.images[dep] = target.images[path]                 # rebuild 按源路径查目标导出
        for rel in EXECUTABLES:                          # 先签：外层 framework 的签名要封住它
            binary = root / rel
            entitlements = ios_binary.entitlements(ipad / rel)
            ios_binary.retarget(binary, {p: PLACE.get(p) or _mac_path(p, real, own) for p in ios_binary.loads(binary)})
            hashes.append(ios_binary.sign(binary, entitlements))
        hashes.append(_compiler_service(ctx, root, mac))   # macOS 的编译服务，只换 MTLCompiler 路径
        hashes.append(_agx_shim(root))
        hashes += _touch_plugin(root, mac)
        hashes.append(_trackpadd(root / TRACKPAD_DAEMON))
        (root / HIDLIB_LINK[0]).parent.mkdir(parents=True, exist_ok=True)
        (root / HIDLIB_LINK[0]).symlink_to(HIDLIB_LINK[1])
        (root / TRACKPAD_PLIST).parent.mkdir(parents=True, exist_ok=True)
        (root / TRACKPAD_PLIST).write_bytes(plistlib.dumps(TRACKPAD_PLIST_DATA))
        hashes += _hevc_stubs(root)
        hashes += _h264_bundle_files(root)
        hashes.append(_glvm_relay(root))
        hashes += _gg_shim(root)
        hashes += camera.build(ipad, mac, root, ios_binary.sign, ios_binary.entitlements)
        for library in LIBRARIES:
            extracted = derive.extract(ipad / IOS_CACHE, tool, library, work / "extracted")
            derive.build_one(library, extracted, work / "libraries", work, source, target,
                             derive.Resolver(source),
                             nearest_export=library in IOS_TOOLCHAIN or library in (HEVC_DECODER, H264_DECODER, camera.H6ISP),
                             skip_sections=camera.H6ISP_SKIP if library == camera.H6ISP else ())
            binary = root / PLACE.get(library, library).lstrip("/")
            binary.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(work / "libraries" / library.lstrip("/"), binary)
            if library == AGX_DRIVER:
                _bias_selectors(binary)                  # 在 ios_binary.retarget 去签名之前，签名随后重做
            if library.endswith("/MTLCompiler"):
                ios_binary.replace_cstring(binary, *MTLCOMPILER_LIBDIR)
                _patch_words(binary, MTLCOMPILER_WORDS)
            shims = {dep: path for dep, (path, _) in HEVC_SHIMS.items()} if library == HEVC_DECODER else \
                {dep: path for dep, (path, _) in H264_SHIMS.items()} if library == H264_DECODER else \
                {"/usr/lib/libSystem.B.dylib": GG_SHIM} if library in GG_LIBRARIES else {}
            ios_binary.retarget(binary, {**mapping, library: PLACE.get(library, library), **shims},
                      (AGX_SHIM,) if library == AGX_DRIVER else ())
            if library == H264_DECODER:
                ios_binary.add_exports(binary, H264_EXPORTS)       # 在去签名之后、重签之前
            binary.chmod(0o755)
            hashes.append(ios_binary.sign(binary))
        hashes.append(ios_binary.sign((root / AGX_SHIM.lstrip("/")).parent))   # 和增量路径一样封驱动包（主程序与垫片都已签）
        _metal_headers(ipad, root)
        hashes += _gl_window(ctx, root, mac)
        hashes.append(ios_binary.sign(root / HEVC_BUNDLE))          # 封住 Info.plist 与桩库
        hashes.append(ios_binary.sign(root / H264_BUNDLE))
    report.write_text(json.dumps({"cdhashes": hashes, "trackpadd": _trackpadd_digest(), "h264": True,
                                  "helpers": _helpers_digest(), "camera": _camera_digest(),
                                  "userland": _userland_digest(ctx), "gl": _gl_digest(),
                                  "metal_rt": True, "gl_window": _gl_window_digest(ctx),
                                  "gpu_analysis_off": _gpu_analysis_off(ctx), "gpu_analysis": _gpu_analysis_digest(ctx),
                                  "bt": _bt_digest(), "ws_sandbox": _ws_sandbox_digest()},
                                 indent=1) + "\n")
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
