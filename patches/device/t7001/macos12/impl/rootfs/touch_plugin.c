// 触摸屏 HID 服务插件。iOS 内核的 AppleMultitouchN1SPI 在 IOCFPlugInTypes 里声明 iOS 路径
// AppleMultitouchSPI.kext/PlugIns/MultitouchHID.plugin，本插件放在该路径，代理 macOS 原生的 MultitouchHID
// （AppleMultitouchDriver.kext 里，只在 DSC 中）：原生插件按 parser-type 1 走内嵌触摸屏管理器
// （MTSimpleEmbeddedHIDManager，同 iOS），出 iOS 式 digitizer 触摸事件；macOS 的 NX 翻译器只认声明为
// 鼠标/指针的服务发出的 Pointer/Scroll 事件，这里把服务声明改成指针，把触摸翻译成：
//   单指（同 iPad）：按下时指针移过去；HoldToDragDelay 之内就移动超过 TapSlop = 单指滚动（与双指滚动同一条
//         精确滚动管线，带惯性）；不动按住 HoldToDragDelay 以上再移动 = 左键拖拽（从按下点开始，选字、拖窗口、
//         拖文件），按住满 HoldToDragDelay 时发一次 Darwin 通知 com.refract.touch.dragmode（只是通知，
//         提示界面由别的进程决定要不要做）；没移动就在抬起时出单击，不动按住超过 LongPress 再抬起出右键（可关）。
//         从屏幕边缘握持带里落下的单指移动时不滚动（握持的拇指滑动不该翻页），照旧按左键拖拽。
//         以上是 OneFingerScroll=YES 时的行为；默认 NO（或 HoldToDrag>0）：单指移动即左键拖拽（拖窗口、拉选择框、选字），
//         HoldToDrag>0 时不动按住即按左键。
//         点击/拖拽只看位移，时间只用事件自带的时间戳，系统卡顿时事件成批晚到也不会把轻点变成拖拽。
//         两次轻点离得近时第二次落在第一次的位置（双击）。
//   窗口按钮吸附：另一个会话代理把最前窗口红黄绿三个按钮的外接框发布成 Darwin 通知 com.refract.winbuttons
//         （格式同屏幕键盘区域）。单指轻点（不是长按右键）落在这个框外扩 SnapRadius（默认 8 pt，量到框的边）以内、
//         且框在手指落下前已经 WINBUTTONS_STABLE（0.1 秒）没变过时，点击改到最近那个按钮的中心（框等分三列，取列中心、
//         框的竖直中心），指针先移过去再按下抬起；框刚变过（刚切换窗口、刚移动）就照原样点。双击的第二下：第一下吸附过才吸附。
//   屏幕键盘区域：refract-osk 把键盘面板和浮动按钮的位置发布成 Darwin 通知状态（见下面"屏幕键盘区域"）。
//         单指落在这些区域里时按下即按左键、移动即拖拽、抬起即松开，不做长按右键、不做双击吸附，键盘才能
//         按住连发、按下高亮、拖动收起键；手指还按着（或同一帧里刚抬起）时另一指落在区域里，先松开前一个再按下
//         新的（快速打字时的手指交叠）。区域里不做双指手势：同一帧落下的几指按先后逐个按下，不会变成右键。
//         区域里也不用边缘握持规则：键盘横跨整个底边，最外侧一列和空格行都在握持带里。区域以外行为不变。
//   双指：整体平移超过 TapSlop 为带阶段的精确滚动（MayBegin/Began/Changed/Ended，抬手后快速甩动才有惯性），
//         不动轻点为右键；两指间距明显变化为捏合，发触控板缩放手势（NSEventTypeMagnify，见 zoom()），
//         两指连线明显转动为旋转（不发任何事件）。一旦判定为滚动/捏合/旋转就保持到手指抬起，不互相切换。
//   滚动（见 scroll()）：按点出连续滚动量，手指移动 1 pt 内容移动 ScrollSpeed pt，内容跟着手指走（同 iPad），
//         带 kIOHIDScrollEventOptionsNoAcceleration 标志，不让 IOHIDPointerScrollFilter 按鼠标滚轮再加速。
//   手掌/握持：MajorRadius 大的触点、固件取消的触点不参与；从屏幕边缘窄带内（屏幕键盘区域除外）落下、还没往里移动的触点在
//         有其他手指时不参与（握持的拇指不会把单指变双指），单独长按不出右键。
//   指针平滑：1€ 滤波，慢速去抖、快速几乎不滞后。热路径没有内存分配（只有交给系统的事件本身），没有轮询定时器。
// 坐标：面板始终按竖屏出归一化坐标，先按校准（Calibration*）展开到 0..1，再按界面相对面板的角度 R 转到屏幕。
// R 以 WindowServer 自己的合成方向为准（见下面"方向"）：SkyLight 的 SLCADisplay::set_rotation_angle 把内部角度
// 写进显示对象 +0x490 的同时，把它推给 Core Animation 的 -[CAWindowServerDisplay setOrientation:]
// （0 portrait，90 landscapeLeft，180 portraitUpsideDown，270 landscapeRight），本插件在自己的后台串行队列里读
// -[CAWindowServerDisplay orientation]，不在 HID 线程里调 WindowServer（CGMainDisplayID 在 HID 线程里会断言 abort），
// HID 线程只读原子变量。读到的角度另发布成 Darwin 通知 com.refract.display-rotation.actual 的状态给 refract-rotate。
// 在 WindowServer 里跨线程调 CA 的做法与防护（只在安静期枚举 displays 的副本、平时只读缓存的显示对象）见"方向"一节；
// UseWindowServerOrientation = NO 时完全不碰 CA，只用代理发布的角度（改 plist + 配置通知即生效）。
// refract-rotate 发布的 com.refract.display-rotation（见 rotate.c）现在主要用它的"转屏中"标志和代数：转屏期间插件
// 结束进行中的手势、丢弃触摸，到抬手为止；代理发布了新角度或"转屏中"时，插件等后台队列按这次发布重读过
// WindowServer 的方向再接着处理触摸（最多 VERIFY_TIMEOUT）；同角度、不带"转屏中"的重发不打断手势。
// 读不到 WindowServer 的方向时退回用代理发布的角度（记一次日志），
// 代理也还没发布过时用 DT /chosen display-rotation（iBEC 写，ibec/video_rotation.py）。
// 原生管理器要先设 TouchDetectionMode（iOS 由 backboardd 设）才派发，打开时设 0（非 253..255 即放行）。
// 参数集中在下面的 NUMBER_KEYS / BOOL_KEYS，可由 /Library/Preferences/com.refract.touch.plist 覆盖
// （root 所有、组和其他用户不可写），改完 `notifyutil -p com.refract.touch.config` 即重读。
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOCFPlugIn.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <mach/mach_time.h>
#include <math.h>
#include <notify.h>
#include <os/lock.h>
#include <os/log.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define REAL "/System/Library/Extensions/AppleMultitouchDriver.kext/Contents/PlugIns/" \
             "MultitouchHID.plugin/Contents/MacOS/MultitouchHID"

typedef struct __IOHIDEvent *IOHIDEventRef;
typedef uint32_t IOHIDEventType, IOHIDEventField;
typedef void (*IOHIDServiceEventCallback)(void *target, void *refcon, void *sender, IOHIDEventRef event,
                                          IOOptionBits options);
// IOHIDEvent* 在 macOS 12 SDK 里没有公开头文件，全是私有导出：一律 dlsym 取，不做强导入——强导入的符号在某个
// 系统版本里没了，dyld 就拒绝载入本插件，WindowServer 连触摸服务都起不来。载入时一次取齐（load_real）：
// 核心函数缺任何一个就不做代理，工厂直接交出原生插件（见 IOHIDPlugInFactory）；可选的缺了只关掉对应功能、记一行日志。
typedef struct {
    // 核心：读触摸、造指针/按键/滚动事件都要
    IOHIDEventType (*get_type)(IOHIDEventRef);
    CFArrayRef (*get_children)(IOHIDEventRef);
    uint64_t (*get_timestamp)(IOHIDEventRef);
    double (*get_float)(IOHIDEventRef, IOHIDEventField);            // IOHIDFloat 在 LP64 上是 double
    CFIndex (*get_integer)(IOHIDEventRef, IOHIDEventField);
    IOHIDEventRef (*create)(CFAllocatorRef, IOHIDEventType, uint64_t, IOOptionBits);
    void (*set_float)(IOHIDEventRef, IOHIDEventField, double);
    void (*set_integer)(IOHIDEventRef, IOHIDEventField, CFIndex);
    void (*append)(IOHIDEventRef, IOHIDEventRef, IOOptionBits);
    // 可选：没有阶段就只发滚动量（没有 Began/Ended，也不发缩放）；没有事件标志就不加"不加速"位
    void (*set_phase)(IOHIDEventRef, uint16_t);
    uint32_t (*get_flags)(IOHIDEventRef);
    void (*set_flags)(IOHIDEventRef, uint32_t);
} HidApi;
static HidApi hid;
static bool hid_ready;                          // 核心函数都取到了（load_real 里定，之后只读）
static const struct { const char *name; size_t offset; bool required; } HID_SYMBOLS[] = {
    {"IOHIDEventGetType", offsetof(HidApi, get_type), true},
    {"IOHIDEventGetChildren", offsetof(HidApi, get_children), true},
    {"IOHIDEventGetTimeStamp", offsetof(HidApi, get_timestamp), true},
    {"IOHIDEventGetFloatValue", offsetof(HidApi, get_float), true},
    {"IOHIDEventGetIntegerValue", offsetof(HidApi, get_integer), true},
    {"IOHIDEventCreate", offsetof(HidApi, create), true},
    {"IOHIDEventSetFloatValue", offsetof(HidApi, set_float), true},
    {"IOHIDEventSetIntegerValue", offsetof(HidApi, set_integer), true},
    {"IOHIDEventAppendEvent", offsetof(HidApi, append), true},
    {"IOHIDEventSetPhase", offsetof(HidApi, set_phase), false},
    {"IOHIDEventGetEventFlags", offsetof(HidApi, get_flags), false},
    {"IOHIDEventSetEventFlags", offsetof(HidApi, set_flags), false},
};
// 惯性标志（IOHIDEventScrollMomentumBits）。私有导出，dlsym 取，取不到就不做惯性
static void (*set_scroll_momentum)(IOHIDEventRef, uint8_t);
// 缩放手势事件的构造函数：kIOHIDEventTypeScale（7）。macOS 12 的 IOKit 不导出 IOHIDEventCreateZoomEvent
// （21G115 的 IOKit 导出表里没有，上机也是 dlsym 失败），原生触控板（MultitouchHID 的
// MTAppendZoomRotateTranslateEvent）的捏合缩放用的就是 IOHIDEventCreateScaleEvent(alloc, ts, 0, 0, z, 0)，
// 缩放量写在 z。私有导出，dlsym 取，取不到就不发缩放（捏合仍不出滚动）。IOHIDFloat 在 LP64 上是 double
typedef IOHIDEventRef (*CreateScaleEvent)(CFAllocatorRef, uint64_t, double, double, double, IOOptionBits);
static CreateScaleEvent create_scale_event;

enum { TYPE_BUTTON = 2, TYPE_SCROLL = 6, TYPE_DIGITIZER = 11, TYPE_POINTER = 17, OPTION_ABSOLUTE = 1 };
#define FIELD(type, n) (((type) << 16) | (n))
#define DIGITIZER_X FIELD(TYPE_DIGITIZER, 0)
#define DIGITIZER_Y FIELD(TYPE_DIGITIZER, 1)
#define DIGITIZER_INDEX FIELD(TYPE_DIGITIZER, 5)          // 路径编号：同一根手指按下到抬起不变
#define DIGITIZER_IDENTITY FIELD(TYPE_DIGITIZER, 6)       // 固件的手指分类，只记日志
#define DIGITIZER_EVENT_MASK FIELD(TYPE_DIGITIZER, 7)
#define DIGITIZER_TOUCH FIELD(TYPE_DIGITIZER, 9)
#define DIGITIZER_MAJOR_RADIUS FIELD(TYPE_DIGITIZER, 20)
#define POINTER_X FIELD(TYPE_POINTER, 0)
#define POINTER_Y FIELD(TYPE_POINTER, 1)
#define POINTER_BUTTONS FIELD(TYPE_POINTER, 3)
#define BUTTON_MASK FIELD(TYPE_BUTTON, 0)
#define BUTTON_NUMBER FIELD(TYPE_BUTTON, 1)
#define BUTTON_CLICKS FIELD(TYPE_BUTTON, 2)
#define BUTTON_PRESSURE FIELD(TYPE_BUTTON, 3)
#define BUTTON_STATE FIELD(TYPE_BUTTON, 4)
#define SCROLL_X FIELD(TYPE_SCROLL, 0)
#define SCROLL_Y FIELD(TYPE_SCROLL, 1)
#define SCROLL_PIXELS FIELD(TYPE_SCROLL, 3)
enum { DIGITIZER_MASK_CANCEL = 1 << 7 };                  // kIOHIDDigitizerEventCancel：固件判为无效（多为手掌）
enum { PHASE_BEGAN = 1, PHASE_CHANGED = 2, PHASE_ENDED = 4, PHASE_CANCELLED = 8, PHASE_MAY_BEGIN = 0x80 };
enum { MOMENTUM_CONTINUE = 1, MOMENTUM_START = 2, MOMENTUM_END = 4 };
// 事件标志位 8（kIOHIDScrollEventOptionsNoAcceleration）：IOHIDPointerScrollFilter::accelerateEvent 见到它（或位 16，
// 已加速）就不给滚动事件追加按滚轮加速表算出的子事件（21G115 反汇编：GetEventFlags 后 tbnz w0, #8）。
// 本服务声明为鼠标，这个过滤器会匹配上（IOHIDServiceConformsTo(1, 2) 得 100 分）
enum { EVENT_NO_ACCELERATION = 1 << 8 };

// ---- 面板几何（j81：9.7 英寸 264 ppi，竖放 1536×2048）----
#define PANEL_W 1536.0          // 竖放像素宽 = 数字化仪 X 轴
#define PANEL_H 2048.0          // 竖放像素高 = 数字化仪 Y 轴
#define PX_PER_PT 2.0           // 参数里的 pt 按 HiDPI 2x 换算：1 pt = 2 像素 ≈ 0.19 mm，与所选缩放分辨率无关

// ---- 内部常数（与手感无关的健壮性门限，不开放配置）----
#define STALL_GAP 0.25          // 秒：按住期间相邻两帧间隔超过即视为投递停顿，长按/按住不成立（退回单击）
#define BUSY_TIMEOUT 3.0        // 秒：代理置"转屏中"后一直不清（代理崩溃）时，超时后不再理会
#define FILTER_RESET_GAP 0.1    // 秒：滤波输入间隔超过即重置到真实位置（停顿后直接跳过去，不拖尾）
#define EURO_DCUTOFF 1.0        // Hz：1€ 滤波里速度估计的截止频率
#define LIFT_STILL 0.06         // 秒：双指抬起前停顿超过即不触发惯性
#define ROTATE_SLOP 0.44        // 弧度（约 25°）：双指连线转过即判为旋转手势
#define PINCH_MIN_SPREAD 4.0    // 像素：两指间距小于这个时不算比例（防除零、防重叠读数）
#define PINCH_MIN_STEP 0.002    // 缩放：单次相对变化小于这个不发，累积到下一帧
#define PINCH_STEP_MIN (-0.5)   // 缩放：单个事件的相对变化限幅（正常每帧只有百分之几，限幅只防异常读数）
#define PINCH_STEP_MAX 1.0
#define MOMENTUM_STOP 10.0      // 滚动 pt/秒：惯性降到这以下结束
#define MOMENTUM_MAX 6000.0     // 滚动 pt/秒：惯性初速上限
#define WINBUTTONS_STABLE 0.1   // 秒：窗口按钮框在手指落下前至少这么久没变过才吸附（见"窗口按钮框的发布时刻"）
#define VERIFY_TIMEOUT 0.5      // 秒：代理发布后等后台队列重读 WindowServer 方向的上限，超时就用已有的值
#define ORIENT_POLL_BUSY 0.1    // 秒：代理"转屏中"期间重读 WindowServer 方向的间隔（让 refract-rotate 收尾时读到新角度）
#define ORIENT_POLL_BUSY_MAX 3.0   // 秒：转屏中快速重读最多持续这么久（代理崩溃时不一直快速轮询）
#define ORIENT_POLL_IDLE 5.0    // 秒：平时兜底重读的间隔（漏掉通知时也能跟上），容差 2 秒
#define MOMENTUM_PERIOD_NS 16666667ull   // 惯性只在滑行期间按 60 Hz 出事件，平时定时器不启动
#define MAX_CONTACTS 16
#define CONFIG_PATH "/Library/Preferences/com.refract.touch.plist"
#define CONFIG_NOTE "com.refract.touch.config"
#define CONFIG_MAX_BYTES 65536

// ---- 屏幕键盘区域（refract-osk 发布，见 tools/oobe_keyboard/refract-osk.m 的 OSKSetRegion）----
// 每个区域一个 Darwin 通知名，状态是 64 位：位 48–63 = x，32–47 = y，16–31 = 宽，0–15 = 高，都是主屏的归一化
// 坐标 × 65535（左上角原点，界面当前方向，与本插件发出的绝对指针坐标 pointer_norm 同一个空间），0 = 不显示。
// 不用点或像素：用户选了缩放分辨率时点与像素不再是 2 倍，归一化坐标两边都不用知道分辨率。
// 本插件只在手指落下时读：notify_check 看共享内存，有变化才 notify_get_state 取一次存起来。
#define REGION_KEYBOARD_NOTE "com.refract.osk.region.keyboard"
#define REGION_BUTTON_NOTE "com.refract.osk.region.button"
enum { REGION_COUNT = 2 };
static const char *const REGION_NOTES[REGION_COUNT] = {REGION_KEYBOARD_NOTE, REGION_BUTTON_NOTE};
// 最前窗口红黄绿三个按钮的外接框（另一个会话代理发布），打包格式同上，0 = 没有
#define WINBUTTONS_NOTE "com.refract.winbuttons"
// 单指按住满 HoldToDragDelay、进入"移动即拖拽"时发一次（只 post，不带状态）
#define DRAGMODE_NOTE "com.refract.touch.dragmode"
// refract-rotate 在控制台会话里发布的"自然滚动"偏好（com.apple.swipescrolldirection）：1 开（默认），2 关，0 未知
#define SCROLLDIR_NOTE "com.refract.touch.scrolldirection"
enum { SCROLLDIR_NATURAL = 1, SCROLLDIR_TRADITIONAL = 2 };

// ---- 参数：默认值、合法范围都在这一处；plist 里同名键覆盖，类型不对或越界的键忽略并记日志 ----
typedef struct {
    double tap_slop, long_press, hold_to_drag, hold_delay, double_tap, double_tap_slop, two_tap, edge_band, palm_radius,
        pinch_threshold, pinch_axis, scroll_speed, momentum_decay, momentum_min, smooth_min_cutoff, smooth_beta,
        snap_radius, cal_x0, cal_x1, cal_y0, cal_y1;
    bool long_press_right, pinch_enabled, momentum, smoothing, one_finger_scroll, window_snap, scroll_invert, use_ws_orientation,
        debug;
} Config;

typedef struct { const char *key; size_t offset; double fallback, min, max; } NumberKey;
static const NumberKey NUMBER_KEYS[] = {
    {"TapSlop", offsetof(Config, tap_slop), 10, 2, 40},                 // pt：单指移动超过即拖拽，双指移动超过即滚动
    {"LongPress", offsetof(Config, long_press), 0.7, 0.3, 3},           // 秒：不动按住超过再抬起 = 右键
    // 秒：单指不动按住满这么久再移动 = 左键拖拽；之前就移动 = 单指滚动（OneFingerScroll 打开时）
    {"HoldToDragDelay", offsetof(Config, hold_delay), 0.4, 0.15, 2},
    // 秒：>0 时不动按住这么久即按下左键（旧行为），优先于长按右键，并关掉单指滚动（移动即拖拽）
    {"HoldToDrag", offsetof(Config, hold_to_drag), 0, 0, 3},
    {"DoubleTapInterval", offsetof(Config, double_tap), 0.5, 0.1, 1.5}, // 秒：与上次点击间隔不超过…
    {"DoubleTapSlop", offsetof(Config, double_tap_slop), 8, 0, 60},     // pt：…且距离不超过时，点在上次的位置（屏幕键盘区域内不吸附）
    {"TwoFingerTapMax", offsetof(Config, two_tap), 0.5, 0.1, 2},        // 秒：双指轻点（右键）最长按住时间
    {"EdgeBand", offsetof(Config, edge_band), 8, 0, 60},                // pt：屏幕边缘握持带宽；0 关闭
    {"PalmMajorRadius", offsetof(Config, palm_radius), 12, 0, 100},     // 数字化仪 MajorRadius 原始单位；0 关闭
    {"PinchThreshold", offsetof(Config, pinch_threshold), 20, 5, 200},  // pt：两指间距变化超过（且大于整体平移）即捏合
    // 诊断用：缩放量写进 Scale 事件的哪个轴（0 X，1 Y，2 Z）。默认 Z，同原生触控板，依据见 zoom()
    {"PinchAxis", offsetof(Config, pinch_axis), 2, 0, 2},
    // 滚动增益（像鼠标 DPI）：手指移动 1 pt 发出的精确滚动量。理论上 1 = 内容贴着手指走，但 21G115 上机实测
    // 1 时划一点内容就走很远、0.25 仍偏快（应用端还有一层放大，原因未查清），默认取 0.1，下限放到 0.01 便于细调
    {"ScrollSpeed", offsetof(Config, scroll_speed), 0.1, 0.01, 8},
    {"MomentumDecay", offsetof(Config, momentum_decay), 0.998, 0.99, 0.9995},  // 惯性每毫秒保留的速度比例（同 UIScrollView）
    {"MomentumMinVelocity", offsetof(Config, momentum_min), 300, 50, 5000},    // 手指 pt/秒：抬手速度低于不出惯性（甩动才有）
    // pt：轻点离窗口按钮框（量到框的边）不超过这么远就吸附到按钮中心。默认 8：框本身已有十几 pt 高，再大就会把
    // 标题栏下方工具栏/标签页上的点按也吸过去
    {"SnapRadius", offsetof(Config, snap_radius), 8, 0, 40},
    {"SmoothMinCutoff", offsetof(Config, smooth_min_cutoff), 1.0, 0.1, 30},    // Hz：1€ 最低截止频率（越低慢速越稳）
    {"SmoothBeta", offsetof(Config, smooth_beta), 0.05, 0, 1},                 // 1€ 速度系数（越大快速越跟手；滞后上限约 1/(2πβ) 像素）
    {"CalibrationXMin", offsetof(Config, cal_x0), 0, -0.05, 0.05},      // 面板竖放归一化坐标里，屏幕左边对应的读数
    {"CalibrationXMax", offsetof(Config, cal_x1), 1, 0.95, 1.05},       // …右边
    {"CalibrationYMin", offsetof(Config, cal_y0), 0, -0.05, 0.05},      // …上边（竖放时远离 Home 键的一边）
    {"CalibrationYMax", offsetof(Config, cal_y1), 1, 0.95, 1.05},       // …下边
};
typedef struct { const char *key; size_t offset; bool fallback; } BoolKey;
static const BoolKey BOOL_KEYS[] = {
    {"LongPressRightClick", offsetof(Config, long_press_right), true},
    {"PinchEnabled", offsetof(Config, pinch_enabled), true},   // 关掉后捏合仍识别（不出滚动），只是不发缩放
    {"Momentum", offsetof(Config, momentum), true},
    {"Smoothing", offsetof(Config, smoothing), true},
    {"OneFingerScroll", offsetof(Config, one_finger_scroll), false},  // YES：单指先移动 = 滚动、按住再移动 = 拖拽（HoldToDrag>0 时不生效）。
    // 默认关：上机按住转拖拽不可靠，桌面拉选择框、拖窗口都被滚动吃掉，单指照旧当鼠标，滚动用双指
    {"WindowButtonSnap", offsetof(Config, window_snap), true},        // 轻点吸附到最前窗口的红黄绿按钮
    // 滚动方向再反一次。默认内容跟着手指走，并按 refract-rotate 发布的"自然滚动"偏好补偿；上机方向反了时打开
    {"ScrollInvert", offsetof(Config, scroll_invert), false},
    // 触摸方向以 WindowServer 自己的 CA 显示方向为准（见"方向"）。设为 NO 就完全不碰 Core Animation 的对象，
    // 改用 refract-rotate 发布的角度（它也退回 CGDisplayRotation）：WindowServer 出现与本插件读方向相关的崩溃时用，不用重编
    {"UseWindowServerOrientation", offsetof(Config, use_ws_orientation), true},
    {"Debug", offsetof(Config, debug), false},           // 每个触点结束时记一行（时长、位移、半径、分类），用来调参
};

typedef struct {        // IOHIDServiceInterface2（IOHIDFamily IOHIDNXEventRouter 的函数表顺序）
    IUNKNOWN_C_GUTS;
    boolean_t (*open)(void *self, IOOptionBits options);
    void (*close)(void *self, IOOptionBits options);
    CFTypeRef (*copyProperty)(void *self, CFStringRef key);
    boolean_t (*setProperty)(void *self, CFStringRef key, CFTypeRef property);
    void (*setEventCallback)(void *self, IOHIDServiceEventCallback callback, void *target, void *refcon);
    void (*scheduleWithDispatchQueue)(void *self, dispatch_queue_t queue);
    void (*unscheduleFromDispatchQueue)(void *self, dispatch_queue_t queue);
    IOHIDEventRef (*copyEvent)(void *self, IOHIDEventType type, IOHIDEventRef matching, IOOptionBits options);
    IOReturn (*setOutputEvent)(void *self, IOHIDEventRef event);
} ServiceVtbl;

typedef struct { double x, y; } Spot;

// 旋转状态：低 16 位 = DT display-rotation 风格角度 (360-R)%360，位 16 = 有效，位 17 = 转屏中，高 32 位 = 代数
#define ROTATION_NOTE "com.refract.display-rotation"
#define ROTATION_VALID (1ULL << 16)
#define ROTATION_BUSY (1ULL << 17)
// 本插件发布的 WindowServer 实际方向（给 refract-rotate）：低 9 位 = R，位 16 = 有效，高 32 位 = 本插件的发布序号。
// 读不到时发布 0（无效），代理退回用 CGDisplayRotation
#define ACTUAL_NOTE "com.refract.display-rotation.actual"
#define ACTUAL_VALID (1ULL << 16)
enum { ROTATION_STABLE, ROTATION_CHANGED, ROTATION_SUSPENDED };

// PRESS：屏幕键盘区域内按住左键；ONE_SCROLL：单指滚动
enum { IDLE, PENDING, DRAG, TWO_PENDING, SCROLL, PINCH, ROTATE, PRESS, ONE_SCROLL };
enum { CONTACT_EDGE = 1, CONTACT_PALM = 2, CONTACT_CANCELLED = 4, CONTACT_RETIRED = 8 };

typedef struct {
    bool used;
    uint8_t flags;
    uint32_t id;
    CFIndex identity;
    uint64_t t0;
    Spot start, pos;            // 屏幕像素（当前方向）
    double edge0, radius;       // 起点到最近屏幕边的距离；最大 MajorRadius
} Contact;

typedef struct { bool ready; uint64_t t; Spot x, dx; } Euro;     // 二维 1€ 滤波（速度取模长，两轴同一截止频率）

typedef struct {
    IOCFPlugInInterface *plugin_vtbl;           // 接口指针 = &plugin_vtbl / &service_vtbl
    ServiceVtbl *service_vtbl;
    IOCFPlugInInterface **real;
    ServiceVtbl **real_service;
    uint32_t refs;                              // 原子增减
    IOHIDServiceEventCallback callback;
    void *target, *refcon;
    Config cfg;
    uint32_t cfg_gen;
    // 方向：rotation 是换算用的角度；agent_rotation 是代理发布的角度（WindowServer 方向读不到时才用）
    int rotation_token, rotation, agent_rotation;
    uint32_t rotation_gen, compared_gen;
    bool rotation_busy, rotation_seen;
    bool verifying;                             // 代理这次发布是转屏：等后台队列重读方向（最多 VERIFY_TIMEOUT）
    uint64_t busy_since, verify_since;
    // 屏幕键盘区域、窗口按钮框、自然滚动偏好（都是 notify_check 有变化才取状态）
    int region_token[REGION_COUNT], winbuttons_token, scrolldir_token;
    uint64_t region_state[REGION_COUNT], winbuttons_state, scrolldir_state;
    // 手势（只在 HID 队列上访问）
    int mode, buttons, primary;
    uint32_t primary_id;
    uint8_t primary_flags;
    bool palm_armed;
    bool drag_armed;                            // 单指已不动按住满 HoldToDragDelay（再移动即拖拽）
    bool edge_start;                            // 单指是从边缘握持带里落下的（移动时不滚动）
    bool last_snapped;                          // 上一次单击吸附到了窗口按钮（双击第二下跟着吸附）
    uint64_t winbuttons_down;                   // 手指落下时的窗口按钮框（轻点按落下时的布局吸附）
    double scroll_sign;                         // 本次手势的滚动方向（+1 / -1），落下时按偏好定
    uint64_t last_ts, t_down, t_two, t_moved, t_click;
    double max_gap;
    Contact contacts[MAX_CONTACTS];
    Spot down, pointer, last_click;             // pointer 是最近发出的指针位置（归一化），其余是屏幕像素
    Euro pointer_filter, centroid_filter;
    uint32_t set_signature;
    Spot centroid0, centroid_raw, centroid_out, tap_at;
    double spread0, angle0, vx, vy;
    bool two_moved;                             // TWO_PENDING 期间平移或两指相对移动超过过 TapSlop（不再算轻点）
    // 捏合
    Euro spread_filter;                         // 两指间距的 1€ 滤波（只用 x 分量）
    double spread_out;                          // 上一个缩放事件对应的（滤波后）间距
    bool zoom_on;                               // 已发 Began、还没发 Ended/Cancelled
    // 惯性
    dispatch_source_t momentum_timer;
    bool momentum_on, momentum_started;
    double mvx, mvy;
    uint64_t momentum_last;
} Proxy;

static os_log_t logger;
static mach_timebase_info_data_t timebase;
#define LOG(...) os_log(logger, __VA_ARGS__)
#define FROM_PLUGIN(self) ((Proxy *)(self))
#define FROM_SERVICE(self) ((Proxy *)((char *)(self) - offsetof(Proxy, service_vtbl)))
static ULONG release(void *self);

static double seconds(uint64_t t) { return (double)t * timebase.numer / timebase.denom / 1e9; }
static double elapsed(uint64_t from, uint64_t to) { return to > from ? seconds(to - from) : 0; }
static double clamp01(double v) { return fmin(fmax(v, 0), 1); }     // NaN → 0
static double dist(Spot a, Spot b) { return hypot(a.x - b.x, a.y - b.y); }

// ---- 配置：后台串行队列读文件，热路径只在空闲时比较代数、有变化才在锁里拷一份 ----
static os_unfair_lock config_lock = OS_UNFAIR_LOCK_INIT;
static Config config_shared;
static _Atomic uint32_t config_gen;            // 0 = 还没读过
static dispatch_queue_t config_queue;

static void config_defaults(Config *c) {
    for (size_t i = 0; i < sizeof NUMBER_KEYS / sizeof *NUMBER_KEYS; i++)
        *(double *)((char *)c + NUMBER_KEYS[i].offset) = NUMBER_KEYS[i].fallback;
    for (size_t i = 0; i < sizeof BOOL_KEYS / sizeof *BOOL_KEYS; i++)
        *(bool *)((char *)c + BOOL_KEYS[i].offset) = BOOL_KEYS[i].fallback;
}

static bool known_key(const char *name) {
    for (size_t i = 0; i < sizeof NUMBER_KEYS / sizeof *NUMBER_KEYS; i++)
        if (!strcmp(name, NUMBER_KEYS[i].key)) return true;
    for (size_t i = 0; i < sizeof BOOL_KEYS / sizeof *BOOL_KEYS; i++)
        if (!strcmp(name, BOOL_KEYS[i].key)) return true;
    return false;
}
static void warn_unknown(const void *key, const void *value, void *context) {
    (void)value, (void)context;
    char name[64] = "?";
    if (CFGetTypeID(key) == CFStringGetTypeID()) CFStringGetCString(key, name, sizeof name, kCFStringEncodingUTF8);
    if (!known_key(name)) LOG("触摸配置：未知键 %{public}s，忽略", name);
}

static CFDataRef config_read_file(void) {
    int fd = open(CONFIG_PATH, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        if (errno != ENOENT) LOG("触摸配置：打不开 %{public}s（errno %d），用默认值", CONFIG_PATH, errno);
        return NULL;
    }
    CFDataRef data = NULL;
    struct stat st;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & (S_IWGRP | S_IWOTH)) ||
        st.st_size <= 0 || st.st_size > CONFIG_MAX_BYTES) {
        LOG("触摸配置：文件须为 root 所有、组与其他用户不可写、1..%d 字节，忽略", CONFIG_MAX_BYTES);
    } else {
        size_t size = (size_t)st.st_size, got = 0;
        UInt8 *buffer = malloc(size);
        while (buffer && got < size) {
            ssize_t r = read(fd, buffer + got, size - got);
            if (r > 0) got += (size_t)r;
            else if (r < 0 && errno == EINTR) continue;
            else break;
        }
        if (buffer && got == size) data = CFDataCreate(NULL, buffer, (CFIndex)size);
        free(buffer);
    }
    close(fd);
    return data;
}

static void config_load(Config *c) {
    config_defaults(c);
    CFDataRef data = config_read_file();
    if (!data) return;
    CFPropertyListRef plist = CFPropertyListCreateWithData(NULL, data, kCFPropertyListImmutable, NULL, NULL);
    CFRelease(data);
    if (!plist || CFGetTypeID(plist) != CFDictionaryGetTypeID()) {
        LOG("触摸配置：不是字典型 plist，用默认值");
        if (plist) CFRelease(plist);
        return;
    }
    CFDictionaryRef dict = plist;
    CFDictionaryApplyFunction(dict, warn_unknown, NULL);
    for (size_t i = 0; i < sizeof NUMBER_KEYS / sizeof *NUMBER_KEYS; i++) {
        const NumberKey *k = &NUMBER_KEYS[i];
        CFStringRef key = CFStringCreateWithCString(NULL, k->key, kCFStringEncodingUTF8);
        CFTypeRef value = key ? CFDictionaryGetValue(dict, key) : NULL;
        double v = NAN;
        if (value && CFGetTypeID(value) == CFNumberGetTypeID()) CFNumberGetValue(value, kCFNumberDoubleType, &v);
        if (value && isfinite(v) && v >= k->min && v <= k->max) *(double *)((char *)c + k->offset) = v;
        else if (value) LOG("触摸配置：%{public}s 须为 %g..%g 的数，忽略", k->key, k->min, k->max);
        if (key) CFRelease(key);
    }
    for (size_t i = 0; i < sizeof BOOL_KEYS / sizeof *BOOL_KEYS; i++) {
        const BoolKey *k = &BOOL_KEYS[i];
        CFStringRef key = CFStringCreateWithCString(NULL, k->key, kCFStringEncodingUTF8);
        CFTypeRef value = key ? CFDictionaryGetValue(dict, key) : NULL;
        if (value && CFGetTypeID(value) == CFBooleanGetTypeID()) *(bool *)((char *)c + k->offset) = CFBooleanGetValue(value);
        else if (value) LOG("触摸配置：%{public}s 须为布尔值，忽略", k->key);
        if (key) CFRelease(key);
    }
    CFRelease(plist);
    LOG("触摸配置已载入：slop %.1fpt 长按 %.2fs 拖拽延时 %.2fs 单指滚动 %d 边缘 %.1fpt 手掌 %.1f 捏合 %d/%.1fpt/轴%.0f "
        "滚动 %.2f 反向 %d 惯性门限 %.0fpt/s 按钮吸附 %d/%.1fpt WindowServer 方向 %d 校准 x[%.3f,%.3f] y[%.3f,%.3f]",
        c->tap_slop, c->long_press, c->hold_delay, c->one_finger_scroll, c->edge_band, c->palm_radius, c->pinch_enabled,
        c->pinch_threshold, c->pinch_axis, c->scroll_speed, c->scroll_invert, c->momentum_min, c->window_snap,
        c->snap_radius, c->use_ws_orientation, c->cal_x0, c->cal_x1, c->cal_y0, c->cal_y1);
}

static void orient_config_changed(void);

static void config_reload(void *context) {
    (void)context;
    Config c;
    config_load(&c);
    os_unfair_lock_lock(&config_lock);
    config_shared = c;
    uint32_t gen = atomic_load_explicit(&config_gen, memory_order_relaxed) + 1;
    atomic_store_explicit(&config_gen, gen ? gen : 1, memory_order_release);
    os_unfair_lock_unlock(&config_lock);
    orient_config_changed();                    // UseWindowServerOrientation 改了要马上生效（方向队列按新值重读或停读）
}

static void config_init(void *context) {
    (void)context;
    dispatch_queue_attr_t attr = dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_UTILITY, 0);
    config_queue = dispatch_queue_create("com.refract.touch.config", attr);
    dispatch_sync_f(config_queue, NULL, config_reload);
    int token;
    if (notify_register_dispatch(CONFIG_NOTE, &token, config_queue, ^(int t) { (void)t; config_reload(NULL); }))
        LOG("触摸配置：注册 %{public}s 失败，改配置后要重启 WindowServer", CONFIG_NOTE);
}

// ---- 窗口按钮框的发布时刻（配置队列；HID 线程只读下面两个原子变量）----
// 吸附只用"已经稳定"的框：手指落下前框至少 WINBUTTONS_STABLE 没变过。刚切换前台应用、刚移动/缩放窗口时代理发布的
// 框可能还是上一个窗口或上一个位置（代理合并通知、AX 读数都有延迟），这时点按照原样送出，不吸附。
// HID 线程只在落下时看一眼，不知道值是什么时候变的，所以在这里登记 Darwin 通知、记下每次值变化的时刻（同值重发不算）。
// 先存时刻（relaxed）再存值（release）：读的一方 acquire 读到新值时一定也读到新时刻；读到旧值配新时刻只会判成"刚变过"，偏保守。
static _Atomic uint64_t winbuttons_seen_state, winbuttons_seen_at;
static uint64_t winbuttons_last;                // 这两个只在 config_queue 上
static bool winbuttons_known;
static int winbuttons_watch_token = -1;
static void winbuttons_record(int token, uint64_t at) {
    uint64_t state = 0;
    if (notify_get_state(token, &state) != NOTIFY_STATUS_OK) state = 0;
    if (winbuttons_known && state == winbuttons_last) return;   // 同值重发：不改时刻
    winbuttons_known = true, winbuttons_last = state;
    atomic_store_explicit(&winbuttons_seen_at, at, memory_order_relaxed);
    atomic_store_explicit(&winbuttons_seen_state, state, memory_order_release);
}
static void winbuttons_initial(void *context) {               // 插件启动前就发布了的框：当作早已稳定（时刻 0）
    (void)context;
    if (!winbuttons_known) winbuttons_record(winbuttons_watch_token, 0);   // 通知先到了就以通知的时刻为准
}
static void winbuttons_watch_init(void *context) {            // start 里调一次（config_init 之后）
    (void)context;
    if (notify_register_dispatch(WINBUTTONS_NOTE, &winbuttons_watch_token, config_queue, ^(int t) {
            winbuttons_record(t, mach_absolute_time());
        }) != NOTIFY_STATUS_OK) {
        winbuttons_watch_token = -1;
        LOG("注册 %{public}s 失败，轻点不吸附窗口按钮", WINBUTTONS_NOTE);
        return;
    }
    dispatch_async_f(config_queue, NULL, winbuttons_initial);
}

static void config_sync(Proxy *p) {
    if (atomic_load_explicit(&config_gen, memory_order_acquire) == p->cfg_gen) return;
    os_unfair_lock_lock(&config_lock);
    p->cfg = config_shared;
    p->cfg_gen = atomic_load_explicit(&config_gen, memory_order_relaxed);
    os_unfair_lock_unlock(&config_lock);
}

// ---- 方向 ----
// 面板坐标（竖屏，左上原点）→ 屏幕坐标。90：界面顶边在面板左边（上机点四角验证过）
static Spot orient(int rotation, Spot s) {
    switch (rotation) {
    case 90: return (Spot){1 - s.y, s.x};
    case 180: return (Spot){1 - s.x, 1 - s.y};
    case 270: return (Spot){s.y, 1 - s.x};
    default: return s;
    }
}
static Spot screen_size(int rotation) {
    return rotation == 90 || rotation == 270 ? (Spot){PANEL_H, PANEL_W} : (Spot){PANEL_W, PANEL_H};
}
// 读数 → 屏幕像素：校准在面板坐标里做（是数字化仪本身的性质，与方向无关），再转方向
static Spot to_screen(const Proxy *p, double x, double y) {
    const Config *c = &p->cfg;
    Spot s = {clamp01((x - c->cal_x0) / (c->cal_x1 - c->cal_x0)), clamp01((y - c->cal_y0) / (c->cal_y1 - c->cal_y0))};
    Spot n = orient(p->rotation, s), size = screen_size(p->rotation);
    return (Spot){n.x * size.x, n.y * size.y};
}
static double edge_distance(const Proxy *p, Spot s) {
    Spot size = screen_size(p->rotation);
    return fmin(fmin(s.x, size.x - s.x), fmin(s.y, size.y - s.y));
}

static int read_dt_rotation(void) {
    io_registry_entry_t chosen = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/chosen");
    CFTypeRef data = chosen ? IORegistryEntryCreateCFProperty(chosen, CFSTR("display-rotation"), NULL, 0) : NULL;
    uint32_t r = 0;
    if (data && CFGetTypeID(data) == CFDataGetTypeID() && CFDataGetLength(data) >= 4)
        CFDataGetBytes(data, CFRangeMake(0, 4), (UInt8 *)&r);
    if (data) CFRelease(data);
    if (chosen) IOObjectRelease(chosen);
    int rotation = r % 90 ? 0 : (int)((360 - r % 360) % 360);
    LOG("display-rotation %u → 触摸旋转 %d", r, rotation);
    return rotation;
}

// ---- WindowServer 的实际方向（后台串行队列；HID 线程只读下面两个原子变量）----
// 为什么能信：SkyLight 的 SLCADisplay::set_rotation_angle(angle)（21G115 反汇编）按 angle%360 取
// kCAWindowServerOrientation_Portrait/LandscapeLeft/PortraitUpsideDown/LandscapeRight（0/90/180/270），
// 先 objc_msgSend(+0x158 的 CAWindowServerDisplay, setOrientation:, 串) 再把 angle 存进 +0x490——合成、指针换算读的
// 就是 +0x490，所以 CA 的 orientation 与屏幕上的画面同步变。而客户端的 CGDisplayRotation 读的是会话里的显示状态记录，
// 上机见过新会话做"按用户显示偏好重配置"时报 R=0、画面实际仍是 R=90，一直错到下一次真正的重配置。
// R 与本插件的触摸旋转相同（开机：R=90 = landscapeLeft = 代理"对外 0" = DT display-rotation 270 = 触摸旋转 90）。
// 线程安全（本插件跑在 WindowServer 里：读错只是方向错，读崩了是整个图形会话崩）：
//   - 不会卡住 WindowServer：调用只在本插件自己的串行队列（utility）上，HID 事件队列从不等它，也从不持有 CA 或
//     SkyLight 的锁，没有锁环。
//   - +[CAWindowServer serverIfRunning]、-displays、-orientation 都没有文档说能在别的线程调。-orientation 只在 CA 显示
//     对象自己的锁里取一个整数、映射成常量串；风险主要在 -displays：它可能直接交出 CA 内部的可变数组，显示器增删
//     （WindowServer 启动、重配置、唤醒）时别的线程正在改它。所以：
//     a) 只在"安静期"枚举 displays：代理没置"转屏中"，且距本插件启动、距上一次看到代理发布都已超过 ORIENT_QUIET
//        （代理在重配置开始/结束、唤醒、转屏时都会发布；WindowServer 里不能注册 CG 的重配置回调，只能借代理的发布）。
//        枚举时先 -copy 出不可变副本（副本持有其中每个显示对象）再遍历，不在 CA 的数组上直接迭代。
//     b) 枚举到的显示对象 retain 住缓存起来；非安静期（转屏中、刚发布过）只对这个对象调 -orientation，完全不碰
//        displays。转屏时 SkyLight 改的就是这个对象（SLCADisplay +0x158）的方向，所以转屏中照样读得到新角度，
//        refract-rotate 收尾时读到的 .actual 不会落后；对象就算已从 CA 的列表里拿掉，也因为 retain 着不会被释放。
//     c) 安静期一到再枚举一次刷新缓存（显示对象被换掉时跟上）。非安静期又没有缓存（刚启动）时这次不读，
//        HID 线程这时用代理发布的角度。
//   - 没有改成 dispatch_async 到主队列：放到主线程上读才和 SkyLight 写方向的线程串行，但没有核实过 WindowServer 的
//     主线程是否总在会排空主队列的 run loop 模式里（重配置期间可能跑在私有模式里）；主队列不被处理时方向就一直
//     读不到，HID 线程也分不清"慢"和"永远不来"。异步投递本身不会死锁，但换来的是另一种不确定，所以不做。
//   - 怀疑 WindowServer 崩溃与此有关时：plist 里 UseWindowServerOrientation = NO，再 notifyutil -p com.refract.touch.config，
//     本队列随即释放缓存、不再调用任何 CA 方法，发布"读不到"（refract-rotate 退回 CGDisplayRotation），触摸改用
//     代理发布的角度，不用重编。
// 读不到（类/方法不在、没有显示器、串不认识）时 ca_rotation = -1，HID 线程退回用代理发布的角度。
#define ORIENT_QUIET 1.0        // 秒：插件启动、代理每次发布（含"转屏中"）之后这么久之内不枚举 CA 的 displays
enum { CA_SKIPPED = -2 };       // ca_read_rotation：非安静期又没有缓存的显示对象，这次不读
static dispatch_queue_t orient_queue;
static dispatch_source_t orient_timer;
static int orient_note_token = -1, actual_token = -1;
static _Atomic int ca_rotation = -1;            // WindowServer 实际方向 R；-1 = 读不到（或 UseWindowServerOrientation = NO）
static _Atomic uint32_t ca_checked_gen;         // 最近一次重读前看到的代理代数（HID 线程据此等"按这次发布重读过"）
static _Atomic bool ca_checked_any;             // 至少重读过一次（代数 0 也算数）
static _Atomic bool orient_ready;               // orient_init 做完了（配置队列据此决定要不要通知方向队列）
// 以下只在 orient_queue 上
static uint32_t actual_seq;
static bool ca_fail_logged, orient_busy_polling, orient_was_busy, orient_published, orient_disabled;
static uint64_t orient_busy_since, orient_quiet_since, orient_last_state;
static uint32_t orient_busy_gen;
static void *ca_display;                        // retain 着的 CAWindowServerDisplay（见上 b）
static struct {
    void *(*msg)(void *, void *);               // objc_msgSend，按 id (*)(id, SEL) 调
    void *(*get_class)(const char *);
    void *(*sel)(const char *);
    void *(*pool_push)(void);
    void (*pool_pop)(void *);
    void *server_class, *sel_server, *sel_displays, *sel_copy, *sel_orientation;
} objc;

static bool objc_ready(void) {                  // 只在 orient_queue 上调；WindowServer 早已载入 libobjc 与 QuartzCore
    if (objc.sel_orientation) return true;
    objc.msg = (void *(*)(void *, void *))dlsym(RTLD_DEFAULT, "objc_msgSend");
    objc.get_class = (void *(*)(const char *))dlsym(RTLD_DEFAULT, "objc_getClass");
    objc.sel = (void *(*)(const char *))dlsym(RTLD_DEFAULT, "sel_registerName");
    objc.pool_push = (void *(*)(void))dlsym(RTLD_DEFAULT, "objc_autoreleasePoolPush");
    objc.pool_pop = (void (*)(void *))dlsym(RTLD_DEFAULT, "objc_autoreleasePoolPop");
    if (!objc.msg || !objc.get_class || !objc.sel || !objc.pool_push || !objc.pool_pop) return false;
    objc.server_class = objc.get_class("CAWindowServer");
    if (!objc.server_class) return false;
    objc.sel_server = objc.sel("serverIfRunning");
    objc.sel_displays = objc.sel("displays");
    objc.sel_copy = objc.sel("copy");
    objc.sel_orientation = objc.sel("orientation");     // 最后设：它非空表示全部就绪
    return true;
}

static int orientation_to_r(CFTypeRef s) {
    static const struct { CFStringRef name; int r; } TABLE[] = {
        {CFSTR("portrait"), 0}, {CFSTR("landscapeLeft"), 90}, {CFSTR("portraitUpsideDown"), 180},
        {CFSTR("landscapeRight"), 270},
    };
    if (!s || CFGetTypeID(s) != CFStringGetTypeID()) return -1;
    for (size_t i = 0; i < sizeof TABLE / sizeof *TABLE; i++)
        if (CFEqual(s, TABLE[i].name)) return TABLE[i].r;
    return -1;
}

static void orient_drop_display(void) {
    if (ca_display) CFRelease(ca_display);      // ObjC 对象也能用 CFRelease（等同 -release）
    ca_display = NULL;
}

// enumerate：安静期，枚举 displays 的副本并刷新缓存；否则只读缓存的显示对象，没有缓存就不读（CA_SKIPPED）
static int ca_read_rotation(bool enumerate) {
    if (!enumerate && !ca_display) return CA_SKIPPED;
    if (!objc_ready()) return -1;
    int r = -1;
    void *pool = objc.pool_push();
    if (enumerate) {
        void *server = objc.msg(objc.server_class, objc.sel_server);
        void *live = server ? objc.msg(server, objc.sel_displays) : NULL;
        // -copy 返回 +1 的不可变副本（原本就不可变时是 retain 过的同一个数组）；NSArray 与 CFArray 互通
        CFArrayRef displays = live ? (CFArrayRef)objc.msg(live, objc.sel_copy) : NULL;
        void *found = NULL;
        for (CFIndex i = 0, n = displays ? CFArrayGetCount(displays) : 0; i < n && !found; i++) {
            void *display = (void *)CFArrayGetValueAtIndex(displays, i);
            if (display && (r = orientation_to_r(objc.msg(display, objc.sel_orientation))) >= 0) found = display;
        }
        if (found != ca_display) {
            if (found) CFRetain(found);         // 先 retain 新的再放旧的
            orient_drop_display();
            ca_display = found;
        }
        if (displays) CFRelease(displays);
    } else {
        r = orientation_to_r(objc.msg(ca_display, objc.sel_orientation));
    }
    objc.pool_pop(pool);
    return r;
}

static void orient_publish(int r) {             // 给 refract-rotate：它的 CGDisplayRotation 在会话切换时会读错
    if (actual_token < 0) return;
    uint64_t state = r < 0 ? 0 : (uint64_t)++actual_seq << 32 | ACTUAL_VALID | (uint64_t)r;
    if (notify_set_state(actual_token, state) != NOTIFY_STATUS_OK || notify_post(ACTUAL_NOTE) != NOTIFY_STATUS_OK)
        LOG("发布 %{public}s 失败", ACTUAL_NOTE);
}

static bool ws_orientation_enabled(void) {      // 配置队列写、这里读，同 config_sync 用配置锁
    os_unfair_lock_lock(&config_lock);
    bool on = config_shared.use_ws_orientation;
    os_unfair_lock_unlock(&config_lock);
    return on;
}

// 在 orient_queue 上：先记下代理的代数，再读 WindowServer 的方向（这样记下的代数不会比读到的方向新）
static void orient_refresh(void *context) {
    (void)context;
    uint64_t state = 0, now = mach_absolute_time();
    uint32_t gen = 0;
    bool busy = false;
    if (orient_note_token >= 0 && notify_get_state(orient_note_token, &state) == NOTIFY_STATUS_OK && (state & ROTATION_VALID))
        gen = (uint32_t)(state >> 32), busy = state & ROTATION_BUSY;
    if (state != orient_last_state) orient_last_state = state, orient_quiet_since = now;   // 代理发布了（状态里带代数）
    bool enabled = ws_orientation_enabled();
    bool quiet = !busy && elapsed(orient_quiet_since, now) >= ORIENT_QUIET;
    int r = -1;
    if (enabled) r = ca_read_rotation(quiet);
    else orient_drop_display();                 // 关掉了：不再调用任何 CA 方法
    if (r != CA_SKIPPED) {
        int old = atomic_exchange_explicit(&ca_rotation, r, memory_order_relaxed);
        bool toggled = orient_disabled == enabled;      // UseWindowServerOrientation 刚改过
        if (r != old || !orient_published || toggled) {
            if (!enabled) LOG("UseWindowServerOrientation = NO：不读 WindowServer 的屏幕方向，触摸方向用 refract-rotate 发布的角度");
            else if (r >= 0) LOG("WindowServer 屏幕方向 R=%d", r);
            else if (!ca_fail_logged) LOG("读不到 WindowServer 的屏幕方向（CAWindowServerDisplay），触摸方向退回用 refract-rotate 发布的角度");
            if (enabled && r < 0) ca_fail_logged = true;
            orient_publish(r);
            orient_published = true;
        }
        orient_disabled = !enabled;
    }
    // 跳过（CA_SKIPPED）时 ca_rotation 本来就是 -1（没有缓存 = 没读到过、上次枚举没找到、或刚关掉），照样算"重读过"：
    // HID 线程这时用的就是代理刚发布的角度
    atomic_store_explicit(&ca_checked_gen, gen, memory_order_release);
    atomic_store_explicit(&ca_checked_any, true, memory_order_release);
    // 代理"转屏中"时快速重读，让新角度在代理收尾（重配置结束 + 0.25 秒）之前就发布出去；平时慢速兜底
    // 计时起点：未转屏 → 转屏中，或转屏中代数变了（同触摸那边的超时规则）；同一次转屏中卡住不会一直快速轮询
    if (busy && (!orient_was_busy || gen != orient_busy_gen)) orient_busy_since = now, orient_busy_gen = gen;
    orient_was_busy = busy;
    orient_busy_polling = busy && elapsed(orient_busy_since, now) < ORIENT_POLL_BUSY_MAX;
    double next = orient_busy_polling ? ORIENT_POLL_BUSY : ORIENT_POLL_IDLE;
    uint64_t leeway = orient_busy_polling ? NSEC_PER_SEC / 50 : 2 * NSEC_PER_SEC;
    if (enabled && !busy && !quiet) {           // 安静期一到就枚举一次（刷新缓存；刚启动时第一次读到方向）
        next = fmin(next, ORIENT_QUIET - elapsed(orient_quiet_since, now) + 0.05);
        leeway = NSEC_PER_SEC / 20;
    }
    dispatch_source_set_timer(orient_timer, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(next * NSEC_PER_SEC)),
                              (uint64_t)(next * NSEC_PER_SEC), leeway);
}

static void orient_config_changed(void) {       // 配置队列上调（config_reload）
    if (atomic_load_explicit(&orient_ready, memory_order_acquire)) dispatch_async_f(orient_queue, NULL, orient_refresh);
}

static void orient_init(void *context) {
    (void)context;
    orient_queue = dispatch_queue_create("com.refract.touch.orientation",
                                         dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_UTILITY, 0));
    orient_quiet_since = mach_absolute_time();  // 插件随 WindowServer 启动时显示器可能还在建：先不枚举
    if (notify_register_check(ACTUAL_NOTE, &actual_token) != NOTIFY_STATUS_OK) actual_token = -1;
    orient_timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, orient_queue);
    dispatch_source_set_event_handler_f(orient_timer, orient_refresh);
    dispatch_source_set_timer(orient_timer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
    dispatch_resume(orient_timer);
    if (notify_register_dispatch(ROTATION_NOTE, &orient_note_token, orient_queue, ^(int t) {
            (void)t;
            orient_refresh(NULL);
        }) != NOTIFY_STATUS_OK) {
        orient_note_token = -1;
        LOG("注册 %{public}s 失败（方向核对只靠定时重读）", ROTATION_NOTE);
    }
    dispatch_async_f(orient_queue, NULL, orient_refresh);
    atomic_store_explicit(&orient_ready, true, memory_order_release);
}

// 每帧调用：notify_check 只读共享内存，状态变了才 notify_get_state。返回 ROTATION_SUSPENDED 时本帧不处理触摸。
// 代理的发布只有角度变了或带"转屏中"时才算转屏（结束进行中的手势、等后台队列重读方向）；同角度、不带"转屏中"
// 的重发（代理启动/重启、兜底核对、会话切到前台、唤醒后重配置收尾时角度没变）不打断拖拽和滚动，也不丢触摸。
static int rotation_sync(Proxy *p, uint64_t now) {
    int changed = 0, result = ROTATION_STABLE;
    bool use_ws = p->cfg.use_ws_orientation;
    if (p->rotation_token >= 0 && notify_check(p->rotation_token, &changed) == NOTIFY_STATUS_OK && changed) {
        uint64_t state = 0;
        if (notify_get_state(p->rotation_token, &state) == NOTIFY_STATUS_OK && (state & ROTATION_VALID)) {
            int angle = (int)(state & 0x1FF);
            if (angle < 360 && angle % 90 == 0) {
                uint32_t gen = (uint32_t)(state >> 32);
                bool busy = state & ROTATION_BUSY;
                int agent = (360 - angle) % 360;
                bool fresh = gen != p->rotation_gen || !p->rotation_seen;
                if (fresh && (busy || !p->rotation_seen || agent != p->agent_rotation))
                    result = ROTATION_CHANGED, p->verify_since = now, p->verifying = true;
                // 新一次"转屏中"（含连续两次转屏时代数变了而转屏中标志一直没清）都重新计时，超时兜底只针对同一次
                if (busy && (!p->rotation_busy || gen != p->rotation_gen)) p->busy_since = now;
                p->agent_rotation = agent, p->rotation_gen = gen, p->rotation_busy = busy;
                p->rotation_seen = true;
            }
        }
    }
    // 转屏了：等后台队列按最新这次发布重读 WindowServer 的方向（通常几毫秒），最多 VERIFY_TIMEOUT；不用 WindowServer 方向时不等。
    // 先 acquire 读代数再读方向：后台队列先写方向再 release 写代数，读到这次的代数就一定读到这次（或更新）的方向
    bool checked = atomic_load_explicit(&ca_checked_any, memory_order_acquire) &&
                   atomic_load_explicit(&ca_checked_gen, memory_order_acquire) == p->rotation_gen;
    if (p->verifying && (checked || !use_ws || elapsed(p->verify_since, now) >= VERIFY_TIMEOUT)) p->verifying = false;
    if (result == ROTATION_CHANGED) p->t_click = 0, p->last_snapped = false;   // 双击吸附的上次位置属于旧方向
    if (p->verifying) return ROTATION_SUSPENDED;
    int ca = use_ws ? atomic_load_explicit(&ca_rotation, memory_order_relaxed) : -1;
    if (checked && ca >= 0 && p->rotation_seen && !p->rotation_busy && p->compared_gen != p->rotation_gen) {
        p->compared_gen = p->rotation_gen;      // 每次发布只比一次
        if (ca != p->agent_rotation)
            LOG("refract-rotate 发布 R=%d（代数 %u），WindowServer 实际 R=%d：以 WindowServer 为准", p->agent_rotation,
                p->rotation_gen, ca);
    }
    int r = ca >= 0 ? ca : p->rotation_seen ? p->agent_rotation : p->rotation;
    if (r != p->rotation) {
        LOG("触摸旋转 %d → %d（%{public}s，代理 R=%d，代数 %u）", p->rotation, r, ca >= 0 ? "WindowServer" : "代理",
            p->rotation_seen ? p->agent_rotation : -1, p->rotation_gen);
        p->rotation = r;
        result = ROTATION_CHANGED;
        p->t_click = 0, p->last_snapped = false;
    }
    if (p->rotation_busy && elapsed(p->busy_since, now) < BUSY_TIMEOUT) return ROTATION_SUSPENDED;
    return result;
}

// ---- 屏幕键盘区域 ----
// 屏幕像素（当前方向）落在 refract-osk 发布的某个区域里？只在手指落下时调。区域由键盘在布局变化（显示/收起、
// 拖动、转屏后重新布局、锁屏）后重发；转屏中它先清成 0，本插件这时本来也丢弃触摸
// 共享内存里有变化才取一次状态，存进 *cache（取不到当 0）。窗口按钮框、自然滚动偏好也这样读
static uint64_t poll_state(int token, uint64_t *cache) {
    int changed = 0;
    if (token >= 0 && notify_check(token, &changed) == NOTIFY_STATUS_OK && changed) {
        uint64_t state = 0;
        *cache = notify_get_state(token, &state) == NOTIFY_STATUS_OK ? state : 0;
    }
    return *cache;
}
typedef struct { double x, y, w, h; } NormRect;     // 主屏归一化坐标
static NormRect unpack_rect(uint64_t r) {
    return (NormRect){(double)(r >> 48) / 65535, (double)((r >> 32) & 0xFFFF) / 65535, (double)((r >> 16) & 0xFFFF) / 65535,
                  (double)(r & 0xFFFF) / 65535};
}
static bool in_osk_region(Proxy *p, Spot px) {
    Spot size = screen_size(p->rotation);
    double nx = px.x / size.x, ny = px.y / size.y;
    for (int i = 0; i < REGION_COUNT; i++) {
        uint64_t r = poll_state(p->region_token[i], &p->region_state[i]);
        if (!r) continue;
        NormRect b = unpack_rect(r);
        if (nx >= b.x && nx <= b.x + b.w && ny >= b.y && ny <= b.y + b.h) return true;
    }
    return false;
}

// ---- 窗口按钮吸附 ----
// 手指落下时取按钮框：框在落下前已稳定 WINBUTTONS_STABLE 以上才用，否则当作没有框（这次不吸附）。
// 后台队列还没处理到最新这次变化（HID 这边读到的值与它记下的不同）也算刚变过
static uint64_t stable_winbuttons(Proxy *p, uint64_t ts) {
    uint64_t box = poll_state(p->winbuttons_token, &p->winbuttons_state);
    if (!box || !p->cfg.window_snap) return 0;
    uint64_t seen = atomic_load_explicit(&winbuttons_seen_state, memory_order_acquire);
    uint64_t at = atomic_load_explicit(&winbuttons_seen_at, memory_order_relaxed);
    if (box == seen && elapsed(at, ts) >= WINBUTTONS_STABLE) return box;   // 时刻晚于落下时 elapsed 为 0，也不吸附
    if (p->cfg.debug) LOG("窗口按钮框刚变过（%.0f ms 前），这次轻点不吸附", box == seen ? elapsed(at, ts) * 1000 : 0.0);
    return 0;
}

// px（屏幕像素，当前方向）离落下时记下的按钮框不超过 SnapRadius（按 PX_PER_PT 换成像素）时，把它改到最近那个按钮的
// 中心：框是三个等距按钮（关闭、最小化、缩放，从左到右）的外接框，等分三列取列中心，竖直取框中心。
// 距离量到框的边（框内为 0，框外是到最近边/角的欧氏距离），即只在"框向四周各外扩 SnapRadius、四角为圆角"的范围里
// 吸附：落在框下方超过 SnapRadius（工具栏、标签页、正文）的点按都不吸附，竖直方向不会因为落在按钮那一列就被吸上去
static bool snap_to_window_buttons(const Proxy *p, Spot px, Spot *out) {
    const Config *c = &p->cfg;
    if (!c->window_snap || !p->winbuttons_down) return false;
    NormRect b = unpack_rect(p->winbuttons_down);
    if (b.w <= 0 || b.h <= 0) return false;
    Spot size = screen_size(p->rotation);
    double left = b.x * size.x, top = b.y * size.y, w = b.w * size.x, h = b.h * size.y;
    double dx = fmax(fmax(left - px.x, 0), px.x - (left + w)), dy = fmax(fmax(top - px.y, 0), px.y - (top + h));
    if (hypot(dx, dy) > c->snap_radius * PX_PER_PT) return false;
    double column = floor((px.x - left) / (w / 3));
    column = fmin(fmax(column, 0), 2);
    *out = (Spot){left + (column + 0.5) * w / 3, top + h / 2};
    return true;
}

// 本次手势的滚动方向：默认内容跟着手指走（自然滚动开着时 WindowServer 的处理就是这样，旧版上机验证过）；
// refract-rotate 报告控制台用户关了"自然滚动"时 WindowServer 会把方向反过来，这里先反一次抵消；ScrollInvert 再反一次
static double scroll_sign(Proxy *p) {
    bool flip = poll_state(p->scrolldir_token, &p->scrolldir_state) == SCROLLDIR_TRADITIONAL;
    return flip != p->cfg.scroll_invert ? 1 : -1;   // 上机实测：不取反时方向与手指相反，基准方向取 -1
}

// ---- 输出 ----
static void emit(Proxy *p, IOHIDEventRef e) {
    if (p->callback) p->callback(p->target, p->refcon, &p->service_vtbl, e, 0);
    CFRelease(e);
}

// 同内核 IOHIDEvent::absolutePointerEvent：绝对指针 + 每个变化的按键附一个 Button 子事件（翻译器靠它出按下/抬起）
static void pointer_norm(Proxy *p, uint64_t ts, Spot at, int buttons) {
    IOHIDEventRef e = hid.create(NULL, TYPE_POINTER, ts, OPTION_ABSOLUTE);
    if (!e) return;
    at = (Spot){clamp01(at.x), clamp01(at.y)};
    hid.set_float(e, POINTER_X, at.x);
    hid.set_float(e, POINTER_Y, at.y);
    hid.set_integer(e, POINTER_BUTTONS, buttons);
    for (int i = 0, delta = buttons ^ p->buttons; delta; i++, delta >>= 1) {
        if (!(delta & 1)) continue;
        int down = (buttons >> i) & 1;
        IOHIDEventRef b = hid.create(NULL, TYPE_BUTTON, ts, OPTION_ABSOLUTE);
        if (!b) continue;
        hid.set_integer(b, BUTTON_MASK, buttons);
        hid.set_integer(b, BUTTON_NUMBER, i + 1);
        hid.set_integer(b, BUTTON_STATE, down);
        hid.set_float(b, BUTTON_PRESSURE, down);
        hid.set_integer(b, BUTTON_CLICKS, 1);
        hid.append(e, b, 0);
        CFRelease(b);
    }
    p->buttons = buttons, p->pointer = at;
    emit(p, e);
}
static void pointer(Proxy *p, uint64_t ts, Spot px, int buttons) {
    Spot size = screen_size(p->rotation);
    pointer_norm(p, ts, (Spot){px.x / size.x, px.y / size.y}, buttons);
}
static void click(Proxy *p, uint64_t ts, Spot px, int button) {      // button：1 左，2 右
    pointer(p, ts, px, 1 << (button - 1));
    pointer(p, ts, px, 0);
}

// 连续（触控板式）滚动：dx/dy 是内容该移动的 pt（调用方已按 ScrollSpeed 换算，手指上移为负 = 内容上移），
// 这里只乘本次手势的方向。IsPixels = 1 + 阶段/惯性标志 = 精确滚动；加 EVENT_NO_ACCELERATION，
// 否则 IOHIDPointerScrollFilter 会按鼠标滚轮加速表给每帧几十 pt 的增量再放大（上机"一下就滚到底"）
static void scroll(Proxy *p, uint64_t ts, double dx, double dy, uint16_t phase, uint8_t momentum) {
    IOHIDEventRef e = hid.create(NULL, TYPE_SCROLL, ts, 0);
    if (!e) return;
    hid.set_float(e, SCROLL_X, dx * p->scroll_sign);
    hid.set_float(e, SCROLL_Y, dy * p->scroll_sign);
    hid.set_integer(e, SCROLL_PIXELS, 1);
    if (hid.get_flags && hid.set_flags) hid.set_flags(e, hid.get_flags(e) | EVENT_NO_ACCELERATION);   // 取不到时载入时已记过日志
    if (phase && hid.set_phase) hid.set_phase(e, phase);
    if (momentum && set_scroll_momentum) set_scroll_momentum(e, momentum);
    emit(p, e);
}

// 触控板缩放手势：发 kIOHIDEventTypeScale（7），带阶段，值 = 本事件相对上一事件的放大比例 - 1（NSEvent.magnification
// 的含义：应用按 scale *= 1 + magnification 累乘）。焦点就是指针位置（Mac 上缩放围绕光标），捏合开始时指针移到两指中点。
// 选型与依据（21G115 静态分析，未上机）：
//   1. Mac 触控板的手势识别在用户态的 MultitouchHID 插件里（就是本插件代理的那个），它直接出 IOHIDEvent 手势事件，
//      WindowServer 收到后转成 CGS 手势事件（kCGSEventGesture = 29），不经过 NX 翻译器。
//   2. 21G115 的 IOKit 不导出 IOHIDEventCreateZoomEvent（上机 dlsym 失败，导出表里也没有）。MultitouchHID 导入的是
//      IOHIDEventCreateScaleEvent/RotationEvent/TranslationEvent；它的 MTAppendZoomRotateTranslateEvent 发捏合缩放：
//      IOHIDEventCreateScaleEvent(alloc, ts, 0, 0, (float)缩放量 / 500, 0)，再 IOHIDEventSetPhase（1/2/4/8）。
//      所以 macOS 12 触控板的缩放就是 Scale 事件，量在 z 轴（PinchAxis 默认 2 即 z，可以不重编改轴）。
//   3. 原生触控板把这个 Scale 事件挂在它的 digitizer 集合事件下面；本插件单独发（服务声明为鼠标，挂进 digitizer
//      集合会被当成触摸）。WindowServer 不认单独的 Scale 事件时，这条路就不通，需要上机看 Safari/预览有没有反应。
// 构造用 dlsym 取到的 IOHIDEventCreateScaleEvent；取不到时启动记一行日志，捏合只识别不发事件。
static void zoom(Proxy *p, uint64_t ts, double magnification, uint16_t phase) {
    double axis[3] = {0, 0, 0};
    axis[(int)lround(p->cfg.pinch_axis)] = fmin(fmax(magnification, PINCH_STEP_MIN), PINCH_STEP_MAX);   // 已校验 0..2
    IOHIDEventRef e = create_scale_event(NULL, ts, axis[0], axis[1], axis[2], 0);
    if (!e) return;
    hid.set_phase(e, phase);                    // pinch_begin 已保证 set_phase 取到了才开缩放
    emit(p, e);
}

// ---- 1€ 滤波（Casiez 2012）：截止频率 = 最低截止 + β·速度，慢时强平滑去抖，快时几乎直通 ----
static void euro_reset(Euro *f, Spot at, uint64_t t) { *f = (Euro){true, t, at, {0, 0}}; }
static double euro_alpha(double cutoff, double dt) { return 1 / (1 + 1 / (2 * M_PI * cutoff * dt)); }
static Spot euro_step(Euro *f, Spot v, uint64_t t, const Config *c) {
    double dt = f->ready ? elapsed(f->t, t) : 0;
    if (!f->ready || !c->smoothing || dt > FILTER_RESET_GAP) {
        euro_reset(f, v, t);
        return v;
    }
    if (dt <= 0) return f->x;
    double ad = euro_alpha(EURO_DCUTOFF, dt);
    f->dx.x += ad * ((v.x - f->x.x) / dt - f->dx.x);
    f->dx.y += ad * ((v.y - f->x.y) / dt - f->dx.y);
    double a = euro_alpha(c->smooth_min_cutoff + c->smooth_beta * hypot(f->dx.x, f->dx.y), dt);
    f->x.x += a * (v.x - f->x.x);
    f->x.y += a * (v.y - f->x.y);
    f->t = t;
    return f->x;
}

// ---- 惯性：抬手后按指数衰减滑行，定时器只在滑行期间运行，在 HID 队列上触发 ----
static void momentum_stop(Proxy *p) {
    if (!p->momentum_on) return;
    p->momentum_on = false;
    if (p->momentum_timer) dispatch_source_set_timer(p->momentum_timer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
    if (p->momentum_started) scroll(p, mach_absolute_time(), 0, 0, 0, MOMENTUM_END);   // 惯性事件用的是当前时间，结束也用
}
static void momentum_start(Proxy *p) {
    double speed = hypot(p->vx, p->vy), scale = speed > MOMENTUM_MAX ? MOMENTUM_MAX / speed : 1;
    p->mvx = p->vx * scale, p->mvy = p->vy * scale;
    p->momentum_on = true, p->momentum_started = false, p->momentum_last = mach_absolute_time();
    dispatch_source_set_timer(p->momentum_timer, dispatch_time(DISPATCH_TIME_NOW, (int64_t)MOMENTUM_PERIOD_NS),
                              MOMENTUM_PERIOD_NS, MOMENTUM_PERIOD_NS / 8);
}
static void momentum_tick(void *context) {
    Proxy *p = context;
    if (!p->momentum_on) return;
    uint64_t now = mach_absolute_time();
    if (rotation_sync(p, now) != ROTATION_STABLE) { momentum_stop(p); return; }
    double dt = fmin(elapsed(p->momentum_last, now), 0.1);   // 按实际经过的时间积分，定时器晚到也走同样距离
    p->momentum_last = now;
    if (dt <= 0) return;
    double per_second = log(p->cfg.momentum_decay) * 1000, keep = exp(per_second * dt);
    double travel = (keep - 1) / per_second;                  // ∫₀^dt e^(kt) dt
    double dx = p->mvx * travel, dy = p->mvy * travel;
    p->mvx *= keep, p->mvy *= keep;
    if (hypot(p->mvx, p->mvy) < MOMENTUM_STOP) { momentum_stop(p); return; }
    scroll(p, now, dx, dy, 0, p->momentum_started ? MOMENTUM_CONTINUE : MOMENTUM_START);
    p->momentum_started = true;
}
static void momentum_cancelled(void *context) { release(context); }     // 定时器持有的引用
static void momentum_teardown(Proxy *p) {
    if (!p->momentum_timer) return;
    p->momentum_on = false;
    dispatch_source_cancel(p->momentum_timer);                // 取消回调里释放引用：在途的 tick 跑完前 Proxy 不会被释放
    dispatch_release(p->momentum_timer);
    p->momentum_timer = NULL;
}

// ---- 触点跟踪（固定数组，无分配）----
static int find_contact(const Proxy *p, uint32_t id) {
    for (int k = 0; k < MAX_CONTACTS; k++)
        if (p->contacts[k].used && p->contacts[k].id == id) return k;
    return -1;
}
static int free_slot(const Proxy *p) {
    for (int k = 0; k < MAX_CONTACTS; k++)
        if (!p->contacts[k].used) return k;
    return -1;
}

static void update_contacts(Proxy *p, CFArrayRef children, uint64_t ts) {
    const Config *c = &p->cfg;
    double slop = c->tap_slop * PX_PER_PT;
    bool seen[MAX_CONTACTS] = {false};
    for (CFIndex i = 0, n = children ? CFArrayGetCount(children) : 0; i < n; i++) {
        IOHIDEventRef finger = (IOHIDEventRef)CFArrayGetValueAtIndex(children, i);
        if (!finger || hid.get_type(finger) != TYPE_DIGITIZER || !hid.get_integer(finger, DIGITIZER_TOUCH))
            continue;                                   // 抬起的手指（Touch=0）当作已不在屏上
        uint32_t id = (uint32_t)hid.get_integer(finger, DIGITIZER_INDEX);
        int k = find_contact(p, id);
        if (k >= 0 && seen[k]) {                        // 同一帧编号重复（字段不可靠）：按帧内序号另起编号
            id = 0x80000000u | (uint32_t)i;
            k = find_contact(p, id);
        }
        Spot at = to_screen(p, hid.get_float(finger, DIGITIZER_X), hid.get_float(finger, DIGITIZER_Y));
        if (k < 0) {
            if ((k = free_slot(p)) < 0) continue;
            Contact *t = &p->contacts[k];
            *t = (Contact){.used = true, .id = id, .t0 = ts, .start = at, .pos = at, .edge0 = edge_distance(p, at),
                           .identity = hid.get_integer(finger, DIGITIZER_IDENTITY)};
            // 屏幕键盘区域里落下的不算握持：键盘横跨整个底边，q/a/shift、删除、右方向键和空格行都在握持带里，
            // 算成握持就进不了按住模式（不能连发、不高亮），单独按住 LongPress 以上抬起还什么都不出。
            // 只在握持带内才查区域（短路），区域外的握持规则不变
            if (t->edge0 < c->edge_band * PX_PER_PT && !in_osk_region(p, at)) t->flags |= CONTACT_EDGE;
        }
        Contact *t = &p->contacts[k];
        seen[k] = true;
        t->pos = at;
        double radius = hid.get_float(finger, DIGITIZER_MAJOR_RADIUS);
        if (isfinite(radius) && radius > t->radius) t->radius = radius;
        if (hid.get_integer(finger, DIGITIZER_EVENT_MASK) & DIGITIZER_MASK_CANCEL) t->flags |= CONTACT_CANCELLED;
        // 手掌：MajorRadius 的单位没有文档，先见到过明显小于门限的手指读数才启用，单位不对时不会误杀所有触摸
        if (c->palm_radius > 0 && isfinite(radius) && radius > 0) {
            if (radius < c->palm_radius * 0.6) p->palm_armed = true;
            else if (p->palm_armed && radius >= c->palm_radius) t->flags |= CONTACT_PALM;
        }
        if ((t->flags & CONTACT_EDGE) && edge_distance(p, at) - t->edge0 > slop) t->flags &= ~CONTACT_EDGE;   // 往里移了
    }
    for (int k = 0; k < MAX_CONTACTS; k++) {
        Contact *t = &p->contacts[k];
        if (!t->used || seen[k]) continue;
        if (c->debug)
            LOG("触点 %u：%.0f ms，位移 %.1f px，起点距边 %.1f px，MajorRadius %.2f，identity %ld，标志 %#x",
                t->id, elapsed(t->t0, ts) * 1000, dist(t->start, t->pos), t->edge0, t->radius, (long)t->identity, t->flags);
        t->used = false;
    }
}

// 参与手势的触点（按落下先后排序）：去掉手掌、固件取消、已退役的；多于一个时再去掉边缘握持的
static int valid_contacts(const Proxy *p, int *out) {
    int n = 0, edge = 0;
    for (int k = 0; k < MAX_CONTACTS; k++) {
        const Contact *t = &p->contacts[k];
        if (!t->used || (t->flags & (CONTACT_PALM | CONTACT_CANCELLED | CONTACT_RETIRED))) continue;
        out[n++] = k;
        edge += (t->flags & CONTACT_EDGE) != 0;
    }
    if (n >= 2 && edge && edge < n) {
        int m = 0;
        for (int i = 0; i < n; i++)
            if (!(p->contacts[out[i]].flags & CONTACT_EDGE)) out[m++] = out[i];
        n = m;
    }
    for (int i = 1; i < n; i++)
        for (int j = i; j > 0 && p->contacts[out[j]].t0 < p->contacts[out[j - 1]].t0; j--) {
            int x = out[j];
            out[j] = out[j - 1], out[j - 1] = x;
        }
    return n;
}
static bool in_set(const int *v, int n, int k) {
    for (int i = 0; i < n; i++)
        if (v[i] == k) return true;
    return false;
}
static Contact *primary(Proxy *p) {
    Contact *t = &p->contacts[p->primary];
    return t->used && t->id == p->primary_id ? t : NULL;
}
static void retire_all(Proxy *p) {            // 手势结束时还在屏上的手指：直到抬起都不再参与
    for (int k = 0; k < MAX_CONTACTS; k++)
        if (p->contacts[k].used) p->contacts[k].flags |= CONTACT_RETIRED;
}

// ---- 手势 ----
static void measure(const Proxy *p, const int *v, int n, Spot *centroid, double *spread, double *angle, uint32_t *signature) {
    Spot sum = {0, 0};
    uint32_t h = (uint32_t)n;
    for (int i = 0; i < n; i++) {
        const Contact *t = &p->contacts[v[i]];
        sum.x += t->pos.x, sum.y += t->pos.y, h = h * 31 + t->id;
    }
    Spot cen = {sum.x / n, sum.y / n};
    double s = 0;
    for (int i = 0; i < n; i++) s += dist(p->contacts[v[i]].pos, cen);
    Spot a = p->contacts[v[0]].pos, b = p->contacts[v[1]].pos;
    *centroid = cen, *spread = 2 * s / n, *angle = atan2(b.y - a.y, b.x - a.x), *signature = h;   // 两指时 spread = 两指间距
}

static void begin_two(Proxy *p, const int *v, int n, uint64_t ts, uint64_t since) {
    double spread, angle;
    measure(p, v, n, &p->centroid0, &spread, &angle, &p->set_signature);
    p->mode = TWO_PENDING, p->t_two = since, p->spread0 = spread, p->angle0 = angle;
    p->two_moved = false, p->zoom_on = false;
    p->centroid_raw = p->centroid_out = p->tap_at = p->centroid0;
    pointer(p, ts, p->centroid0, 0);            // 滚动发给指针下的窗口，指针先放到两指中间
    scroll(p, ts, 0, 0, PHASE_MAY_BEGIN, 0);
}

// 屏幕键盘区域内：按下即按左键（不等 slop、不等抬手）。区域里落下的触点本来就不带握持标志（见 update_contacts）；
// 这里还查一次，挡住的是在区域外的握持带里落下、还没往里移就滑进区域的握持拇指
static bool presses_at_once(Proxy *p, const Contact *t) {
    return !(t->flags & CONTACT_EDGE) && in_osk_region(p, t->pos);
}
static void press_begin(Proxy *p, int k, uint64_t ts) {
    Contact *t = &p->contacts[k];
    p->mode = PRESS, p->primary = k, p->primary_id = t->id, p->primary_flags = t->flags;
    p->t_down = ts, p->max_gap = 0, p->down = t->pos;
    p->t_click = 0, p->last_snapped = false;    // 键盘上的点按不作为下一次双击吸附的目标
    if (p->cfg.debug) LOG("触点 %u 落在屏幕键盘区域：立即按下", t->id);
    euro_reset(&p->pointer_filter, t->pos, ts);
    pointer(p, ts, t->pos, 0);                  // 先移过去再按，按下发生在手指位置
    pointer(p, ts, t->pos, 1);
}
// 切换按键：在指针当前位置松开前一个键（前一个手指已抬起时 primary() 为空，只松开），再按下 k
static void press_rollover(Proxy *p, int k, uint64_t ts) {
    pointer_norm(p, ts, p->pointer, 0);
    Contact *old = primary(p);
    if (old) old->flags |= CONTACT_RETIRED;
    press_begin(p, k, ts);
}

// 屏幕键盘区域内按着时又落下的手指（按 t0 排序，新的在后）：落在区域里就先在当前位置松开前一个、再按下新的
// （快速打字时两指交叠，同 iPad 键盘）；落在区域外的不参与，直到抬起。
// 前一个手指在同一帧里抬起时也走这里（这时只剩新手指一根）：同样松开前一个、按下新的，新键不会被丢掉
static void press_new_contacts(Proxy *p, const int *v, int n, uint64_t ts) {
    for (int i = 0; i < n; i++) {
        int k = v[i];
        Contact *t = &p->contacts[k];
        if (k == p->primary || t->t0 < p->t_down) continue;
        if (!presses_at_once(p, t)) { t->flags |= CONTACT_RETIRED; continue; }
        press_rollover(p, k, ts);
    }
}

// 空闲时同一帧落下多指、其中有落在屏幕键盘区域里的：不做双指手势（两个键一起点会变成两指中点的右键），
// 区域里的按落下先后逐个按下（同手指交叠的切换，最后一个保持按住），区域外的不参与，直到抬起。
// 一个都不在区域里时返回 false，照常走双指手势
static bool press_together(Proxy *p, const int *v, int n, uint64_t ts) {
    bool inside[MAX_CONTACTS], any = false;
    for (int i = 0; i < n; i++) {
        inside[i] = presses_at_once(p, &p->contacts[v[i]]);
        if (inside[i]) any = true;
    }
    if (!any) return false;
    bool pressed = false;
    for (int i = 0; i < n; i++) {
        if (!inside[i]) {
            p->contacts[v[i]].flags |= CONTACT_RETIRED;
        } else if (!pressed) {
            press_begin(p, v[i], ts);
            pressed = true;
        } else {
            press_rollover(p, v[i], ts);
        }
    }
    return true;
}

static void begin(Proxy *p, const int *v, int n, uint64_t ts) {
    momentum_stop(p);                           // 手指一碰就停住惯性（发惯性结束，应用停止回弹/滑行）
    p->scroll_sign = scroll_sign(p);
    if (n >= 2) {
        if (!press_together(p, v, n, ts)) begin_two(p, v, n, ts, ts);
        return;
    }
    Contact *t = &p->contacts[v[0]];
    if (presses_at_once(p, t)) { press_begin(p, v[0], ts); return; }
    p->mode = PENDING, p->primary = v[0], p->primary_id = t->id, p->primary_flags = t->flags;
    p->t_down = ts, p->max_gap = 0, p->down = t->pos, p->drag_armed = false;
    p->edge_start = t->edge0 < p->cfg.edge_band * PX_PER_PT;
    p->winbuttons_down = stable_winbuttons(p, ts);   // 按落下时（已稳定）的布局吸附
    pointer(p, ts, t->pos, 0);
}

static void drag_to(Proxy *p, uint64_t ts, Spot raw) {
    Spot at = euro_step(&p->pointer_filter, raw, ts, &p->cfg), size = screen_size(p->rotation);
    Spot norm = {clamp01(at.x / size.x), clamp01(at.y / size.y)};
    if (p->buttons == 1 && fabs(norm.x - p->pointer.x) * size.x < 0.25 && fabs(norm.y - p->pointer.y) * size.y < 0.25)
        return;                                 // 不到 1/4 像素不发
    pointer_norm(p, ts, norm, 1);
}
static void start_drag(Proxy *p, uint64_t ts, Spot raw) {
    p->mode = DRAG;
    euro_reset(&p->pointer_filter, p->down, p->last_ts);
    pointer(p, ts, p->down, 1);                 // 从按下点开始拖，越过 slop 的那段由滤波平滑追上
    drag_to(p, ts, raw);
}

// 单指抬起。按住时长只用事件时间戳算；按住期间出现过投递停顿时不认长按（退回单击）
static void tap(Proxy *p, uint64_t ts) {
    const Config *c = &p->cfg;
    double held = elapsed(p->t_down, ts);
    bool watched = p->max_gap <= STALL_GAP && elapsed(p->last_ts, ts) <= STALL_GAP;
    if (held >= c->long_press) {
        if (p->primary_flags & CONTACT_EDGE) return;        // 边缘长按 = 握持，不出任何点击
        if (c->long_press_right && watched) { click(p, ts, p->down, 2); return; }
    }
    // 双击第二下落在上一下附近就点在同一位置；上一下吸附过窗口按钮时，"附近"放宽到 SnapRadius（双击标题栏按钮照样成立），
    // 上一下没吸附过就不再吸附按钮（双击位置不跳）。不是双击时才按窗口按钮框吸附（长按右键不走这里，不吸附）
    Spot at = p->down;
    bool snapped = false, again = p->t_click && elapsed(p->t_click, p->t_down) <= c->double_tap;
    double reach = c->double_tap_slop * PX_PER_PT;
    if (again && p->last_snapped) reach = fmax(reach, c->snap_radius * PX_PER_PT);
    if (again && dist(at, p->last_click) <= reach) {
        at = p->last_click, snapped = p->last_snapped;
    } else if (snap_to_window_buttons(p, p->down, &at)) {
        snapped = true;
        if (c->debug) LOG("轻点 (%.0f,%.0f) 吸附到窗口按钮 (%.0f,%.0f)", p->down.x, p->down.y, at.x, at.y);
    }
    if (at.x != p->down.x || at.y != p->down.y) pointer(p, ts, at, 0);   // 先移过去，按下抬起都在新位置
    click(p, ts, at, 1);
    p->last_click = at, p->t_click = ts, p->last_snapped = snapped;
}

// ---- 精确滚动（双指与单指共用）：origin → at 是越过 slop 前已累积的手指位移，Began 一并带上 ----
static double scroll_gain(const Proxy *p) { return p->cfg.scroll_speed / PX_PER_PT; }   // 屏幕像素 → 内容 pt
static void scroll_begin(Proxy *p, uint64_t ts, Spot origin, Spot at) {
    double k = scroll_gain(p);                  // 手指上移 = 内容上移（方向见 scroll_sign）
    scroll(p, ts, (at.x - origin.x) * k, (at.y - origin.y) * k, PHASE_BEGAN, 0);
    euro_reset(&p->centroid_filter, at, ts);
    p->centroid_out = at, p->vx = p->vy = 0, p->t_moved = ts;
}
static void scroll_move(Proxy *p, uint64_t ts, Spot at) {
    Spot f = euro_step(&p->centroid_filter, at, ts, &p->cfg);
    double dx = f.x - p->centroid_out.x, dy = f.y - p->centroid_out.y, k = scroll_gain(p);
    if (hypot(dx, dy) < 0.1) return;            // 太小的累积到下一帧
    p->centroid_out = f;
    scroll(p, ts, dx * k, dy * k, PHASE_CHANGED, 0);
    double dt = elapsed(p->last_ts, ts);        // 速度（内容 pt/秒）只用于抬手后的惯性
    if (dt >= FILTER_RESET_GAP) p->vx = p->vy = 0;
    else if (dt > 0.002) p->vx += 0.5 * (dx * k / dt - p->vx), p->vy += 0.5 * (dy * k / dt - p->vy);
    p->t_moved = ts;
}
// 抬手：Ended；抬手前还在动、速度够快（甩动）才接惯性，慢慢拖完松手不滑行
static void scroll_end(Proxy *p, uint64_t ts) {
    const Config *c = &p->cfg;
    scroll(p, ts, 0, 0, PHASE_ENDED, 0);
    if (c->momentum && set_scroll_momentum && p->momentum_timer && elapsed(p->t_moved, ts) <= LIFT_STILL &&
        hypot(p->vx, p->vy) / c->scroll_speed >= c->momentum_min)   // 门限按手指速度算，不随 ScrollSpeed 变
        momentum_start(p);
}

// 单指按住满 HoldToDragDelay：之后移动就是左键拖拽。通知在配置队列上发，不在 HID 队列上等 notifyd
static void post_dragmode(void *context) { (void)context; notify_post(DRAGMODE_NOTE); }
static void arm_drag(Proxy *p) {
    p->drag_armed = true;
    if (p->cfg.debug) LOG("单指按住 %.2fs：移动即拖拽", p->cfg.hold_delay);
    if (config_queue) dispatch_async_f(config_queue, NULL, post_dragmode);
}

// ---- 捏合 ----
// 锁定为捏合：收掉滚动的 MayBegin；能发缩放时指针移到两指中点（缩放焦点），Began 带上越过门限前已累积的比例，
// 让内容从一开始就跟着手指的间距走（同滚动的 Began 带上越过 slop 前的位移）
static void pinch_begin(Proxy *p, uint64_t ts, Spot cen, double spread) {
    p->mode = PINCH;
    scroll(p, ts, 0, 0, PHASE_CANCELLED, 0);
    p->zoom_on = p->cfg.pinch_enabled && create_scale_event && hid.set_phase && p->spread0 >= PINCH_MIN_SPREAD;
    if (!p->zoom_on) return;
    pointer(p, ts, cen, 0);                     // 之后指针不再跟随中点：触控板缩放期间光标也不动，焦点中途跳会让内容跳
    euro_reset(&p->spread_filter, (Spot){spread, 0}, ts);
    p->spread_out = spread;
    zoom(p, ts, spread / p->spread0 - 1, PHASE_BEGAN);
}
static void pinch_update(Proxy *p, uint64_t ts, double spread) {
    if (!p->zoom_on) return;
    Spot f = euro_step(&p->spread_filter, (Spot){spread, 0}, ts, &p->cfg);
    if (p->spread_out < PINCH_MIN_SPREAD) { p->spread_out = f.x; return; }
    double m = f.x / p->spread_out - 1;
    if (fabs(m) < PINCH_MIN_STEP) return;       // 太小的累积到下一帧（spread_out 不动）
    p->spread_out = f.x;
    zoom(p, ts, m, PHASE_CHANGED);
}
static void pinch_finish(Proxy *p, uint64_t ts, uint16_t phase) {      // Ended（抬手）或 Cancelled（转屏等打断）
    if (p->zoom_on) zoom(p, ts, 0, phase);
    p->zoom_on = false;
}

// 双指手势分类（只在 TWO_PENDING 里做一次，锁定后到抬手都不变）：
//   travel  = 质心平移；dspread = 两指间距变化；turn = 两指在连线垂直方向的相对位移（转角 × 间距）。
//   捏合：dspread 超过 PinchThreshold 且大于 travel；与旋转同时成立时取相对位移大的一方。
//   旋转：转角超过 ROTATE_SLOP 且每指弧长大于 travel。
//   滚动：travel 超过 TapSlop 且大于两指相对位移 hypot(dspread, turn)。后一条是为了单指不动、另一指外张的捏合：
//         这时 travel 恰为 dspread 的一半，没有这条会在达到 PinchThreshold 前先被锁成滚动。平行双指滚动的
//         相对位移只有抖动量，不受影响。
static void two_update(Proxy *p, const int *v, int n, uint64_t ts) {
    const Config *c = &p->cfg;
    Spot cen;
    double spread, angle;
    uint32_t signature;
    measure(p, v, n, &cen, &spread, &angle, &signature);
    if (signature != p->set_signature) {        // 手指组成变了：平移基准，质心跳变不算位移
        Spot off = {cen.x - p->centroid_raw.x, cen.y - p->centroid_raw.y};
        p->centroid0.x += off.x, p->centroid0.y += off.y;
        p->centroid_out.x += off.x, p->centroid_out.y += off.y;
        p->centroid_filter.x.x += off.x, p->centroid_filter.x.y += off.y;
        p->set_signature = signature, p->spread0 = spread, p->angle0 = angle;
        if (p->mode == PINCH) {                 // 间距也跳变：缩放从新间距接着算，不出一个大比例
            euro_reset(&p->spread_filter, (Spot){spread, 0}, ts);
            p->spread_out = spread;
        }
    }
    p->centroid_raw = cen;
    switch (p->mode) {
    case TWO_PENDING: {
        double travel = dist(cen, p->centroid0), slop = c->tap_slop * PX_PER_PT;
        double dspread = fabs(spread - p->spread0), dangle = fabs(remainder(angle - p->angle0, 2 * M_PI));
        double turn = dangle * spread, relative = hypot(dspread, turn);
        bool pinch = dspread > c->pinch_threshold * PX_PER_PT && dspread > travel;
        bool rotate = dangle > ROTATE_SLOP && turn / 2 > travel;
        if (travel > slop || relative > slop) p->two_moved = true;
        if (pinch && (!rotate || dspread >= turn)) {
            if (c->debug) LOG("双指：捏合（间距 %.0f→%.0f px，平移 %.1f px）", p->spread0, spread, travel);
            pinch_begin(p, ts, cen, spread);
        } else if (rotate) {
            if (c->debug) LOG("双指：旋转（%.0f°，平移 %.1f px），不发事件", dangle * 180 / M_PI, travel);
            p->mode = ROTATE;                   // 不出滚动也不出缩放，等抬手
            scroll(p, ts, 0, 0, PHASE_CANCELLED, 0);
        } else if (travel > slop && travel > relative) {
            p->mode = SCROLL;
            scroll_begin(p, ts, p->centroid0, cen);
        }
        break;
    }
    case SCROLL: scroll_move(p, ts, cen); break;
    case PINCH: pinch_update(p, ts, spread); break;     // 中途转动/平移都不管，只看间距
    default: break;                             // ROTATE：等抬手
    }
}

static void end_two(Proxy *p, uint64_t ts) {
    const Config *c = &p->cfg;
    if (p->mode == TWO_PENDING) {               // 没锁定：取消滚动；没移动且够快则为双指轻点 = 右键
        scroll(p, ts, 0, 0, PHASE_CANCELLED, 0);
        if (!p->two_moved && elapsed(p->t_two, ts) <= c->two_tap) click(p, ts, p->tap_at, 2);
    } else if (p->mode == PINCH) {
        pinch_finish(p, ts, PHASE_ENDED);       // 缩放没有惯性
    } else if (p->mode == SCROLL) {
        scroll_end(p, ts);
    }
}

// 方向变了或转屏中：收尾进行中的手势（不留按住的键、不留没结束的滚动），屏上手指直到抬起都不再参与
static void cancel(Proxy *p, uint64_t ts) {
    switch (p->mode) {
    case PENDING: break;                        // 还没按键，直接放弃
    case DRAG: case PRESS: pointer_norm(p, ts, p->pointer, 0); break;
    case TWO_PENDING: scroll(p, ts, 0, 0, PHASE_CANCELLED, 0); break;
    case SCROLL: case ONE_SCROLL: scroll(p, ts, 0, 0, PHASE_ENDED, 0); break;    // 收尾，不接惯性
    case PINCH: pinch_finish(p, ts, PHASE_CANCELLED); break;     // 被打断，不是用户抬手：报取消而不是结束
    default: break;
    }
    p->mode = IDLE;
    retire_all(p);
}

static void step(Proxy *p, int *v, int n, uint64_t ts) {
    const Config *c = &p->cfg;
    switch (p->mode) {
    case IDLE:
        if (n) begin(p, v, n, ts);
        return;
    case PENDING: {
        Contact *t = primary(p);
        if (!t || !in_set(v, n, p->primary)) {
            if (t) {                            // 还在屏上但被排除（手掌/握持/固件取消）：放弃，不点击
                t->flags |= CONTACT_RETIRED;
                p->mode = IDLE;
                if ((n = valid_contacts(p, v))) begin(p, v, n, ts);
            } else {                            // 抬起
                tap(p, ts);
                p->mode = IDLE;
                retire_all(p);
            }
            return;
        }
        double gap = elapsed(p->last_ts, ts);
        if (gap > p->max_gap) p->max_gap = gap;
        p->primary_flags = t->flags;
        if (n >= 2) { begin_two(p, v, n, ts, p->t_down); return; }
        bool moved = dist(t->pos, p->down) > c->tap_slop * PX_PER_PT;
        double held = elapsed(p->t_down, ts);
        if (c->hold_to_drag > 0) {              // 旧行为：移动即拖拽，不动按住即按下左键
            if (moved || (held >= c->hold_to_drag && p->max_gap <= STALL_GAP && !(t->flags & CONTACT_EDGE)))
                start_drag(p, ts, t->pos);
            return;
        }
        // 按住满 HoldToDragDelay（期间没有投递停顿，按住时长可信）才算"按住后拖"；边缘握持带里落下的不提示
        if (!p->drag_armed && held >= c->hold_delay && p->max_gap <= STALL_GAP && !p->edge_start) arm_drag(p);
        if (!moved) return;
        if (c->one_finger_scroll && !p->drag_armed && !p->edge_start) {
            if (c->debug) LOG("单指：滚动（按住 %.2fs 后移动）", held);
            p->mode = ONE_SCROLL;
            scroll_begin(p, ts, p->down, t->pos);
        } else {
            start_drag(p, ts, t->pos);          // 按住后移动、关了单指滚动、或从边缘握持带里落下：左键拖拽
        }
        return;
    }
    case ONE_SCROLL: {                          // 只跟主手指；中途加进来的手指不参与，抬手时一并退役
        Contact *t = primary(p);
        if (t && in_set(v, n, p->primary)) { scroll_move(p, ts, t->pos); return; }
        scroll_end(p, ts);                      // 抬起（或被判为手掌/取消）：结束，甩动则接惯性
        p->mode = IDLE;
        retire_all(p);
        return;
    }
    case DRAG: {
        Contact *t = primary(p);
        if (t && in_set(v, n, p->primary)) { drag_to(p, ts, t->pos); return; }
        pointer_norm(p, ts, p->pointer, 0);     // 在指针当前（滤波后）位置松开
        p->mode = IDLE;
        retire_all(p);
        return;
    }
    case PRESS: {                               // 屏幕键盘区域：跟手拖动，抬起（或被判为手掌/取消）即松开
        // 不限 n >= 2：键 A 抬起、键 B 落下在同一帧时只剩 B 一根手指，也要切换到 B，否则下面会连 B 一起退役丢掉
        press_new_contacts(p, v, n, ts);
        Contact *t = primary(p);
        if (t && in_set(v, n, p->primary)) { drag_to(p, ts, t->pos); return; }
        pointer_norm(p, ts, p->pointer, 0);
        p->mode = IDLE;
        retire_all(p);
        return;
    }
    case TWO_PENDING: case SCROLL: case PINCH: case ROTATE:
        if (n >= 2) { two_update(p, v, n, ts); return; }
        end_two(p, ts);
        p->mode = IDLE;
        retire_all(p);
        return;
    }
}

static void touches(Proxy *p, IOHIDEventRef event) {
    uint64_t ts = hid.get_timestamp(event);
    if (ts < p->last_ts) ts = p->last_ts;       // 时间戳不倒退
    if (p->mode == IDLE) config_sync(p);        // 参数只在两次手势之间换
    int orientation = rotation_sync(p, ts);
    if (orientation != ROTATION_STABLE) {
        momentum_stop(p);
        if (p->mode != IDLE) cancel(p, ts);
    }
    update_contacts(p, hid.get_children(event), ts);
    if (orientation == ROTATION_SUSPENDED) retire_all(p);   // 转屏中落下的手指也作废
    int v[MAX_CONTACTS], n = valid_contacts(p, v);
    step(p, v, n, ts);
    p->last_ts = ts;
}

static void on_event(void *target, void *refcon, void *sender, IOHIDEventRef event, IOOptionBits options) {
    (void)refcon, (void)sender;
    Proxy *p = target;
    if (hid.get_type(event) == TYPE_DIGITIZER) touches(p, event);
    else if (p->callback) p->callback(p->target, p->refcon, &p->service_vtbl, event, options);
}

// ---- IUnknown ----
static ULONG add_ref(void *self) { return __atomic_add_fetch(&FROM_PLUGIN(self)->refs, 1, __ATOMIC_RELAXED); }
static ULONG release(void *self) {
    Proxy *p = FROM_PLUGIN(self);
    uint32_t left = __atomic_sub_fetch(&p->refs, 1, __ATOMIC_ACQ_REL);
    if (left) return left;
    if (p->rotation_token >= 0) notify_cancel(p->rotation_token);
    for (int i = 0; i < REGION_COUNT; i++)
        if (p->region_token[i] >= 0) notify_cancel(p->region_token[i]);
    if (p->winbuttons_token >= 0) notify_cancel(p->winbuttons_token);
    if (p->scrolldir_token >= 0) notify_cancel(p->scrolldir_token);
    if (p->real_service) (*p->real_service)->Release(p->real_service);
    (*p->real)->Release(p->real);
    free(p);
    return 0;
}
static HRESULT query_interface(void *self, REFIID iid, LPVOID *out) {
    Proxy *p = FROM_PLUGIN(self);
    CFUUIDRef uuid = CFUUIDCreateFromUUIDBytes(NULL, iid);
    if (!uuid) { *out = NULL; return E_NOINTERFACE; }
    HRESULT result = S_OK;
    if (CFEqual(uuid, IUnknownUUID) || CFEqual(uuid, kIOCFPlugInInterfaceID)) {
        *out = &p->plugin_vtbl;
        add_ref(p);
    } else {                                    // 唯一的另一个接口：IOHIDServiceInterface2
        void *real = NULL;
        result = (*p->real)->QueryInterface(p->real, iid, &real);
        if (result == S_OK) {
            if (p->real_service) (*p->real_service)->Release(p->real_service);
            p->real_service = real;
            *out = &p->service_vtbl;
            add_ref(p);
        } else {
            *out = NULL;
        }
    }
    CFRelease(uuid);
    return result;
}
static HRESULT service_query(void *self, REFIID iid, LPVOID *out) { return query_interface(FROM_SERVICE(self), iid, out); }
static ULONG service_add_ref(void *self) { return add_ref(FROM_SERVICE(self)); }
static ULONG service_release(void *self) { return release(FROM_SERVICE(self)); }

// ---- IOCFPlugInInterface ----
static IOReturn probe(void *self, CFDictionaryRef table, io_service_t service, SInt32 *order) {
    Proxy *p = FROM_PLUGIN(self);
    return (*p->real)->Probe(p->real, table, service, order);
}
static IOReturn start(void *self, CFDictionaryRef table, io_service_t service) {
    Proxy *p = FROM_PLUGIN(self);
    static dispatch_once_t once, orient_once, winbuttons_once;
    dispatch_once_f(&once, NULL, config_init);
    dispatch_once_f(&orient_once, NULL, orient_init);   // 后台读 WindowServer 的实际方向（全进程一份）
    dispatch_once_f(&winbuttons_once, NULL, winbuttons_watch_init);   // 记窗口按钮框的变化时刻（全进程一份）
    config_sync(p);
    p->rotation = read_dt_rotation();           // WindowServer 方向读到之前、代理也没发布过时的初值
    if (p->rotation_token < 0 && notify_register_check(ROTATION_NOTE, &p->rotation_token) != NOTIFY_STATUS_OK)
        p->rotation_token = -1;
    rotation_sync(p, mach_absolute_time());     // 记下代理已有的发布（"转屏中"标志与代数）
    for (int i = 0; i < REGION_COUNT; i++)      // 注册失败只是退回普通行为（键盘上也是抬手才点）
        if (p->region_token[i] < 0 && notify_register_check(REGION_NOTES[i], &p->region_token[i]) != NOTIFY_STATUS_OK) {
            p->region_token[i] = -1;
            LOG("注册 %{public}s 失败，屏幕键盘上按住不生效", REGION_NOTES[i]);
        }
    if (p->winbuttons_token < 0 && notify_register_check(WINBUTTONS_NOTE, &p->winbuttons_token) != NOTIFY_STATUS_OK) {
        p->winbuttons_token = -1;
        LOG("注册 %{public}s 失败，轻点不吸附窗口按钮", WINBUTTONS_NOTE);
    }
    if (p->scrolldir_token < 0 && notify_register_check(SCROLLDIR_NOTE, &p->scrolldir_token) != NOTIFY_STATUS_OK) {
        p->scrolldir_token = -1;
        LOG("注册 %{public}s 失败，滚动方向不按\"自然滚动\"偏好补偿", SCROLLDIR_NOTE);
    }
    IOReturn r = (*p->real)->Start(p->real, table, service);
    if (r) LOG("原生 MultitouchHID Start 失败 %#x", r);
    return r;
}
static IOReturn stop(void *self) {
    Proxy *p = FROM_PLUGIN(self);
    return (*p->real)->Stop(p->real);
}

// ---- IOHIDServiceInterface2 ----
#define REAL_SERVICE(self) Proxy *p = FROM_SERVICE(self); ServiceVtbl **s = p->real_service
static boolean_t open_(void *self, IOOptionBits options) {
    REAL_SERVICE(self);
    boolean_t r = (*s)->open(s, options);
    int zero = 0;
    CFNumberRef mode = CFNumberCreate(NULL, kCFNumberIntType, &zero);
    if (mode) (*s)->setProperty(s, CFSTR("TouchDetectionMode"), mode), CFRelease(mode);
    return r;
}
static void close_(void *self, IOOptionBits options) { REAL_SERVICE(self); (*s)->close(s, options); }

static CFNumberRef number(int v) { return CFNumberCreate(NULL, kCFNumberIntType, &v); }
static CFDictionaryRef usage_pair(int page, int usage) {
    CFNumberRef values[] = {number(page), number(usage)};
    CFStringRef keys[] = {CFSTR("DeviceUsagePage"), CFSTR("DeviceUsage")};
    CFDictionaryRef d = CFDictionaryCreate(NULL, (const void **)keys, (const void **)values, 2,
                                           &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFRelease(values[0]), CFRelease(values[1]);
    return d;
}
static CFTypeRef copy_property(void *self, CFStringRef key) {
    REAL_SERVICE(self);
    if (CFEqual(key, CFSTR("PrimaryUsagePage"))) return number(1);         // Generic Desktop
    if (CFEqual(key, CFSTR("PrimaryUsage"))) return number(2);             // Mouse
    if (CFEqual(key, CFSTR("HIDPointerButtonCount"))) return number(3);
    if (CFEqual(key, CFSTR("DeviceUsagePairs"))) {
        CFDictionaryRef pairs[] = {usage_pair(1, 2), usage_pair(1, 1), usage_pair(13, 4)};
        CFArrayRef a = CFArrayCreate(NULL, (const void **)pairs, 3, &kCFTypeArrayCallBacks);
        for (int i = 0; i < 3; i++) CFRelease(pairs[i]);
        return a;
    }
    return (*s)->copyProperty(s, key);
}
static boolean_t set_property(void *self, CFStringRef key, CFTypeRef value) {
    REAL_SERVICE(self);
    return (*s)->setProperty(s, key, value);
}
static void set_event_callback(void *self, IOHIDServiceEventCallback callback, void *target, void *refcon) {
    REAL_SERVICE(self);
    p->callback = callback, p->target = target, p->refcon = refcon;
    (*s)->setEventCallback(s, on_event, p, NULL);
}
static void schedule(void *self, dispatch_queue_t queue) {
    REAL_SERVICE(self);
    momentum_teardown(p);
    // 惯性定时器建在服务的事件队列上，和触摸回调串行，不需要锁；建好后先停着（FOREVER）
    if ((p->momentum_timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, queue))) {
        add_ref(p);
        dispatch_set_context(p->momentum_timer, p);
        dispatch_source_set_event_handler_f(p->momentum_timer, momentum_tick);
        dispatch_source_set_cancel_handler_f(p->momentum_timer, momentum_cancelled);
        dispatch_source_set_timer(p->momentum_timer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
        dispatch_resume(p->momentum_timer);
    }
    (*s)->scheduleWithDispatchQueue(s, queue);
}
static void unschedule(void *self, dispatch_queue_t queue) {
    REAL_SERVICE(self);
    (*s)->unscheduleFromDispatchQueue(s, queue);
    momentum_teardown(p);
}
static IOHIDEventRef copy_event(void *self, IOHIDEventType type, IOHIDEventRef matching, IOOptionBits options) {
    REAL_SERVICE(self);
    return (*s)->copyEvent(s, type, matching, options);
}
static IOReturn set_output_event(void *self, IOHIDEventRef event) {
    REAL_SERVICE(self);
    return (*s)->setOutputEvent(s, event);
}

static IOCFPlugInInterface plugin_table = {
    NULL, query_interface, add_ref, release, 1, 0, probe, start, stop,
};
static ServiceVtbl service_table = {
    NULL, service_query, service_add_ref, service_release,
    open_, close_, copy_property, set_property, set_event_callback, schedule, unschedule, copy_event,
    set_output_event,
};

static void *(*real_factory)(CFAllocatorRef, CFUUIDRef);
static void load_real(void *context) {
    (void)context;
    logger = os_log_create("com.refract.touch", "plugin");
    mach_timebase_info(&timebase);
    hid_ready = true;
    for (size_t i = 0; i < sizeof HID_SYMBOLS / sizeof *HID_SYMBOLS; i++) {
        void *f = dlsym(RTLD_DEFAULT, HID_SYMBOLS[i].name);
        memcpy((char *)&hid + HID_SYMBOLS[i].offset, &f, sizeof f);
        if (f) continue;
        if (HID_SYMBOLS[i].required) hid_ready = false;
        LOG("没有 %{public}s，%{public}s", HID_SYMBOLS[i].name,
            HID_SYMBOLS[i].required ? "不代理触摸（原生插件照常载入，没有指针翻译）"
            : !strcmp(HID_SYMBOLS[i].name, "IOHIDEventSetPhase") ? "滚动不带阶段、捏合不发缩放"
                                                                 : "滚动不带\"不加速\"标志（可能被按滚轮再加速）");
    }
    set_scroll_momentum = (void (*)(IOHIDEventRef, uint8_t))dlsym(RTLD_DEFAULT, "IOHIDEventSetScrollMomentum");
    if (!set_scroll_momentum) LOG("没有 IOHIDEventSetScrollMomentum，双指滚动不带惯性");
    create_scale_event = (CreateScaleEvent)dlsym(RTLD_DEFAULT, "IOHIDEventCreateScaleEvent");
    if (!create_scale_event) LOG("没有 IOHIDEventCreateScaleEvent，捏合不发缩放事件");
    void *handle = dlopen(REAL, RTLD_NOW);
    if (handle) real_factory = (void *(*)(CFAllocatorRef, CFUUIDRef))dlsym(handle, "IOHIDPlugInFactory");
    if (!real_factory) LOG("原生 MultitouchHID 载入失败: %{public}s", dlerror());
}

void *IOHIDPlugInFactory(CFAllocatorRef allocator, CFUUIDRef type) {
    static dispatch_once_t once;
    dispatch_once_f(&once, NULL, load_real);
    if (!real_factory) return NULL;
    IUnknownVTbl **unknown = real_factory(allocator, type);
    if (!unknown) return NULL;
    if (!hid_ready) return unknown;             // 缺核心 IOHIDEvent 函数：不代理，交出原生插件本身（日志见 load_real）
    IOCFPlugInInterface **real = NULL;
    HRESULT r = (*unknown)->QueryInterface(unknown, CFUUIDGetUUIDBytes(kIOCFPlugInInterfaceID), (LPVOID *)&real);
    (*unknown)->Release(unknown);
    if (r != S_OK || !real) return NULL;
    Proxy *p = calloc(1, sizeof *p);
    if (!p) { (*real)->Release(real); return NULL; }
    p->plugin_vtbl = &plugin_table, p->service_vtbl = &service_table, p->real = real, p->refs = 1;
    p->rotation_token = p->winbuttons_token = p->scrolldir_token = -1;
    for (int i = 0; i < REGION_COUNT; i++) p->region_token[i] = -1;
    p->scroll_sign = 1;
    config_defaults(&p->cfg);
    return &p->plugin_vtbl;
}
