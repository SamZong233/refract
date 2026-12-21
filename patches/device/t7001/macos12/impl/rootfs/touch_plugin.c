// 触摸屏 HID 服务插件。iOS 内核的 AppleMultitouchN1SPI 在 IOCFPlugInTypes 里声明 iOS 路径
// AppleMultitouchSPI.kext/PlugIns/MultitouchHID.plugin，本插件放在该路径，代理 macOS 原生的 MultitouchHID
// （AppleMultitouchDriver.kext 里，只在 DSC 中）：原生插件按 parser-type 1 走内嵌触摸屏管理器
// （MTSimpleEmbeddedHIDManager，同 iOS），出 iOS 式 digitizer 触摸事件；macOS 的 NX 翻译器只认声明为
// 鼠标/指针的服务发出的 Pointer/Scroll 事件，这里把服务声明改成指针，把触摸翻译成：
//   单指：按下时指针移过去；移动超过 TapSlop 才按左键拖拽（从按下点开始），没超过就在抬起时出单击；
//         不动按住超过 LongPress 再抬起出右键（可关）。点击/拖拽只看位移，时间只用事件自带的时间戳，
//         系统卡顿时事件成批晚到也不会把轻点变成拖拽。两次轻点离得近时第二次落在第一次的位置（双击）。
//   屏幕键盘区域：refract-osk 把键盘面板和浮动按钮的位置发布成 Darwin 通知状态（见下面"屏幕键盘区域"）。
//         单指落在这些区域里时按下即按左键、移动即拖拽、抬起即松开，不做长按右键、不做双击吸附，键盘才能
//         按住连发、按下高亮、拖动收起键；手指还按着（或同一帧里刚抬起）时另一指落在区域里，先松开前一个再按下
//         新的（快速打字时的手指交叠）。区域里不做双指手势：同一帧落下的几指按先后逐个按下，不会变成右键。
//         区域里也不用边缘握持规则：键盘横跨整个底边，最外侧一列和空格行都在握持带里。区域以外行为不变。
//   双指：整体平移超过 TapSlop 为带阶段的像素滚动（MayBegin/Began/Changed/Ended，抬手后有惯性），
//         不动轻点为右键；两指间距明显变化为捏合，发触控板缩放手势（NSEventTypeMagnify，见 zoom()），
//         两指连线明显转动为旋转（不发任何事件）。一旦判定为滚动/捏合/旋转就保持到手指抬起，不互相切换。
//   手掌/握持：MajorRadius 大的触点、固件取消的触点不参与；从屏幕边缘窄带内（屏幕键盘区域除外）落下、还没往里移动的触点在
//         有其他手指时不参与（握持的拇指不会把单指变双指），单独长按不出右键。
//   指针平滑：1€ 滤波，慢速去抖、快速几乎不滞后。热路径没有内存分配（只有交给系统的事件本身），没有轮询定时器。
// 坐标：面板始终按竖屏出归一化坐标，先按校准（Calibration*）展开到 0..1，再按界面相对面板的角度 R 转到屏幕。
// R 的唯一来源是 Darwin 通知 com.refract.display-rotation 的状态（refract-rotate 发布，见 rotate.c），
// 每帧用 notify_check（共享内存，无 IPC）看有没有变；代理还没发布过时用 DT /chosen display-rotation
// （iBEC 写，ibec/video_rotation.py）。转屏期间代理置"转屏中"，插件结束进行中的手势、丢弃触摸，到抬手为止。
// macOS 12 没有触摸屏到显示器的系统映射；不问 WindowServer：CGMainDisplayID 在 HID 线程里会断言 abort。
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
extern IOHIDEventType IOHIDEventGetType(IOHIDEventRef);
extern CFArrayRef IOHIDEventGetChildren(IOHIDEventRef);
extern uint64_t IOHIDEventGetTimeStamp(IOHIDEventRef);
extern double IOHIDEventGetFloatValue(IOHIDEventRef, IOHIDEventField);
extern CFIndex IOHIDEventGetIntegerValue(IOHIDEventRef, IOHIDEventField);
extern IOHIDEventRef IOHIDEventCreate(CFAllocatorRef, IOHIDEventType, uint64_t, IOOptionBits);
extern void IOHIDEventSetFloatValue(IOHIDEventRef, IOHIDEventField, double);
extern void IOHIDEventSetIntegerValue(IOHIDEventRef, IOHIDEventField, CFIndex);
extern void IOHIDEventSetPhase(IOHIDEventRef, uint16_t);
extern void IOHIDEventAppendEvent(IOHIDEventRef, IOHIDEventRef, IOOptionBits);
// 惯性标志（IOHIDEventScrollMomentumBits）。私有导出，dlsym 取，取不到就不做惯性
static void (*set_scroll_momentum)(IOHIDEventRef, uint8_t);
// 缩放手势事件（kIOHIDEventTypeZoom = 8）的构造函数。私有导出，dlsym 取，取不到就不发缩放（捏合仍不出滚动）。
// IOHIDFloat 在 LP64 上是 double；参数顺序同内核 IOHIDEvent::zoomEvent(timeStamp, x, y, z, options)
typedef IOHIDEventRef (*CreateZoomEvent)(CFAllocatorRef, uint64_t, double, double, double, IOOptionBits);
static CreateZoomEvent create_zoom_event;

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
#define MOMENTUM_STOP 20.0      // 滚动像素/秒：惯性降到这以下结束
#define MOMENTUM_MAX 12000.0    // 滚动像素/秒：惯性初速上限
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

// ---- 参数：默认值、合法范围都在这一处；plist 里同名键覆盖，类型不对或越界的键忽略并记日志 ----
typedef struct {
    double tap_slop, long_press, hold_to_drag, double_tap, double_tap_slop, two_tap, edge_band, palm_radius,
        pinch_threshold, pinch_axis, scroll_speed, momentum_decay, momentum_min, smooth_min_cutoff, smooth_beta,
        cal_x0, cal_x1, cal_y0, cal_y1;
    bool long_press_right, pinch_enabled, momentum, smoothing, debug;
} Config;

typedef struct { const char *key; size_t offset; double fallback, min, max; } NumberKey;
static const NumberKey NUMBER_KEYS[] = {
    {"TapSlop", offsetof(Config, tap_slop), 10, 2, 40},                 // pt：单指移动超过即拖拽，双指移动超过即滚动
    {"LongPress", offsetof(Config, long_press), 0.7, 0.3, 3},           // 秒：不动按住超过再抬起 = 右键
    {"HoldToDrag", offsetof(Config, hold_to_drag), 0, 0, 3},            // 秒：>0 时不动按住这么久即按下左键（旧行为），优先于长按右键
    {"DoubleTapInterval", offsetof(Config, double_tap), 0.5, 0.1, 1.5}, // 秒：与上次点击间隔不超过…
    {"DoubleTapSlop", offsetof(Config, double_tap_slop), 8, 0, 60},     // pt：…且距离不超过时，点在上次的位置（屏幕键盘区域内不吸附）
    {"TwoFingerTapMax", offsetof(Config, two_tap), 0.5, 0.1, 2},        // 秒：双指轻点（右键）最长按住时间
    {"EdgeBand", offsetof(Config, edge_band), 8, 0, 60},                // pt：屏幕边缘握持带宽；0 关闭
    {"PalmMajorRadius", offsetof(Config, palm_radius), 12, 0, 100},     // 数字化仪 MajorRadius 原始单位；0 关闭
    {"PinchThreshold", offsetof(Config, pinch_threshold), 20, 5, 200},  // pt：两指间距变化超过（且大于整体平移）即捏合
    // 诊断用：缩放量写进 Zoom 事件的哪个轴（0 X，1 Y，2 Z）。默认 Z，依据见 zoom()；上机 Safari 不响应时改这个试
    {"PinchAxis", offsetof(Config, pinch_axis), 2, 0, 2},
    {"ScrollSpeed", offsetof(Config, scroll_speed), 4.0 / 3, 0.25, 8},  // 滚动像素 / 手指移动的屏幕像素（默认同旧版竖向）
    {"MomentumDecay", offsetof(Config, momentum_decay), 0.998, 0.99, 0.9995},  // 惯性每毫秒保留的速度比例（同 UIScrollView）
    {"MomentumMinSpeed", offsetof(Config, momentum_min), 300, 50, 5000},       // 滚动像素/秒：抬手速度低于不出惯性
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
enum { ROTATION_STABLE, ROTATION_CHANGED, ROTATION_SUSPENDED };

enum { IDLE, PENDING, DRAG, TWO_PENDING, SCROLL, PINCH, ROTATE, PRESS };    // PRESS：屏幕键盘区域内按住左键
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
    // 方向
    int rotation_token, rotation;
    uint32_t rotation_gen;
    bool rotation_busy;
    uint64_t busy_since;
    // 屏幕键盘区域
    int region_token[REGION_COUNT];
    uint64_t region_state[REGION_COUNT];
    // 手势（只在 HID 队列上访问）
    int mode, buttons, primary;
    uint32_t primary_id;
    uint8_t primary_flags;
    bool palm_armed;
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
    LOG("触摸配置已载入：slop %.1fpt 长按 %.2fs 边缘 %.1fpt 手掌 %.1f 捏合 %d/%.1fpt/轴%.0f 校准 x[%.3f,%.3f] y[%.3f,%.3f]",
        c->tap_slop, c->long_press, c->edge_band, c->palm_radius, c->pinch_enabled, c->pinch_threshold, c->pinch_axis,
        c->cal_x0, c->cal_x1, c->cal_y0, c->cal_y1);
}

static void config_reload(void *context) {
    (void)context;
    Config c;
    config_load(&c);
    os_unfair_lock_lock(&config_lock);
    config_shared = c;
    uint32_t gen = atomic_load_explicit(&config_gen, memory_order_relaxed) + 1;
    atomic_store_explicit(&config_gen, gen ? gen : 1, memory_order_release);
    os_unfair_lock_unlock(&config_lock);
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

// 每帧调用：notify_check 只读共享内存，状态变了才 notify_get_state。返回 ROTATION_SUSPENDED 时本帧不处理触摸
static int rotation_sync(Proxy *p, uint64_t now) {
    int changed = 0, result = ROTATION_STABLE;
    if (p->rotation_token >= 0 && notify_check(p->rotation_token, &changed) == NOTIFY_STATUS_OK && changed) {
        uint64_t state = 0;
        if (notify_get_state(p->rotation_token, &state) == NOTIFY_STATUS_OK && (state & ROTATION_VALID)) {
            int angle = (int)(state & 0xFFFF);
            if (angle < 360 && angle % 90 == 0) {
                int r = (360 - angle) % 360;
                uint32_t gen = (uint32_t)(state >> 32);
                bool busy = state & ROTATION_BUSY;
                if (r != p->rotation || gen != p->rotation_gen) result = ROTATION_CHANGED;
                // 新一次"转屏中"（含连续两次转屏时代数变了而转屏中标志一直没清）都重新计时，超时兜底只针对同一次
                if (busy && (!p->rotation_busy || gen != p->rotation_gen)) p->busy_since = now;
                if (r != p->rotation) LOG("触摸旋转 %d → %d（代数 %u）", p->rotation, r, gen);
                p->rotation = r, p->rotation_gen = gen, p->rotation_busy = busy;
                if (result == ROTATION_CHANGED) p->t_click = 0;      // 双击吸附的上次位置属于旧方向
            }
        }
    }
    if (p->rotation_busy && elapsed(p->busy_since, now) < BUSY_TIMEOUT) return ROTATION_SUSPENDED;
    return result;
}

// ---- 屏幕键盘区域 ----
// 屏幕像素（当前方向）落在 refract-osk 发布的某个区域里？只在手指落下时调。区域由键盘在布局变化（显示/收起、
// 拖动、转屏后重新布局、锁屏）后重发；转屏中它先清成 0，本插件这时本来也丢弃触摸
static bool in_osk_region(Proxy *p, Spot px) {
    Spot size = screen_size(p->rotation);
    double nx = px.x / size.x, ny = px.y / size.y;
    for (int i = 0; i < REGION_COUNT; i++) {
        int changed = 0;
        if (p->region_token[i] >= 0 && notify_check(p->region_token[i], &changed) == NOTIFY_STATUS_OK && changed) {
            uint64_t state = 0;
            p->region_state[i] = notify_get_state(p->region_token[i], &state) == NOTIFY_STATUS_OK ? state : 0;
        }
        uint64_t r = p->region_state[i];
        if (!r) continue;
        double x = (double)(r >> 48) / 65535, y = (double)((r >> 32) & 0xFFFF) / 65535;
        double w = (double)((r >> 16) & 0xFFFF) / 65535, h = (double)(r & 0xFFFF) / 65535;
        if (nx >= x && nx <= x + w && ny >= y && ny <= y + h) return true;
    }
    return false;
}

// ---- 输出 ----
static void emit(Proxy *p, IOHIDEventRef e) {
    if (p->callback) p->callback(p->target, p->refcon, &p->service_vtbl, e, 0);
    CFRelease(e);
}

// 同内核 IOHIDEvent::absolutePointerEvent：绝对指针 + 每个变化的按键附一个 Button 子事件（翻译器靠它出按下/抬起）
static void pointer_norm(Proxy *p, uint64_t ts, Spot at, int buttons) {
    IOHIDEventRef e = IOHIDEventCreate(NULL, TYPE_POINTER, ts, OPTION_ABSOLUTE);
    if (!e) return;
    at = (Spot){clamp01(at.x), clamp01(at.y)};
    IOHIDEventSetFloatValue(e, POINTER_X, at.x);
    IOHIDEventSetFloatValue(e, POINTER_Y, at.y);
    IOHIDEventSetIntegerValue(e, POINTER_BUTTONS, buttons);
    for (int i = 0, delta = buttons ^ p->buttons; delta; i++, delta >>= 1) {
        if (!(delta & 1)) continue;
        int down = (buttons >> i) & 1;
        IOHIDEventRef b = IOHIDEventCreate(NULL, TYPE_BUTTON, ts, OPTION_ABSOLUTE);
        if (!b) continue;
        IOHIDEventSetIntegerValue(b, BUTTON_MASK, buttons);
        IOHIDEventSetIntegerValue(b, BUTTON_NUMBER, i + 1);
        IOHIDEventSetIntegerValue(b, BUTTON_STATE, down);
        IOHIDEventSetFloatValue(b, BUTTON_PRESSURE, down);
        IOHIDEventSetIntegerValue(b, BUTTON_CLICKS, 1);
        IOHIDEventAppendEvent(e, b, 0);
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

static void scroll(Proxy *p, uint64_t ts, double dx, double dy, uint16_t phase, uint8_t momentum) {
    IOHIDEventRef e = IOHIDEventCreate(NULL, TYPE_SCROLL, ts, 0);
    if (!e) return;
    IOHIDEventSetFloatValue(e, SCROLL_X, dx);
    IOHIDEventSetFloatValue(e, SCROLL_Y, dy);
    IOHIDEventSetIntegerValue(e, SCROLL_PIXELS, 1);
    if (phase) IOHIDEventSetPhase(e, phase);
    if (momentum && set_scroll_momentum) set_scroll_momentum(e, momentum);
    emit(p, e);
}

// 触控板缩放手势：发 kIOHIDEventTypeZoom（8），带阶段，值 = 本事件相对上一事件的放大比例 - 1（NSEvent.magnification
// 的含义：应用按 scale *= 1 + magnification 累乘）。焦点就是指针位置（Mac 上缩放围绕光标），捏合开始时指针移到两指中点。
// 选型与依据（静态分析，未上机）：
//   1. Mac 触控板的手势识别在用户态的 MultitouchHID 插件里（就是本插件代理的那个），它直接出 IOHIDEvent 手势事件，
//      WindowServer 收到后转成 CGS 手势事件（kCGSEventGesture = 29），不经过 NX 翻译器。
//   2. CGS 手势事件的子类型（CGEvent 字段 110）就是 IOHIDEventType 的编号：旋转 0x05 = kIOHIDEventTypeRotation，
//      缩放 0x08 = kIOHIDEventTypeZoom，翻页轻扫 0x10 = NavigationSwipe，调度中心/切空间 0x17 = DockSwipe；
//      公开的逆向资料（例如合成手势事件的 calftrail TouchEvents.h：kTLInfoSubtypeMagnify = 0x08）与此一致。
//      AppKit 把子类型 8 交成 NSEventTypeMagnify，Safari/预览/地图的双指缩放都只响应它。
//   3. 不选 Scale（7，触控板不出）、ZoomToggle（22，双指轻点两下的智能缩放）、NavigationSwipe/DockSwipe（轻扫）。
//   4. Zoom 事件与 Scroll/Rotation 同为 x/y/z 三轴数据；缩放是"沿 z 轴"的运动（同 Rotation 绕 z 轴的值在 z），
//      所以默认写 z 轴，x/y 置 0。这一点没有文档，PinchAxis 可以不重编改轴。
// 构造用 dlsym 取到的 IOHIDEventCreateZoomEvent；取不到时启动记一行日志，捏合只识别不发事件。
static void zoom(Proxy *p, uint64_t ts, double magnification, uint16_t phase) {
    double axis[3] = {0, 0, 0};
    axis[(int)lround(p->cfg.pinch_axis)] = fmin(fmax(magnification, PINCH_STEP_MIN), PINCH_STEP_MAX);   // 已校验 0..2
    IOHIDEventRef e = create_zoom_event(NULL, ts, axis[0], axis[1], axis[2], 0);
    if (!e) return;
    IOHIDEventSetPhase(e, phase);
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
        if (!finger || IOHIDEventGetType(finger) != TYPE_DIGITIZER || !IOHIDEventGetIntegerValue(finger, DIGITIZER_TOUCH))
            continue;                                   // 抬起的手指（Touch=0）当作已不在屏上
        uint32_t id = (uint32_t)IOHIDEventGetIntegerValue(finger, DIGITIZER_INDEX);
        int k = find_contact(p, id);
        if (k >= 0 && seen[k]) {                        // 同一帧编号重复（字段不可靠）：按帧内序号另起编号
            id = 0x80000000u | (uint32_t)i;
            k = find_contact(p, id);
        }
        Spot at = to_screen(p, IOHIDEventGetFloatValue(finger, DIGITIZER_X), IOHIDEventGetFloatValue(finger, DIGITIZER_Y));
        if (k < 0) {
            if ((k = free_slot(p)) < 0) continue;
            Contact *t = &p->contacts[k];
            *t = (Contact){.used = true, .id = id, .t0 = ts, .start = at, .pos = at, .edge0 = edge_distance(p, at),
                           .identity = IOHIDEventGetIntegerValue(finger, DIGITIZER_IDENTITY)};
            // 屏幕键盘区域里落下的不算握持：键盘横跨整个底边，q/a/shift、删除、右方向键和空格行都在握持带里，
            // 算成握持就进不了按住模式（不能连发、不高亮），单独按住 LongPress 以上抬起还什么都不出。
            // 只在握持带内才查区域（短路），区域外的握持规则不变
            if (t->edge0 < c->edge_band * PX_PER_PT && !in_osk_region(p, at)) t->flags |= CONTACT_EDGE;
        }
        Contact *t = &p->contacts[k];
        seen[k] = true;
        t->pos = at;
        double radius = IOHIDEventGetFloatValue(finger, DIGITIZER_MAJOR_RADIUS);
        if (isfinite(radius) && radius > t->radius) t->radius = radius;
        if (IOHIDEventGetIntegerValue(finger, DIGITIZER_EVENT_MASK) & DIGITIZER_MASK_CANCEL) t->flags |= CONTACT_CANCELLED;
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
    p->t_click = 0;                             // 键盘上的点按不作为下一次双击吸附的目标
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
    momentum_stop(p);                           // 手指一碰就停住惯性
    if (n >= 2) {
        if (!press_together(p, v, n, ts)) begin_two(p, v, n, ts, ts);
        return;
    }
    Contact *t = &p->contacts[v[0]];
    if (presses_at_once(p, t)) { press_begin(p, v[0], ts); return; }
    p->mode = PENDING, p->primary = v[0], p->primary_id = t->id, p->primary_flags = t->flags;
    p->t_down = ts, p->max_gap = 0, p->down = t->pos;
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
    Spot at = p->down;
    if (p->t_click && elapsed(p->t_click, p->t_down) <= c->double_tap &&
        dist(at, p->last_click) <= c->double_tap_slop * PX_PER_PT)
        at = p->last_click;
    click(p, ts, at, 1);
    p->last_click = at, p->t_click = ts;
}

// ---- 捏合 ----
// 锁定为捏合：收掉滚动的 MayBegin；能发缩放时指针移到两指中点（缩放焦点），Began 带上越过门限前已累积的比例，
// 让内容从一开始就跟着手指的间距走（同滚动的 Began 带上越过 slop 前的位移）
static void pinch_begin(Proxy *p, uint64_t ts, Spot cen, double spread) {
    p->mode = PINCH;
    scroll(p, ts, 0, 0, PHASE_CANCELLED, 0);
    p->zoom_on = p->cfg.pinch_enabled && create_zoom_event && p->spread0 >= PINCH_MIN_SPREAD;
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
            double k = c->scroll_speed;         // 手指上移 = 内容上移（自然滚动），同旧版
            scroll(p, ts, (cen.x - p->centroid0.x) * k, (cen.y - p->centroid0.y) * k, PHASE_BEGAN, 0);
            euro_reset(&p->centroid_filter, cen, ts);
            p->centroid_out = cen, p->vx = p->vy = 0, p->t_moved = ts;
        }
        break;
    }
    case SCROLL: {
        Spot f = euro_step(&p->centroid_filter, cen, ts, c);
        double dx = f.x - p->centroid_out.x, dy = f.y - p->centroid_out.y, k = c->scroll_speed;
        if (hypot(dx, dy) < 0.1) break;         // 太小的累积到下一帧
        p->centroid_out = f;
        scroll(p, ts, dx * k, dy * k, PHASE_CHANGED, 0);
        double dt = elapsed(p->last_ts, ts);
        if (dt >= FILTER_RESET_GAP) p->vx = p->vy = 0;
        else if (dt > 0.002) p->vx += 0.5 * (dx * k / dt - p->vx), p->vy += 0.5 * (dy * k / dt - p->vy);
        p->t_moved = ts;
        break;
    }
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
        scroll(p, ts, 0, 0, PHASE_ENDED, 0);
        if (c->momentum && set_scroll_momentum && p->momentum_timer && elapsed(p->t_moved, ts) <= LIFT_STILL &&
            hypot(p->vx, p->vy) >= c->momentum_min)
            momentum_start(p);
    }
}

// 方向变了或转屏中：收尾进行中的手势（不留按住的键、不留没结束的滚动），屏上手指直到抬起都不再参与
static void cancel(Proxy *p, uint64_t ts) {
    switch (p->mode) {
    case PENDING: break;                        // 还没按键，直接放弃
    case DRAG: case PRESS: pointer_norm(p, ts, p->pointer, 0); break;
    case TWO_PENDING: scroll(p, ts, 0, 0, PHASE_CANCELLED, 0); break;
    case SCROLL: scroll(p, ts, 0, 0, PHASE_ENDED, 0); break;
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
        if (n >= 2) begin_two(p, v, n, ts, p->t_down);
        else if (dist(t->pos, p->down) > c->tap_slop * PX_PER_PT) start_drag(p, ts, t->pos);
        else if (c->hold_to_drag > 0 && elapsed(p->t_down, ts) >= c->hold_to_drag && p->max_gap <= STALL_GAP &&
                 !(t->flags & CONTACT_EDGE))
            start_drag(p, ts, t->pos);          // 旧行为：不动按住即按下左键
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
    uint64_t ts = IOHIDEventGetTimeStamp(event);
    if (ts < p->last_ts) ts = p->last_ts;       // 时间戳不倒退
    if (p->mode == IDLE) config_sync(p);        // 参数只在两次手势之间换
    int orientation = rotation_sync(p, ts);
    if (orientation != ROTATION_STABLE) {
        momentum_stop(p);
        if (p->mode != IDLE) cancel(p, ts);
    }
    update_contacts(p, IOHIDEventGetChildren(event), ts);
    if (orientation == ROTATION_SUSPENDED) retire_all(p);   // 转屏中落下的手指也作废
    int v[MAX_CONTACTS], n = valid_contacts(p, v);
    step(p, v, n, ts);
    p->last_ts = ts;
}

static void on_event(void *target, void *refcon, void *sender, IOHIDEventRef event, IOOptionBits options) {
    (void)refcon, (void)sender;
    Proxy *p = target;
    if (IOHIDEventGetType(event) == TYPE_DIGITIZER) touches(p, event);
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
    static dispatch_once_t once;
    dispatch_once_f(&once, NULL, config_init);
    config_sync(p);
    p->rotation = read_dt_rotation();
    if (p->rotation_token < 0 && notify_register_check(ROTATION_NOTE, &p->rotation_token) != NOTIFY_STATUS_OK)
        p->rotation_token = -1;
    rotation_sync(p, mach_absolute_time());     // 代理已经发布过就以它为准（持久化旋转、会话切换后）
    for (int i = 0; i < REGION_COUNT; i++)      // 注册失败只是退回普通行为（键盘上也是抬手才点）
        if (p->region_token[i] < 0 && notify_register_check(REGION_NOTES[i], &p->region_token[i]) != NOTIFY_STATUS_OK) {
            p->region_token[i] = -1;
            LOG("注册 %{public}s 失败，屏幕键盘上按住不生效", REGION_NOTES[i]);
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
    set_scroll_momentum = (void (*)(IOHIDEventRef, uint8_t))dlsym(RTLD_DEFAULT, "IOHIDEventSetScrollMomentum");
    if (!set_scroll_momentum) LOG("没有 IOHIDEventSetScrollMomentum，双指滚动不带惯性");
    create_zoom_event = (CreateZoomEvent)dlsym(RTLD_DEFAULT, "IOHIDEventCreateZoomEvent");
    if (!create_zoom_event) LOG("没有 IOHIDEventCreateZoomEvent，捏合不发缩放事件");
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
    IOCFPlugInInterface **real = NULL;
    HRESULT r = (*unknown)->QueryInterface(unknown, CFUUIDGetUUIDBytes(kIOCFPlugInInterfaceID), (LPVOID *)&real);
    (*unknown)->Release(unknown);
    if (r != S_OK || !real) return NULL;
    Proxy *p = calloc(1, sizeof *p);
    if (!p) { (*real)->Release(real); return NULL; }
    p->plugin_vtbl = &plugin_table, p->service_vtbl = &service_table, p->real = real, p->refs = 1;
    p->rotation_token = -1;
    for (int i = 0; i < REGION_COUNT; i++) p->region_token[i] = -1;
    config_defaults(&p->cfg);
    return &p->plugin_vtbl;
}
