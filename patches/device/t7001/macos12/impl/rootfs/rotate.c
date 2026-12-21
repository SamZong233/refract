// 自动旋转代理（LaunchAgent，在 LoginWindow 与 Aqua 会话里都运行）：
// 1) 启动时、显示器配置变更时、唤醒后，读取屏幕真实旋转角度并写进 Darwin 通知 com.refract.display-rotation 的状态
//    （"转屏中"标志 + 代数；触摸插件 touch_plugin.c 换算坐标用的角度以 WindowServer 自己的为准，见那边的"方向"）。
//    真实角度优先取触摸插件在 WindowServer 里读到、发布在 com.refract.display-rotation.actual 的值；读不到时才用
//    CGDisplayRotation——它读的是本会话的显示状态记录，上机见过新会话做"按用户显示偏好重配置"时报 R=0、画面
//    实际仍是 R=90，一直错到下一次真正的重配置（触摸因此偏 90°）。只有 CGDisplayRotation 可用时，启动发布前
//    要隔 STARTUP_CONFIRM 读两次一致（期间没有重配置）。
//    只有控制台会话的代理发布（快速切换用户、设置助理与新用户会话并存时，后台会话不发布，不会互相改写），
//    例外是清掉自己发布过的"转屏中"。
// 2) 读 Oscar 加速度计，判定界面方向，用 SkyLight 转屏。
// 3) 把控制台用户的"自然滚动"偏好（com.apple.swipescrolldirection）发布成 com.refract.touch.scrolldirection
//    （1 开，2 关），触摸插件据此让滚动始终是内容跟着手指走。
// R = SkyLight 内部角度：0 竖屏 Home 在下，90 横屏 Home 在左（开机默认），180 竖屏倒置，270 横屏 Home 在右。
// SkyLight 的对外角度 = (R - 90) mod 360（native_rotation.py 把横屏当 0°），因此 R = (CGDisplayRotation + 90) mod 360。
// 加速度计约定同 iOS：读数是设备坐标里"向下"的方向，x 右、y 上、z 出屏；上机实测四个姿势与下面的判定一致。
//
// 通知状态（64 位，触摸插件按同一格式解析）：
//   低 16 位 = DT /chosen display-rotation 风格的角度 (360-R)%360（开机默认 R=90 对应 270），插件取 (360-值)%360 即 R；
//   位 16 = 有效；位 17 = 转屏中；高 32 位 = 代数（每次发布加一）。
// 转屏协议（保证没有触摸按旧方向换算到新画面上）：转屏前先发布"转屏中"（角度不变），插件看到后结束进行中的手势、
// 丢弃触摸；SkyLight 转完（显示器重配置结束回调）再等 RECONFIG_SETTLE 让屏幕键盘等重新布局，然后按屏幕真实角度
// 发布新角度并清掉"转屏中"。手动转屏（系统偏好设置）走同样的重配置回调。回调丢了有 BUSY_DEADLINE 兜底：
// 到时屏幕已是目标角度就发布；还没转过去（SkyLight 慢）就继续保持"转屏中"（和黑屏），等重配置回调，最多到
// TRANSITION_DEADLINE，到期按屏幕此刻的真实角度发布——不先发布旧角度、再在新角度晚到时又改一次。
// 代理崩溃时插件自己 3 秒超时（KeepAlive 重启后的第一次发布也会清掉）。
// 防抖：重力向量按时间常数低通；只有与新方向中心夹角不到 SWITCH_CONE（留 15° 回差）、设备基本静止
// （模长接近 1g）且持续 SETTLE 秒才转；两次转屏至少隔 MIN_INTERVAL；平放（面内分量 < FLAT_MIN）保持不动。
// 所有时长用加速度计事件自带的时间戳，进程被卡住时晚到的一批样本不会凑成"持续够久"。
// 默认只在两个横屏（R=90、R=270）之间转：竖着拿时保持当前横屏方向（偏好 AllowPortrait 打开后四个方向都转）。
//
// 转屏过渡（rotate_overlay.m）：防抖判定要转后，先发布"转屏中"（变暗的屏幕上点按一律丢弃），同时把全屏黑色遮罩
// 淡入（FADE_OUT，ease-in）；全黑后调 SLSSetDisplayRotation；重配置结束回调 + RECONFIG_SETTLE（屏幕键盘与各应用
// 重新布局完）发布新角度、清掉"转屏中"的同时，遮罩按新屏幕重新摆放并淡出（FADE_IN，ease-out），然后撤下。
// 锁屏时遮罩另放进锁屏层级的无管理空间（同 refract-osk），放不进去就不加遮罩、直接切换。
// "转屏中"总时长：触摸插件只在"未转屏→转屏中"时记起点，转屏中重发不会续期，3 秒后就不再理会；所以从发布
// "转屏中"起，收尾定时器不晚于 TRANSITION_DEADLINE（2.4 秒，变黑最长 0.4 秒，给 SkyLight 留的仍不少于 BUSY_DEADLINE）。
// 所有路径都封顶：加遮罩的过渡、FadeEnabled=NO 与锁屏空间回退的直接切换、手动转屏的重配置；重配置开始回调晚到
// 也不会把收尾推过期限，结束回调丢了就到期按屏幕真实角度发布。
// 不会留黑屏：重配置回调丢了由上面的收尾一并淡出；动画完成回调丢了有定时器接着走；主线程卡住时看门狗
// （后台队列）先让主线程强制撤下，再过 WATCHDOG_GRACE 还在就退出进程——遮罩是本进程的窗口（锁屏空间也是本进程
// 建的），随进程消失，launchd（KeepAlive）重启后的第一次发布清掉"转屏中"。过渡用的定时器与看门狗只在转屏期间上弦。
// 偏好（CFPreferences，域 com.refract.rotate；用户域优先，全局：
//   sudo defaults write /Library/Preferences/com.refract.rotate FadeOutMs -int 180）：
//   FadeEnabled（默认 YES）、FadeOutMs（默认 180，0–400）、FadeInMs（默认 250，0–1000）、AllowPortrait（默认 NO）。
//   无效值记日志并用默认值。"减少动态效果"打开时淡变缩短到 80/120 ms（不去掉：硬切更晃眼）。
//   启动、唤醒、每次转屏前、每 SAFETY_CHECK 秒、收到 Darwin 通知 com.refract.rotate.config 时重读
//   （notifyutil -p com.refract.rotate.config 立即生效）。FadeEnabled 启动时为 NO 则完全不初始化 AppKit
//   （与加遮罩前的行为相同），之后改成 YES 要重启代理才生效。
#include <CoreFoundation/CoreFoundation.h>
#include <CoreGraphics/CoreGraphics.h>
#include <IOKit/IOMessage.h>
#include <IOKit/pwr_mgt/IOPMLib.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <mach/mach_time.h>
#include <math.h>
#include <notify.h>
#include <os/log.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>

#include "rotate_overlay.h"

typedef struct __IOHIDEventSystemClient *ClientRef;
typedef struct __IOHIDServiceClient *ServiceRef;
typedef struct __IOHIDEvent *EventRef;
extern ClientRef IOHIDEventSystemClientCreateWithType(CFAllocatorRef, int, CFDictionaryRef);
extern void IOHIDEventSystemClientSetMatching(ClientRef, CFDictionaryRef);
extern CFArrayRef IOHIDEventSystemClientCopyServices(ClientRef);
extern int IOHIDServiceClientSetProperty(ServiceRef, CFStringRef, CFTypeRef);
extern void IOHIDEventSystemClientScheduleWithRunLoop(ClientRef, CFRunLoopRef, CFStringRef);
extern void IOHIDEventSystemClientRegisterEventCallback(ClientRef, void *, void *, void *);
extern int IOHIDEventGetType(EventRef);
extern double IOHIDEventGetFloatValue(EventRef, int);
extern uint64_t IOHIDEventGetTimeStamp(EventRef);
// 传感器服务后出现时（oscard 灌完固件晚于本代理启动）也要设上报间隔。私有导出，dlsym 取
typedef void (*ServiceAdded)(void *target, void *refcon, ServiceRef service);
static void (*register_matching)(ClientRef, ServiceAdded, void *, void *);

#define NOTE "com.refract.display-rotation"
#define STATE_VALID (1ULL << 16)
#define STATE_BUSY (1ULL << 17)
#define ACTUAL_NOTE "com.refract.display-rotation.actual"   // 触摸插件发布：低 9 位 = R，位 16 = 有效
#define ACTUAL_VALID (1ULL << 16)
#define SCROLLDIR_NOTE "com.refract.touch.scrolldirection"  // 本代理发布：1 自然滚动开，2 关
#define STARTUP_CONFIRM 1.0     // 秒：只能用 CGDisplayRotation 时，启动发布前两次读数的间隔（期间不能有重配置）
#define STARTUP_MAX 8.0         // 秒：启动确认最长等这么久，到期按当时的读数发布
enum { ACCEL = 13, REPORT_INTERVAL_US = 50000 };
#define LOWPASS_TAU 0.15        // 秒：重力向量低通时间常数
#define FLAT_MIN 0.5            // g：面内分量低于（倾斜不到 30°）当平放，保持当前方向
#define SWITCH_COS 0.866        // cos 30°：离新方向中心不到 30° 才转（45° 分界两侧各留 15° 回差）
#define CALM_MIN 0.75           // g：单个样本模长在此区间外 = 正在晃动/走动，重新计时
#define CALM_MAX 1.25
#define SETTLE 0.5              // 秒：候选方向保持这么久才转
#define MIN_INTERVAL 1.0        // 秒：两次转屏最少间隔
#define RETRY_INTERVAL 5.0      // 秒：SLSSetDisplayRotation 失败后再试的间隔
#define RECONFIG_SETTLE 0.25    // 秒：重配置结束后再等这么久才发布新角度（屏幕键盘等按新屏幕重新布局）
#define BUSY_DEADLINE 2.0       // 秒：转屏中最长保持；重配置回调没来也按屏幕真实角度收尾
#define SAFETY_CHECK 30.0       // 秒：兜底核对屏幕角度（防漏掉回调），容差 10 秒，系统可与其他唤醒合并
#define PREF_DOMAIN CFSTR("com.refract.rotate")
#define CONFIG_NOTE "com.refract.rotate.config"   // 收到就重读偏好
#define FADE_OUT_DEFAULT 0.18   // 秒：变黑（ease-in）
#define FADE_IN_DEFAULT 0.25    // 秒：恢复（ease-out）
#define FADE_OUT_MAX 0.4        // 秒：偏好上限；TRANSITION_DEADLINE - FADE_OUT_MAX 不小于 BUSY_DEADLINE
#define FADE_IN_MAX 1.0
#define REDUCED_FADE_OUT 0.08   // 秒："减少动态效果"时的上限
#define REDUCED_FADE_IN 0.12
#define TRANSITION_DEADLINE 2.4 // 秒：过渡开始（发布"转屏中"）到强制收尾的上限，离触摸插件的 3 秒超时留 0.6 秒
#define FRAME_WAIT 0.034        // 秒：变黑时长为 0 时等约两帧（60 Hz），让黑屏真的显示出来再转
#define FADE_SLACK 0.1          // 秒：动画完成回调没来时，定时器在动画时长之后这么久接着走
#define WATCHDOG_MARGIN 3.0     // 秒：遮罩比预计最长时长还多挂这么久 → 让主线程强制撤下
#define WATCHDOG_GRACE 1.0      // 秒：再过这么久还没撤下（主线程卡住）→ 退出进程

static os_log_t logger;
#define LOG(...) os_log(logger, __VA_ARGS__)
static int (*set_rotation)(uint32_t display, int rotation);
static int token = -1, actual_token = -1, scrolldir_token = -1;
static int current = -1;                // 已发布的 R
static bool started;                    // 启动后已按确认过的角度发布过（之前不转屏、不发布"转屏中"）
static int confirm_sample = -1;         // 启动确认：上一次的 CGDisplayRotation 读数（-1 = 重新开始）
static CFAbsoluteTime startup_deadline;
static int rotating_to = -1;            // 正在转向的 R（等重配置收尾时核对）
static bool busy;
static uint32_t generation;
static CFRunLoopTimerRef settle_timer;
static ClientRef hid;
static CFNumberRef report_interval;
static io_connect_t power_root;
static mach_timebase_info_data_t timebase;
// 加速度计状态
static bool have_gravity;
static double gx, gy;
static int candidate = -1;
static uint64_t last_sample, settle_since, next_allowed;
// 偏好（load_prefs）
static struct { bool fade, portrait; double fade_out, fade_in; } prefs;
// 转屏过渡状态（只在主线程改）
enum { FADE_IDLE, FADE_DARKENING, FADE_ROTATING, FADE_BRIGHTENING };
static int fade_phase = FADE_IDLE;
static CFAbsoluteTime transition_deadline;  // 本次"转屏中"收尾的最晚时刻（publish 从未转屏变为转屏中时设）
static bool overlay_ready;              // 启动时建好了遮罩
static int fade_target = -1;            // 变黑后要转向的 R
static double fade_in_now;              // 本次恢复用的时长（已按"减少动态效果"缩短）
static unsigned fade_anim;              // 每发起一次动画加一；被顶掉的动画的完成回调按序号丢弃
static CFRunLoopTimerRef fade_timer;
static dispatch_source_t watchdog;      // 后台队列，主线程卡住时也能触发
static atomic_bool overlay_up;
static atomic_int watchdog_stage;
// 过渡序号（begin 里加一）：看门狗按序号认过渡，上一次过渡的处理器晚到时不会拆掉刚开始的这一次
static atomic_uint transition_seq;
static atomic_uint watchdog_seq;                // 看门狗第一次到点时的过渡序号
static _Atomic uint64_t watchdog_due;           // 本次过渡看门狗的到点时刻（mach_absolute_time）；早于它的触发是旧定时器

static double seconds(uint64_t t) { return (double)t * timebase.numer / timebase.denom / 1e9; }
static double elapsed(uint64_t from, uint64_t to) { return to > from ? seconds(to - from) : 0; }
static uint64_t ticks(double s) { return (uint64_t)(s * 1e9 * timebase.denom / timebase.numer); }

// 毫秒数偏好 → 秒；不是 [0, max] 内的数字（如 defaults write 漏了 -int 存成字符串）就用默认值
static double pref_ms(CFStringRef key, const char *name, double fallback, double max, bool report) {
    CFPropertyListRef value = CFPreferencesCopyAppValue(key, PREF_DOMAIN);
    if (!value) return fallback;
    double ms = -1;
    if (CFGetTypeID(value) == CFNumberGetTypeID()) CFNumberGetValue((CFNumberRef)value, kCFNumberDoubleType, &ms);
    CFRelease(value);
    if (isfinite(ms) && ms >= 0 && ms <= max * 1000) return ms / 1000;
    if (report) LOG("偏好 %{public}s 无效（要 0–%d 的数字，defaults write 用 -int），用默认值", name, (int)(max * 1000));
    return fallback;
}
static bool pref_bool(CFStringRef key, const char *name, bool fallback, bool report) {
    Boolean valid = false, value = CFPreferencesGetAppBooleanValue(key, PREF_DOMAIN, &valid);
    if (valid) return value;
    CFPropertyListRef raw = CFPreferencesCopyAppValue(key, PREF_DOMAIN);
    if (raw) {
        if (report) LOG("偏好 %{public}s 不是布尔值，用默认值", name);
        CFRelease(raw);
    }
    return fallback;
}
#define PREF_MS(name, fallback, max) pref_ms(CFSTR(name), name, fallback, max, report)
#define PREF_BOOL(name, fallback) pref_bool(CFSTR(name), name, fallback, report)
static void load_prefs(bool report) {
    CFPreferencesAppSynchronize(PREF_DOMAIN);           // 读到 defaults write 的新值
    prefs.fade = PREF_BOOL("FadeEnabled", true);
    prefs.fade_out = PREF_MS("FadeOutMs", FADE_OUT_DEFAULT, FADE_OUT_MAX);
    prefs.fade_in = PREF_MS("FadeInMs", FADE_IN_DEFAULT, FADE_IN_MAX);
    prefs.portrait = PREF_BOOL("AllowPortrait", false);
}
static bool landscape(int r) { return r == 90 || r == 270; }

static int read_cg_r(void) {
    int reported = ((int)llround(CGDisplayRotation(CGMainDisplayID())) % 360 + 360) % 360;
    return ((reported + 45) / 90 * 90 + 90) % 360;      // 只认 90° 的整数倍
}
// 触摸插件在 WindowServer 里读到的实际方向（转屏中它每 0.1 秒重读，重配置结束 + RECONFIG_SETTLE 时已是新值）
static bool read_actual_r(int *r) {
    uint64_t state = 0;
    if (actual_token < 0 || notify_get_state(actual_token, &state) != NOTIFY_STATUS_OK || !(state & ACTUAL_VALID)) return false;
    int value = (int)(state & 0x1FF);
    if (value >= 360 || value % 90) return false;
    *r = value;
    return true;
}
static int read_display_r(void) {
    int r;
    return read_actual_r(&r) ? r : read_cg_r();
}

// 快速切换用户、设置助理与新用户会话并存时各有一份代理：只让控制台会话的转屏、发布
static bool on_console(void) {
    CFDictionaryRef session = CGSessionCopyCurrentDictionary();
    if (!session) return true;
    CFTypeRef value = CFDictionaryGetValue(session, kCGSessionOnConsoleKey);
    bool on = !value || CFGetTypeID(value) != CFBooleanGetTypeID() || CFBooleanGetValue(value);
    CFRelease(session);
    return on;
}

// 控制台用户的"自然滚动"偏好 → com.refract.touch.scrolldirection。和 notifyd 里现有的值比，不和本进程上次发的比：
// 切换用户后另一个会话可能已经改写过
static void publish_scroll_direction(void) {
    if (scrolldir_token < 0 || !on_console()) return;
    CFPreferencesAppSynchronize(kCFPreferencesAnyApplication);
    Boolean valid = false;
    Boolean natural = CFPreferencesGetAppBooleanValue(CFSTR("com.apple.swipescrolldirection"), kCFPreferencesAnyApplication,
                                                      &valid);
    uint64_t state = !valid || natural ? 1 : 2, old = 0;     // 没设过 = 系统默认（开）
    if (notify_get_state(scrolldir_token, &old) == NOTIFY_STATUS_OK && old == state) return;
    if (notify_set_state(scrolldir_token, state) == NOTIFY_STATUS_OK) notify_post(SCROLLDIR_NOTE);
    LOG("自然滚动：%{public}s", state == 1 ? "开" : "关");
}
static void on_scroll_direction(CFNotificationCenterRef center, void *observer, CFNotificationName name, const void *object,
                                CFDictionaryRef info) {
    (void)center, (void)observer, (void)name, (void)object, (void)info;
    publish_scroll_direction();
}
static void publish(int r, bool b) {
    // 触摸插件只在"未转屏→转屏中"时记超时起点：本代理也从这一刻起算 TRANSITION_DEADLINE（加不加遮罩、
    // 锁屏空间回退、手动转屏的重配置都一样），转屏中重发不续期
    if (b && !busy) transition_deadline = CFAbsoluteTimeGetCurrent() + TRANSITION_DEADLINE;
    generation++;
    uint64_t state = (uint64_t)generation << 32 | STATE_VALID | (b ? STATE_BUSY : 0) | (uint64_t)((360 - r) % 360);
    notify_set_state(token, state);
    notify_post(NOTE);
    current = r, busy = b;
}
static bool transition_busy(void) { return fade_phase == FADE_DARKENING || fade_phase == FADE_ROTATING; }
// "转屏中"已发布（或遮罩还黑着）时不晚于 transition_deadline，保证"转屏中"不超过触摸插件的超时。
// 不只是加遮罩的过渡：FadeEnabled=NO、锁屏空间回退的直接切换，以及晚到的重配置开始回调（arm_settle(BUSY_DEADLINE)
// 会把收尾往后推）同样封顶；重配置结束回调丢了，到期由 on_settle 按屏幕真实角度发布并清掉"转屏中"
static void arm_settle(double delay) {
    CFAbsoluteTime at = CFAbsoluteTimeGetCurrent() + delay;
    if ((busy || transition_busy()) && at > transition_deadline) at = transition_deadline;
    CFRunLoopTimerSetNextFireDate(settle_timer, at);
}
static void brighten(void);

// 启动（或启动确认期间又有重配置）：只在控制台会话、且角度可信时发布第一次。触摸插件发布的实际方向直接可信；
// 只有 CGDisplayRotation 时，隔 STARTUP_CONFIRM 两次读数一致（期间重配置会把 confirm_sample 清掉重来）才发布，
// 到 STARTUP_MAX 还不稳就按当时读数发布。不在控制台：不发布，等会话切到前台时的重配置回调或 30 秒核对再来
static void startup_check(void) {
    CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
    if (!on_console()) {
        if (now < startup_deadline) arm_settle(STARTUP_CONFIRM);
        return;
    }
    int r;
    const char *source = "WindowServer";
    if (!read_actual_r(&r)) {
        source = "CGDisplayRotation";
        r = read_cg_r();
        if (r != confirm_sample && now < startup_deadline) {
            confirm_sample = r;
            arm_settle(STARTUP_CONFIRM);
            return;
        }
    }
    started = true;
    publish(r, false);                                  // 也清掉上个实例遗留的"转屏中"
    LOG("启动 R=%d（对外 %d，来源 %{public}s）", r, (r + 270) % 360, source);
    publish_scroll_direction();
}

// 收尾：按屏幕真实角度发布，清掉"转屏中"；遮罩同时淡出（新角度发布时屏幕键盘等已按新屏幕布局完；
// 重配置回调没来、到了期限，或变黑途中被别处的重配置打断，也走这里）
static void on_settle(CFRunLoopTimerRef timer, void *info) {
    (void)timer, (void)info;
    if (!started) {
        startup_check();
        return;
    }
    int r = read_display_r();
    if (rotating_to >= 0 && r != rotating_to) {
        // SkyLight 还没转过去（慢的时候超过 BUSY_DEADLINE）：期限内保持"转屏中"和黑屏，等重配置结束回调；
        // 不先按旧角度发布并淡出，否则新角度晚到的那一下触摸按旧方向换算
        if (CFAbsoluteTimeGetCurrent() + 0.005 < transition_deadline) {
            CFRunLoopTimerSetNextFireDate(settle_timer, transition_deadline);
            return;
        }
        // 到了期限：按屏幕此刻的真实角度发布并恢复；SkyLight 接受了请求却没转过去，过一阵再试，不每秒重试
        LOG("转向 R=%d 未生效（屏幕 R=%d）", rotating_to, r);
        next_allowed = mach_absolute_time() + ticks(RETRY_INTERVAL);
    }
    rotating_to = -1;
    if (busy || r != current) {
        if (busy || on_console()) {                     // 自己置的"转屏中"总要清；否则只有控制台会话发布
            publish(r, false);
            LOG("发布 R=%d（对外 %d）", r, (r + 270) % 360);
        } else {
            current = r;                                // 后台会话：只记下，不改写控制台会话发布的状态
        }
    }
    if (transition_busy()) brighten();
}
static void on_safety(CFRunLoopTimerRef timer, void *info) {
    (void)timer, (void)info;
    load_prefs(false);
    if (!started) {
        startup_check();
        return;
    }
    publish_scroll_direction();                         // 兜底：偏好改了但分布式通知没收到，或会话刚切到前台
    if (!busy && read_display_r() != current) {
        LOG("兜底核对发现屏幕角度变了，补发布");
        on_settle(NULL, NULL);
    }
}
static void on_reconfig(CGDirectDisplayID display, CGDisplayChangeSummaryFlags flags, void *user) {
    (void)user;
    if (display != CGMainDisplayID()) return;
    if (!started) {                                     // 启动确认期间：读数作废，重配置停下来后重新确认
        confirm_sample = -1;
        startup_deadline = CFAbsoluteTimeGetCurrent() + STARTUP_MAX;
        arm_settle(STARTUP_CONFIRM);
        return;
    }
    if (flags & kCGDisplayBeginConfigurationFlag) {     // 先让插件停手，角度不变；后台会话不发布
        if (!busy && on_console()) publish(current >= 0 ? current : read_display_r(), true);
        arm_settle(BUSY_DEADLINE);
    } else {
        arm_settle(RECONFIG_SETTLE);                    // 过渡中：遮罩保持全黑，到发布新角度时再淡出
    }
}

static bool apply(int r, uint64_t now) {
    if (current < 0) current = read_display_r();
    // 不加遮罩直接切换时，"转屏中"从这里的 publish 算起，同样最多保持 TRANSITION_DEADLINE（加遮罩时 begin 里
    // 已经发布过，期限不续）
    publish(current, true);                             // 先置"转屏中"，再转
    arm_settle(BUSY_DEADLINE);
    int rc = set_rotation(CGMainDisplayID(), (r + 270) % 360);
    LOG("转屏 R=%d rc=%d", r, rc);
    if (rc != 0) {
        publish(current, false);
        next_allowed = now + ticks(RETRY_INTERVAL);
        return false;
    }
    rotating_to = r, next_allowed = now + ticks(MIN_INTERVAL);
    // 新角度等重配置回调后由 on_settle 按屏幕真实角度发布
    return true;
}

// ---- 转屏过渡：发布"转屏中"并变黑 → 转 → 发布新角度时恢复 ----
// 变黑与恢复各有两条路推进：动画完成回调（overlay_animation_done）与 fade_timer（回调丢了、零时长），先到先走。
static void arm_fade(double delay) { CFRunLoopTimerSetNextFireDate(fade_timer, CFAbsoluteTimeGetCurrent() + delay); }
static void disarm_fade(void) { CFRunLoopTimerSetNextFireDate(fade_timer, CFAbsoluteTimeGetCurrent() + 1e9); }

static void fade_finish(void) {
    disarm_fade();
    overlay_hide();
    fade_phase = FADE_IDLE;
    atomic_store(&overlay_up, false);
    dispatch_source_set_timer(watchdog, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
}

static void brighten(void) {
    if (fade_phase == FADE_IDLE || fade_phase == FADE_BRIGHTENING) return;
    fade_phase = FADE_BRIGHTENING;
    (void)overlay_show();                               // 按新屏幕重新摆放（锁屏空间失败时已撤下，照样走完）
    if (fade_in_now <= 0) {
        fade_finish();
        return;
    }
    overlay_animate(0, fade_in_now, ++fade_anim);
    arm_fade(fade_in_now + FADE_SLACK);
}

static void darkened(void) {
    disarm_fade();
    overlay_animate(1, 0, ++fade_anim);                 // 由定时器走到这里（动画没跑完）也保证全黑
    uint64_t now = mach_absolute_time();
    if (!on_console() || read_display_r() == fade_target) {   // 变黑期间会话切走了，或屏幕已被别处转好
        next_allowed = now + ticks(MIN_INTERVAL);
        on_settle(NULL, NULL);                          // 清掉"转屏中"并恢复
        return;
    }
    fade_phase = FADE_ROTATING;                         // 先置阶段：重配置回调可能紧跟着到
    if (!apply(fade_target, now)) brighten();
}

void overlay_animation_done(unsigned seq) {
    if (seq != fade_anim) return;                       // 已被后来的动画顶掉
    if (fade_phase == FADE_DARKENING) darkened();
    else if (fade_phase == FADE_BRIGHTENING) fade_finish();
}

static void on_fade_timer(CFRunLoopTimerRef timer, void *info) {
    (void)timer, (void)info;
    switch (fade_phase) {
    case FADE_DARKENING: darkened(); break;
    case FADE_BRIGHTENING: fade_finish(); break;
    default: break;
    }
}

// 看门狗（后台队列）：第一次到点让主线程强制撤下；主线程卡住、再过 WATCHDOG_GRACE 还在就退出进程。
// 两步都核对过渡序号：排到主线程的撤下请求只撤它针对的那次过渡（主线程处理到它时可能已经开始了下一次）；
// 宽限期里开始了新过渡，说明主线程没卡，不退出。
static void watchdog_main(void *context) {
    unsigned seq = (unsigned)(uintptr_t)context;
    if (seq != atomic_load(&transition_seq) || fade_phase == FADE_IDLE) return;   // 已结束，或已是新的一次过渡
    LOG("转屏过渡超时（阶段 %d），强制撤下遮罩", fade_phase);
    fade_finish();
}
static void on_watchdog(void *context) {
    (void)context;
    if (!atomic_load(&overlay_up)) return;
    // 先读序号再看到点时刻（begin 里先写到点时刻再加序号）：读到新序号就一定看到新的到点时刻
    unsigned seq = atomic_load(&transition_seq);
    if (mach_absolute_time() < atomic_load(&watchdog_due)) return;   // 上一次过渡的定时器晚到：本次还没到点
    if (atomic_exchange(&watchdog_stage, 1) == 0) {
        atomic_store(&watchdog_seq, seq);
        dispatch_source_set_timer(watchdog, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(WATCHDOG_GRACE * NSEC_PER_SEC)),
                                  DISPATCH_TIME_FOREVER, NSEC_PER_SEC / 10);
        dispatch_async_f(dispatch_get_main_queue(), (void *)(uintptr_t)seq, watchdog_main);
        return;
    }
    if (seq != atomic_load(&watchdog_seq)) return;      // 宽限期里换了一次新过渡：主线程在走，不是卡住
    os_log_fault(logger, "主线程卡住，遮罩撤不下：退出进程（窗口随进程消失，launchd 重启代理）");
    abort();
}

// 防抖判定要转：开了过渡就先发布"转屏中"并变黑，否则直接转
static void begin(int r, uint64_t now) {
    load_prefs(true);
    if (!prefs.portrait && !landscape(r)) return;       // 刚关掉 AllowPortrait
    if (!overlay_ready || !prefs.fade) {
        apply(r, now);
        return;
    }
    double out = prefs.fade_out;
    fade_in_now = prefs.fade_in;
    if (overlay_reduce_motion()) out = fmin(out, REDUCED_FADE_OUT), fade_in_now = fmin(fade_in_now, REDUCED_FADE_IN);
    overlay_animate(0, 0, ++fade_anim);
    if (!overlay_show()) {                              // 锁屏时进不了锁屏空间：不加遮罩，照旧直接切换
        overlay_hide();
        LOG("遮罩显示不出来（锁屏空间不可用），直接切换");
        apply(r, now);
        return;
    }
    fade_target = r, fade_phase = FADE_DARKENING;      // transition_deadline 由下面的 publish 设（on_event 保证此时不在转屏中）
    double limit = TRANSITION_DEADLINE + fade_in_now + WATCHDOG_MARGIN;
    // 先写到点时刻，再加序号（见 on_watchdog）；提前 0.05 秒，免得换算舍入让准点的触发被当成旧定时器
    atomic_store(&watchdog_due, mach_absolute_time() + ticks(limit - 0.05));
    atomic_fetch_add(&transition_seq, 1);
    atomic_store(&watchdog_stage, 0);
    atomic_store(&overlay_up, true);
    dispatch_source_set_timer(watchdog, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(limit * NSEC_PER_SEC)),
                              DISPATCH_TIME_FOREVER, NSEC_PER_SEC / 10);
    if (current < 0) current = read_display_r();
    publish(current, true);                             // 变暗的屏幕上不接受点按；角度不变
    arm_settle(TRANSITION_DEADLINE);                    // 兜底：无论卡在哪一步，到期都清掉"转屏中"并恢复
    overlay_animate(1, out, ++fade_anim);
    arm_fade(out > 0 ? out + FADE_SLACK : FRAME_WAIT);  // 零时长：直接全黑，等两帧让黑屏真的显示出来再转
    LOG("转屏过渡：%d ms 变黑后转向 R=%d", (int)llround(out * 1000), r);
}

static void on_config(void) {
    load_prefs(true);
    LOG("重读偏好：过渡 %d，变黑 %d ms，恢复 %d ms，允许竖屏 %d", prefs.fade, (int)llround(prefs.fade_out * 1000),
        (int)llround(prefs.fade_in * 1000), prefs.portrait);
    if (prefs.fade && !overlay_ready) LOG("FadeEnabled 启动时为 NO，要重启代理才有过渡");
}

// 返回界面方向 R；接近平放、落在回差区、或竖着拿而不允许竖屏时返回 -1（保持）
static int classify(double x, double y) {
    double m = hypot(x, y);
    if (m < FLAT_MIN) return -1;
    int nearest = fabs(x) > fabs(y) ? (x > 0 ? 90 : 270) : (y < 0 ? 0 : 180);
    if (!prefs.portrait && !landscape(nearest)) return -1;
    if (nearest == current) return current;
    double along = nearest == 90 ? x : nearest == 270 ? -x : nearest == 0 ? -y : y;   // 在新方向中心上的投影
    return along / m >= SWITCH_COS ? nearest : -1;
}

static void reset_gravity(void) { have_gravity = false, candidate = -1; }

static void on_event(void *target, void *refcon, void *sender, EventRef e) {
    (void)target, (void)refcon, (void)sender;
    if (IOHIDEventGetType(e) != ACCEL) return;
    double x = IOHIDEventGetFloatValue(e, ACCEL << 16), y = IOHIDEventGetFloatValue(e, (ACCEL << 16) | 1),
           z = IOHIDEventGetFloatValue(e, (ACCEL << 16) | 2);
    if (!isfinite(x) || !isfinite(y) || !isfinite(z)) return;
    uint64_t ts = IOHIDEventGetTimeStamp(e);
    if (!ts) ts = mach_absolute_time();
    if (ts < last_sample) ts = last_sample;
    double dt = elapsed(last_sample, ts);
    last_sample = ts;
    if (!have_gravity || dt > 1.0) {                    // 第一个样本或长时间没样本（睡眠后）：从头开始
        gx = x, gy = y, have_gravity = true, candidate = -1, settle_since = ts;
        return;
    }
    double a = 1 - exp(-dt / LOWPASS_TAU);
    gx += (x - gx) * a, gy += (y - gy) * a;
    double magnitude = sqrt(x * x + y * y + z * z);
    int c = classify(gx, gy);
    if (c != candidate || magnitude < CALM_MIN || magnitude > CALM_MAX) {
        candidate = c, settle_since = ts;
        return;
    }
    if (!started || c < 0 || c == current || busy || fade_phase != FADE_IDLE || ts < next_allowed ||
        elapsed(settle_since, ts) < SETTLE)
        return;
    if (!on_console()) return;
    begin(c, ts);
}

static void set_interval(ServiceRef service) {
    IOHIDServiceClientSetProperty(service, CFSTR("ReportInterval"), report_interval);
}
static void on_service(void *target, void *refcon, ServiceRef service) {
    (void)target, (void)refcon;
    set_interval(service);
}
static void set_all_intervals(void) {
    CFArrayRef services = IOHIDEventSystemClientCopyServices(hid);
    for (CFIndex i = 0, n = services ? CFArrayGetCount(services) : 0; i < n; i++)
        set_interval((ServiceRef)CFArrayGetValueAtIndex(services, i));
    if (services) CFRelease(services);
}

static void on_power(void *refcon, io_service_t service, natural_t type, void *argument) {
    (void)refcon, (void)service;
    switch (type) {
    case kIOMessageCanSystemSleep:
    case kIOMessageSystemWillSleep:
        IOAllowPowerChange(power_root, (long)argument);     // 注册了就必须应答，否则睡眠要等 30 秒超时
        break;
    case kIOMessageSystemHasPoweredOn:                      // 唤醒：传感器可能重新上电，重设上报间隔、重新判定、核对屏幕
        reset_gravity();
        set_all_intervals();
        load_prefs(false);
        arm_settle(RECONFIG_SETTLE);
        break;
    default:
        break;
    }
}

static void on_term(void *context) {                    // 不复位旋转，会话切换/重启无缝衔接；只清掉"转屏中"
    (void)context;
    if (busy) publish(read_display_r(), false);
    exit(0);
}

int main(void) {
    logger = os_log_create("com.refract.rotate", "agent");
    mach_timebase_info(&timebase);
    load_prefs(true);
    void *sky = dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_NOW);
    set_rotation = sky ? (int (*)(uint32_t, int))dlsym(sky, "SLSSetDisplayRotation") : NULL;
    if (!set_rotation) { LOG("没有 SLSSetDisplayRotation"); return 1; }
    if (notify_register_check(NOTE, &token) != NOTIFY_STATUS_OK) { LOG("注册 %{public}s 失败", NOTE); return 1; }
    uint64_t state = 0;
    if (notify_get_state(token, &state) == NOTIFY_STATUS_OK) generation = (uint32_t)(state >> 32);   // 接着上一个实例的代数
    if (notify_register_check(ACTUAL_NOTE, &actual_token) != NOTIFY_STATUS_OK) {
        actual_token = -1;
        LOG("注册 %{public}s 失败，屏幕角度只能用 CGDisplayRotation", ACTUAL_NOTE);
    }
    if (notify_register_check(SCROLLDIR_NOTE, &scrolldir_token) != NOTIFY_STATUS_OK) scrolldir_token = -1;

    signal(SIGTERM, SIG_IGN);
    dispatch_source_t term = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler_f(term, on_term);
    dispatch_resume(term);

    // 重配置收尾定时器：重复间隔取极大值当作一次性定时器反复用（一次性的 CFRunLoopTimer 触发后会失效）
    settle_timer = CFRunLoopTimerCreate(NULL, CFAbsoluteTimeGetCurrent() + 1e9, 1e9, 0, 0, on_settle, NULL);
    CFRunLoopAddTimer(CFRunLoopGetCurrent(), settle_timer, kCFRunLoopDefaultMode);
    CFRunLoopTimerRef safety = CFRunLoopTimerCreate(NULL, CFAbsoluteTimeGetCurrent() + SAFETY_CHECK, SAFETY_CHECK, 0, 0,
                                                    on_safety, NULL);
    CFRunLoopTimerSetTolerance(safety, 10);
    CFRunLoopAddTimer(CFRunLoopGetCurrent(), safety, kCFRunLoopDefaultMode);
    fade_timer = CFRunLoopTimerCreate(NULL, CFAbsoluteTimeGetCurrent() + 1e9, 1e9, 0, 0, on_fade_timer, NULL);
    CFRunLoopAddTimer(CFRunLoopGetCurrent(), fade_timer, kCFRunLoopDefaultMode);

    // 第一次发布由 startup_check 做（马上就跑）：要在控制台会话、角度可信时才发布，不按刚起来时可能过时的
    // CGDisplayRotation 读数发布（上机：新用户会话起来时读到 R=0，画面实际是 R=90）
    startup_deadline = CFAbsoluteTimeGetCurrent() + STARTUP_MAX;
    CFRunLoopTimerSetNextFireDate(settle_timer, CFAbsoluteTimeGetCurrent());
    CGDisplayRegisterReconfigurationCallback(on_reconfig, NULL);
    CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), &scrolldir_token, on_scroll_direction,
                                    CFSTR("SwipeScrollDirectionDidChangeNotification"), NULL,
                                    CFNotificationSuspensionBehaviorDeliverImmediately);
    int config_token;
    if (notify_register_dispatch(CONFIG_NOTE, &config_token, dispatch_get_main_queue(), ^(int t) {
            (void)t;
            on_config();
        }) != NOTIFY_STATUS_OK)
        LOG("注册 %{public}s 失败，偏好改动要等唤醒、转屏或 30 秒核对时才读到", CONFIG_NOTE);

    IONotificationPortRef power_port = NULL;
    io_object_t power_notifier = 0;
    power_root = IORegisterForSystemPower(NULL, &power_port, on_power, &power_notifier);
    if (power_root) CFRunLoopAddSource(CFRunLoopGetCurrent(), IONotificationPortGetRunLoopSource(power_port), kCFRunLoopDefaultMode);
    else LOG("IORegisterForSystemPower 失败，唤醒后不重设传感器");

    int interval = REPORT_INTERVAL_US, page = 0xff00, usage = 3;
    report_interval = CFNumberCreate(NULL, kCFNumberIntType, &interval);
    CFNumberRef p = CFNumberCreate(NULL, kCFNumberIntType, &page), u = CFNumberCreate(NULL, kCFNumberIntType, &usage);
    const void *keys[2] = {CFSTR("PrimaryUsagePage"), CFSTR("PrimaryUsage")}, *values[2] = {p, u};
    CFDictionaryRef matching = CFDictionaryCreate(NULL, keys, values, 2, &kCFTypeDictionaryKeyCallBacks,
                                                  &kCFTypeDictionaryValueCallBacks);
    CFRelease(p), CFRelease(u);
    hid = IOHIDEventSystemClientCreateWithType(NULL, 1, NULL);
    if (!hid) { LOG("建 HID 事件客户端失败"); return 1; }
    IOHIDEventSystemClientSetMatching(hid, matching);
    CFRelease(matching);
    register_matching = (void (*)(ClientRef, ServiceAdded, void *, void *))dlsym(
        RTLD_DEFAULT, "IOHIDEventSystemClientRegisterDeviceMatchingCallback");
    if (register_matching) register_matching(hid, on_service, NULL, NULL);
    else LOG("没有 IOHIDEventSystemClientRegisterDeviceMatchingCallback，传感器晚于代理出现时要等唤醒才设上报间隔");
    IOHIDEventSystemClientScheduleWithRunLoop(hid, CFRunLoopGetCurrent(), kCFRunLoopDefaultMode);
    set_all_intervals();
    IOHIDEventSystemClientRegisterEventCallback(hid, on_event, NULL, NULL);

    // 过渡遮罩：FadeEnabled 启动时为 NO 就不碰 AppKit，主循环与加遮罩前相同
    overlay_ready = prefs.fade && overlay_init();
    if (!overlay_ready) {
        if (prefs.fade) LOG("建遮罩失败，转屏直接切换");
        else LOG("FadeEnabled=NO，转屏直接切换");
        CFRunLoopRun();
        return 0;
    }
    watchdog = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0));
    dispatch_source_set_event_handler_f(watchdog, on_watchdog);
    dispatch_source_set_timer(watchdog, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
    dispatch_resume(watchdog);
    overlay_run();                                      // [NSApp run]：同一个主运行循环，上面的定时器与事件源照常触发
    return 0;
}
