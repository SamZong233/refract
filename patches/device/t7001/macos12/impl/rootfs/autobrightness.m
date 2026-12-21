// refract-autobrightnessd：亮度下限 + 可选的自动亮度（LaunchAgent，LoginWindow 与 Aqua 会话各一个）。
//
// 1) 亮度下限（始终工作）：macOS 的亮度滑块拉到 0 时 CoreBrightness 会把背光关掉（Mac 上就是这样），iPad 没有
//    亮度键，屏幕黑了就看不见滑块、找不回来。监听 DisplayServices 的亮度变化通知（事件驱动），低于下限就拉回：
//    - 有 DisplayServicesGet/SetLinearBrightness（线性亮度，按亮度比例）时，下限 = FloorNits / 最大 nits，
//      最大 nits 取设备树 /backlight 的 LmaxProduct（16.16，J81 为 400 nits；LminProduct 为 4 nits）；
//    - 滑块值另有 FloorSlider 下限（有线性接口时 0.01，只为不落到正 0；没有时默认 0.05）。
//    没有亮度变化通知接口时退回每 2 秒查一次（容差 1 秒，系统可合并唤醒），并写日志。
//    - 下限检查从不因为"刚是自己设的"而跳过（自己设后 OURS_WINDOW 内用户照样能拖到 0）；只是两次拉回至少隔
//      FLOOR_RETRY（CoreBrightness 渐变途中的读数不会引来连发），被限速的那次和忽略窗口结束时各有定时器补查；
//    - 下限按 float 存、按 float 比较并留 FLOOR_EPS 容差（亮度接口按 float 存取，(float)0.01 < 0.01，按 double
//      比较会永远"低于下限"而无限拉回）；读数已贴近下限却仍判低（量化）时，连续拉回的间隔翻倍到 FLOOR_BACKOFF_MAX；
//      拉回日志 FLOOR_LOG_GAP 秒内只记一条；
//    - 暂停（系统睡眠）或显示器睡眠时不拉；唤醒后 WAKE_QUIET 内系统在恢复亮度，等它结束再补查；
//      唤醒通知顺序不巧时暂停可能解除不了：亮度变化或补查定时器触发时，屏幕亮着且系统不在睡眠过程中就自动按唤醒处理；
//    - 系统在睡眠前把屏幕变暗时也不拉：此时用户已 IDLE_DIM 秒没有任何输入（拖滑块、按键都会有输入），
//      先定时复查（DIM_POLL 起，推迟越久间隔越长，翻倍到 DIM_POLL_MAX；两次复查之间有过输入就从 DIM_POLL 重来），
//      等用户重新操作、再过 RESTORE_GRACE 系统仍没把亮度恢复到下限以上时才拉回。
// 2) 自动亮度（--auto，或偏好 Auto=YES）：
//    - 环境光：IOHIDEventSystemClient 匹配 PrimaryUsagePage 0xff00 / PrimaryUsage 4（环境光传感器），
//      ReportInterval 1 s，事件回调驱动，不轮询；找不到传感器就不做自动（下限照常）；
//    - 滤波：ln(lux+1) 上做指数平滑，变亮 τ=3 s、变暗 τ=5 s（先亮后暗）；滤波后的照度与上次采用的照度差超过
//      ±15% 才重算目标（迟滞），避免来回抖；
//    - 曲线：滑块值 = 0.15 + 0.25·log10(lux+1) + 用户偏移，夹在 [下限, 1]（滑块本身已是感知刻度，
//      对数照度线性映射到滑块即对数域曲线；约 1 lux→0.23、25→0.50、300→0.77、≥3000→1.0）；
//    - 输出走 DisplayServicesSetBrightness：系统的亮度滑块随之同步；用户自己拖滑块时记下与曲线的差作为
//      偏移（UserOffset，存偏好），之后的自动亮度都带上这个偏移。只学用户触发的变化：USER_RECENT 秒内有过输入，
//      且不在自己设亮度后的 OURS_WINDOW、唤醒后的 WAKE_QUIET 内，熄屏/暂停时也不学（系统变暗、恢复不算用户调的）；
//    - CoreBrightness 自己的"自动调节亮度"开着时（BrightnessSystemClient 的 DisplayBrightnessAuto 为真）不动，
//      免得两边抢；
//    - 系统睡眠、显示器睡眠时把 HID 客户端从运行循环摘下（不再被环境光事件唤醒），唤醒后挂回并用第一笔读数重置滤波。
// 偏好（CFPreferences，域 com.refract.autobrightness；sudo defaults write /Library/Preferences/com.refract.autobrightness …）：
//   FloorNits（默认 4，与面板 DT 的最低亮度一致）、FloorSlider、Auto（覆盖 --auto）、UserOffset（自动记录）。
// 编译：clang -arch arm64 -mcpu=apple-a8 -mmacosx-version-min=12.0 -fobjc-arc
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <IOKit/IOKitLib.h>
#include <dlfcn.h>
#include <math.h>
#include <objc/runtime.h>
#include <os/log.h>

typedef struct __IOHIDEventSystemClient *ClientRef;
typedef struct __IOHIDServiceClient *ServiceRef;
typedef struct __IOHIDEvent *EventRef;
extern ClientRef IOHIDEventSystemClientCreateWithType(CFAllocatorRef, int, CFDictionaryRef);
extern void IOHIDEventSystemClientSetMatching(ClientRef, CFDictionaryRef);
extern CFArrayRef IOHIDEventSystemClientCopyServices(ClientRef);
extern int IOHIDServiceClientSetProperty(ServiceRef, CFStringRef, CFTypeRef);
extern void IOHIDEventSystemClientScheduleWithRunLoop(ClientRef, CFRunLoopRef, CFStringRef);
extern void IOHIDEventSystemClientUnscheduleWithRunLoop(ClientRef, CFRunLoopRef, CFStringRef);
extern void IOHIDEventSystemClientRegisterEventCallback(ClientRef, void *, void *, void *);
extern int IOHIDEventGetType(EventRef);
extern CFIndex IOHIDEventGetIntegerValue(EventRef, int);

// CoreBrightness 的 BrightnessSystemClient（私有类，按名字取）；copy 开头的方法 ARC 按 +1 返回处理
@interface NSObject (RefractCoreBrightness)
- (id)copyPropertyForKey:(NSString *)key;
@end

enum { ALS_EVENT = 12 };                                // kIOHIDEventTypeAmbientLightSensor；Level 字段 = 12<<16
#define PREF_DOMAIN CFSTR("com.refract.autobrightness")
static const double TAU_UP = 3.0, TAU_DOWN = 5.0, HYSTERESIS = 0.15, OURS_WINDOW = 1.5;
static const double CURVE_BASE = 0.15, CURVE_SLOPE = 0.25, OFFSET_LIMIT = 0.5;
// 秒：两次拉回下限的最短间隔；唤醒后系统恢复亮度的时间；多久没有输入算系统变暗；变暗期间的复查间隔；
// 变暗后用户重新操作、等系统恢复亮度的时间；多久内有过输入才算用户调的亮度
static const double FLOOR_RETRY = 0.2, WAKE_QUIET = 2.0, IDLE_DIM = 10.0, DIM_POLL = 1.0, RESTORE_GRACE = 1.0;
static const double USER_RECENT = 2.0;
// 秒：变暗期间复查间隔的上限；读数贴近下限仍判低时拉回间隔的上限；拉回日志的最短间隔；
// 收到系统将睡眠后多久仍没睡着（或 DidWake 丢了）就不再当作"正在睡"
static const double DIM_POLL_MAX = 30.0, FLOOR_BACKOFF_MAX = 30.0, FLOOR_LOG_GAP = 10.0, SLEEP_STALE = 10.0;
static const float FLOOR_EPS = 1e-4f;                   // 与下限比较的容差（亮度值按 float 存取）

static int (*ds_get)(CGDirectDisplayID, float *);
static int (*ds_set)(CGDirectDisplayID, float);
static int (*ds_get_linear)(CGDirectDisplayID, float *);
static int (*ds_set_linear)(CGDirectDisplayID, float);
static int (*ds_register)(CGDirectDisplayID, const void *, CFNotificationCallback);

static os_log_t logger;
static CGDirectDisplayID display;
static float floor_slider, floor_linear;                // floor_linear 为 0 表示不按线性亮度设下限；与读数同为 float
static BOOL auto_mode;
static ClientRef als;
static BOOL als_scheduled, paused, reseed = YES;
static double log_lux, applied_log_lux = -1, last_sample, offset;
static double ours_until;                               // 自己设亮度后的忽略窗口：只跳过偏移学习，不跳过下限
static double quiet_until;                              // 唤醒后系统恢复亮度的时段
static double floor_pulled_at = -1e9;                   // 上次拉回下限的时刻
static int near_pulls;                                  // 连续几次拉回时读数已贴近下限（量化/舍入，拉了多半也不会再高）
static double floor_log_at;                             // 下一条拉回日志最早的时刻
static unsigned floor_log_skipped;                      // 限速期间没记的拉回次数
static BOOL dim_deferred;                               // 低于下限但判定为系统变暗，正等用户重新操作
static double dim_since;                                // 本轮变暗推迟（退避）的起点
static double dim_idle_seen;                            // 上次复查时的空闲秒数：这次更小说明中间有过输入
static double sleep_at;                                 // 收到系统将睡眠的时刻，0 = 醒着（DidWake 清零）
static CFRunLoopTimerRef recheck_timer;                 // 补查下限的一次性定时器（反复改触发时刻）
static double recheck_at;                               // 已排的补查时刻，0 = 没排
static float seen_slider = -1;                          // 上次设的或读到的滑块值：没变就不学偏移
static id cb_client;
static double cb_checked_at = -1e9;
static BOOL cb_auto;

static double now(void) { return CFAbsoluteTimeGetCurrent(); }

static double pref_double(CFStringRef key, double fallback) {
    CFPropertyListRef v = CFPreferencesCopyAppValue(key, PREF_DOMAIN);
    double out = fallback;
    if (v && CFGetTypeID(v) == CFNumberGetTypeID()) CFNumberGetValue(v, kCFNumberDoubleType, &out);
    if (v) CFRelease(v);
    return out;
}

static int pref_bool(CFStringRef key) {                 // -1 = 没设
    Boolean exists = false;
    Boolean v = CFPreferencesGetAppBooleanValue(key, PREF_DOMAIN, &exists);
    return exists ? v : -1;
}

// 设备树 /backlight 的 16.16 nits 属性（LmaxProduct / LminProduct）
static double dt_nits(const char *key, double fallback) {
    io_registry_entry_t entry = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/backlight");
    if (!entry) return fallback;
    CFStringRef name = CFStringCreateWithCString(NULL, key, kCFStringEncodingUTF8);
    CFTypeRef v = IORegistryEntryCreateCFProperty(entry, name, NULL, 0);
    double out = fallback;
    if (v && CFGetTypeID(v) == CFDataGetTypeID() && CFDataGetLength(v) >= 4) {
        uint32_t raw;
        memcpy(&raw, CFDataGetBytePtr(v), 4);
        if (raw) out = raw / 65536.0;
    }
    if (v) CFRelease(v);
    CFRelease(name);
    IOObjectRelease(entry);
    return out;
}

// 排一次下限补查；已排了更早的就不动（那次补查会按需要再排）
static void arm_recheck(double at) {
    if (recheck_at > 0 && recheck_at <= at) return;
    recheck_at = at;
    CFRunLoopTimerSetNextFireDate(recheck_timer, at);
}

static void mark_ours(void) {
    ours_until = now() + OURS_WINDOW;
    arm_recheck(ours_until);                            // 忽略窗口结束时补查一次下限
}

static void set_slider(double value) {
    mark_ours();
    seen_slider = (float)value;
    ds_set(display, (float)value);
}

// 用户多久没有任何输入（触摸、按键；含屏幕键盘 CGEventPost 的事件）
static double idle_seconds(void) {
    return CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType);
}

static BOOL display_off(void) { return paused || CGDisplayIsAsleep(display); }

// 低于下限就拉回。返回是否低于下限（拉回了、被限速、或推迟了都算），是则不学偏移。
// 熄屏/暂停时不拉（唤醒时 pause_all 排补查）；"刚是自己设的"不是跳过的理由。
static BOOL enforce_floor(void) {
    if (display_off()) return NO;
    float slider = 1, linear = 1;
    if (ds_get(display, &slider) != 0) return NO;
    // 全程 float 比较并留 FLOOR_EPS：设成下限后读回的值正好等于（或舍入到略低于）下限，要算"到了"
    BOOL linear_low = floor_linear > 0 && ds_get_linear && ds_set_linear && ds_get_linear(display, &linear) == 0 &&
                      linear < floor_linear - FLOOR_EPS;
    if (!linear_low && slider >= floor_slider - FLOOR_EPS) {
        dim_deferred = NO;
        near_pulls = 0;
        return NO;
    }
    double t = now();
    if (t < quiet_until) {                              // 唤醒后系统正在恢复亮度：等它恢复完再看
        arm_recheck(quiet_until);
        return YES;
    }
    double idle = idle_seconds();
    if (idle >= IDLE_DIM) {                             // 用户好一阵没操作：是系统在睡眠前变暗，不是用户拖的
        if (!dim_deferred) os_log(logger, "亮度低于下限，但用户 %.0f 秒没有操作（系统变暗），暂不拉回", IDLE_DIM);
        // 退避：复查间隔 = 已推迟的时长，夹在 [DIM_POLL, DIM_POLL_MAX]，即 1、1、2、4…30 秒；按时长算而不是按次数，
        // 期间的亮度变化通知再多也不会把间隔顶上去。刚开始推迟、或上次复查后有过输入（空闲秒数变小）就从头来
        if (!dim_deferred || idle < dim_idle_seen) dim_since = t;
        dim_idle_seen = idle;
        dim_deferred = YES;
        arm_recheck(t + fmin(fmax(t - dim_since, DIM_POLL), DIM_POLL_MAX));
        return YES;
    }
    if (dim_deferred) {                                 // 变暗后用户刚操作：系统会自己恢复亮度，给它一点时间
        dim_deferred = NO;                              // （恢复期间同唤醒后：不拉下限、不学偏移）
        quiet_until = t + RESTORE_GRACE;
        arm_recheck(quiet_until);
        return YES;
    }
    // 读数离下限不到一半（如拖到 0，屏幕可能已黑）：每次都按 FLOOR_RETRY 拉；已贴近下限却仍判低（背光量化等，
    // 拉了多半也不会再高）：连续拉回的间隔翻倍，最长 FLOOR_BACKOFF_MAX，不再每零点几秒设一次
    BOOL almost = linear_low ? linear >= floor_linear * 0.5f : slider >= floor_slider * 0.5f;
    double gap = almost && near_pulls > 0 ? fmin(ldexp(FLOOR_RETRY, near_pulls), FLOOR_BACKOFF_MAX) : FLOOR_RETRY;
    if (t < floor_pulled_at + gap) {                    // 刚拉过（渐变途中的读数）：到点再查，不连发
        arm_recheck(floor_pulled_at + gap);
        return YES;
    }
    floor_pulled_at = t;
    near_pulls = almost ? (near_pulls < 16 ? near_pulls + 1 : near_pulls) : 0;
    if (linear_low) {
        mark_ours();
        ds_set_linear(display, floor_linear);
    } else {
        set_slider(floor_slider);
    }
    if (t >= floor_log_at) {                            // 日志限速：FLOOR_LOG_GAP 秒内只记一条，带上期间没记的次数
        floor_log_at = t + FLOOR_LOG_GAP;
        if (linear_low)
            os_log(logger, "亮度低于下限（线性 %.4f < %.4f），已拉回（此前 %u 次未记）", linear, floor_linear,
                   floor_log_skipped);
        else
            os_log(logger, "亮度低于下限（滑块 %.3f < %.3f），已拉回（此前 %u 次未记）", slider, floor_slider,
                   floor_log_skipped);
        floor_log_skipped = 0;
    } else {
        floor_log_skipped++;
    }
    return YES;
}

static void pause_all(BOOL pause);

// 暂停的自愈：暂停只靠唤醒通知解除（ScreensDidWake，或 DidWake 时屏幕已亮），通知顺序不巧时会一直停在暂停，
// 下限永久失效（屏幕可能黑掉找不回来）。亮度变化或补查定时器触发时，屏幕亮着、系统又不在睡眠过程中，就按唤醒
// 处理（同样先等 WAKE_QUIET 让系统恢复亮度）。收到 WillSleep 后 SLEEP_STALE 秒内算正在睡：排一次补查到期再看。
static void heal_pause(void) {
    if (!paused || CGDisplayIsAsleep(display)) return;
    if (sleep_at > 0 && now() < sleep_at + SLEEP_STALE) {
        arm_recheck(sleep_at + SLEEP_STALE);
        return;
    }
    os_log(logger, "暂停中但屏幕亮着（唤醒通知丢了或顺序不对），恢复下限检查");
    sleep_at = 0;
    pause_all(NO);
}

static void on_recheck(CFRunLoopTimerRef timer, void *info) {
    (void)timer; (void)info;
    recheck_at = 0;
    heal_pause();
    enforce_floor();                                    // 只查下限，不学偏移（这不是一次亮度变化）
    double pending = fmax(ours_until, quiet_until);     // 被更早的补查顶掉的窗口结束补查，补排回来
    if (recheck_at == 0 && !display_off() && pending > now()) arm_recheck(pending);
}

static double curve(double ll) {                        // ll = ln(lux+1)
    return CURVE_BASE + CURVE_SLOPE * ll / M_LN10;
}

static double clamp(double v, double lo, double hi) { return v < lo ? lo : v > hi ? hi : v; }

// CoreBrightness 自己的自动亮度开着就让路（30 秒内复用上次结果，不每次都发 XPC）
static BOOL corebrightness_auto(void) {
    if (!cb_client || now() - cb_checked_at < 30) return cb_auto;
    cb_checked_at = now();
    id v = [cb_client copyPropertyForKey:@"DisplayBrightnessAuto"];
    BOOL on = [v respondsToSelector:@selector(boolValue)] && [v boolValue];
    if (on != cb_auto) os_log(logger, "CoreBrightness 自动亮度：%{public}s", on ? "开（本程序不调）" : "关");
    cb_auto = on;
    return cb_auto;
}

static void apply_auto(void) {
    if (!auto_mode || paused || CGDisplayIsAsleep(display) || corebrightness_auto()) return;
    if (applied_log_lux >= 0 && fabs(log_lux - applied_log_lux) <= log1p(HYSTERESIS)) return;
    double target = clamp(curve(log_lux) + offset, floor_slider, 1.0);
    applied_log_lux = log_lux;
    float cur = 0;
    if (ds_get(display, &cur) == 0 && fabs(cur - target) < 0.005) return;
    set_slider(target);
}

static void on_als(void *target, void *refcon, void *service, EventRef event) {
    (void)target; (void)refcon; (void)service;
    if (IOHIDEventGetType(event) != ALS_EVENT || paused) return;
    double lux = (double)IOHIDEventGetIntegerValue(event, ALS_EVENT << 16);
    if (lux < 0) return;
    double sample = log1p(lux), t = now();
    if (reseed) {
        log_lux = sample;
        applied_log_lux = -1;
        reseed = NO;
    } else {
        double tau = sample > log_lux ? TAU_UP : TAU_DOWN;
        double dt = clamp(t - last_sample, 0.05, 10.0);
        log_lux += (sample - log_lux) * (1 - exp(-dt / tau));
    }
    last_sample = t;
    apply_auto();
}

static void on_brightness_changed(void) {
    heal_pause();                                       // 屏幕亮着却还在暂停：自愈（之后 WAKE_QUIET 内由补查接手）
    if (display_off()) return;                          // 熄屏/暂停：不拉下限也不学（唤醒时补查）
    if (enforce_floor()) return;                        // 下限检查从不跳过
    if (!auto_mode || !als || cb_auto) return;
    double t = now();
    if (t < ours_until || t < quiet_until) return;      // 自己设的（含 CoreBrightness 的渐变过程）、唤醒后的恢复
    if (idle_seconds() > USER_RECENT) return;           // 最近没有输入：不是用户调的（系统变暗/恢复、别的程序）
    float cur;
    if (ds_get(display, &cur) != 0) return;
    BOOL changed = fabsf(cur - seen_slider) >= 0.005f;  // 轮询模式下没变也会走到这里
    seen_slider = cur;
    if (!changed) return;
    offset = clamp(cur - curve(log_lux), -OFFSET_LIMIT, OFFSET_LIMIT);
    applied_log_lux = log_lux;
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberDoubleType, &offset);
    CFPreferencesSetAppValue(CFSTR("UserOffset"), n, PREF_DOMAIN);
    CFPreferencesAppSynchronize(PREF_DOMAIN);
    CFRelease(n);
    os_log(logger, "用户调了亮度：滑块 %.3f，偏移 %.3f", cur, offset);
}

static void ds_callback(CFNotificationCenterRef c, void *o, CFNotificationName n, const void *obj, CFDictionaryRef info) {
    (void)c; (void)o; (void)n; (void)obj; (void)info;
    on_brightness_changed();
}

static void poll_floor(CFRunLoopTimerRef timer, void *info) {
    (void)timer; (void)info;
    on_brightness_changed();
}

static void schedule_als(BOOL on) {
    if (!als || on == als_scheduled) return;
    if (on) IOHIDEventSystemClientScheduleWithRunLoop(als, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
    else IOHIDEventSystemClientUnscheduleWithRunLoop(als, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
    als_scheduled = on;
}

static void pause_all(BOOL pause) {
    paused = pause;
    schedule_als(!pause);
    if (!pause) {                                       // 唤醒：等系统把亮度恢复完再查下限
        reseed = YES;
        dim_deferred = NO;
        quiet_until = now() + WAKE_QUIET;
        arm_recheck(quiet_until);
    }
}

static BOOL open_als(void) {
    als = IOHIDEventSystemClientCreateWithType(kCFAllocatorDefault, 1, NULL);
    if (!als) return NO;
    int page = 0xff00, usage = 4, interval = 1000000;  // 环境光传感器；1 s 一笔
    CFNumberRef p = CFNumberCreate(NULL, kCFNumberIntType, &page), u = CFNumberCreate(NULL, kCFNumberIntType, &usage);
    const void *k[2] = {CFSTR("PrimaryUsagePage"), CFSTR("PrimaryUsage")}, *v[2] = {p, u};
    CFDictionaryRef match = CFDictionaryCreate(NULL, k, v, 2, &kCFTypeDictionaryKeyCallBacks,
                                               &kCFTypeDictionaryValueCallBacks);
    IOHIDEventSystemClientSetMatching(als, match);
    CFRelease(match); CFRelease(p); CFRelease(u);
    CFArrayRef services = IOHIDEventSystemClientCopyServices(als);
    CFIndex count = services ? CFArrayGetCount(services) : 0;
    CFNumberRef iv = CFNumberCreate(NULL, kCFNumberIntType, &interval);
    for (CFIndex i = 0; i < count; i++)
        IOHIDServiceClientSetProperty((ServiceRef)CFArrayGetValueAtIndex(services, i), CFSTR("ReportInterval"), iv);
    CFRelease(iv);
    if (services) CFRelease(services);
    if (!count) {
        CFRelease(als);
        als = NULL;
        return NO;
    }
    IOHIDEventSystemClientRegisterEventCallback(als, on_als, NULL, NULL);
    schedule_als(YES);
    os_log(logger, "环境光传感器 %ld 个，自动亮度开启", (long)count);
    return YES;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        logger = os_log_create("com.refract.autobrightness", "brightness");
        void *ds = dlopen("/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices", RTLD_NOW);
        ds_get = ds ? dlsym(ds, "DisplayServicesGetBrightness") : NULL;
        ds_set = ds ? dlsym(ds, "DisplayServicesSetBrightness") : NULL;
        if (!ds_get || !ds_set) {
            os_log_error(logger, "没有 DisplayServices 亮度接口，退出");
            return 0;                                   // 退出码 0：launchd 不再拉起
        }
        ds_get_linear = dlsym(ds, "DisplayServicesGetLinearBrightness");
        ds_set_linear = dlsym(ds, "DisplayServicesSetLinearBrightness");
        ds_register = dlsym(ds, "DisplayServicesRegisterForBrightnessChangeNotifications");
        display = CGMainDisplayID();
        // 补查定时器：重复间隔取极大值当一次性定时器反复用（一次性的 CFRunLoopTimer 触发后会失效）
        recheck_timer = CFRunLoopTimerCreate(NULL, now() + 1e9, 1e9, 0, 0, on_recheck, NULL);
        CFRunLoopTimerSetTolerance(recheck_timer, 0.05);
        CFRunLoopAddTimer(CFRunLoopGetMain(), recheck_timer, kCFRunLoopCommonModes);

        double max_nits = dt_nits("LmaxProduct", 400), floor_nits = pref_double(CFSTR("FloorNits"), 4);
        BOOL linear = ds_get_linear && ds_set_linear && floor_nits > 0;
        // 下限存成 float：与亮度接口的存取精度一致，设下去、读回来、再比较都是同一个值
        floor_linear = linear ? (float)clamp(floor_nits / max_nits, 0, 0.5) : 0;
        floor_slider = (float)clamp(pref_double(CFSTR("FloorSlider"), linear ? 0.01 : 0.05), 0.0, 0.5);
        os_log(logger, "下限：%.1f nits / 最大 %.0f nits（线性 %.4f%{public}s），滑块 %.3f", floor_nits, max_nits,
               floor_linear, linear ? "" : "，无线性接口", floor_slider);

        int pref_auto = pref_bool(CFSTR("Auto"));
        BOOL want_auto = pref_auto >= 0 ? pref_auto : (argc > 1 && strcmp(argv[1], "--auto") == 0);
        offset = clamp(pref_double(CFSTR("UserOffset"), 0), -OFFSET_LIMIT, OFFSET_LIMIT);
        if (want_auto) {
            void *cb = dlopen("/System/Library/PrivateFrameworks/CoreBrightness.framework/CoreBrightness", RTLD_NOW);
            Class cls = cb ? objc_getClass("BrightnessSystemClient") : Nil;
            cb_client = cls ? [[cls alloc] init] : nil;
            auto_mode = open_als();
            if (!auto_mode) os_log(logger, "没有环境光传感器，只做亮度下限");
        }

        enforce_floor();
        if (ds_register) {
            ds_register(display, (const void *)(uintptr_t)display, ds_callback);
        } else {
            os_log(logger, "没有亮度变化通知接口，退回每 2 秒检查一次下限");
            CFRunLoopTimerRef t = CFRunLoopTimerCreate(NULL, now() + 2, 2, 0, 0, poll_floor, NULL);
            CFRunLoopTimerSetTolerance(t, 1);
            CFRunLoopAddTimer(CFRunLoopGetMain(), t, kCFRunLoopCommonModes);
        }

        NSNotificationCenter *ws = [[NSWorkspace sharedWorkspace] notificationCenter];
        [ws addObserverForName:NSWorkspaceWillSleepNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) { (void)n; sleep_at = now(); pause_all(YES); }];
        [ws addObserverForName:NSWorkspaceScreensDidSleepNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) { (void)n; pause_all(YES); }];
        // DidWake 时屏幕还没亮就先不解除，等 ScreensDidWake；那条没来也有 heal_pause 兜底
        [ws addObserverForName:NSWorkspaceDidWakeNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) {
                        (void)n;
                        sleep_at = 0;
                        if (!CGDisplayIsAsleep(display)) pause_all(NO);
                    }];
        [ws addObserverForName:NSWorkspaceScreensDidWakeNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) { (void)n; pause_all(NO); }];
        CFRunLoopRun();
    }
    return 0;
}
