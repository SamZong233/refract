// refract-homed：iPad 的 Home 键与电源键（顶部按钮）在 macOS 里的动作（LaunchAgent，LoginWindow 与 Aqua 会话各一个）。
//
// 按键怎么到用户态：内核（iPadOS 15.8.8）的 AppleM68Buttons 驱动设备树 /buttons（button-names = hold、menu、voldown、
// volup、halleffect…），每个键按下、松开各发一笔 IOHIDEvent 键盘事件（vtable 0x740 dispatchKeyboardEvent）：
//   hold（电源键）= 消费类页 0x0C / 0x30（Power），menu（Home 键）= 0x0C / 0x40（Menu），音量 = 0x0C / 0xE9、0xEA。
// macOS 的 HID 事件系统（宿主是 WindowServer）照常收到这些事件，但 Menu 在 macOS 上没有对应动作，Power 实测也不触发
// 睡眠。本程序只"旁听"：IOHIDEventSystemClient（监听类型）只匹配这一个服务，按时间分类后自己做动作；
// 不拦截、不改写事件，系统与其他客户端（按键唤醒、Touch ID 解锁）照常收到。没有按键时不被唤醒（无定时器、不轮询）。
//
// Home 键（只在桌面：已登录、在控制台、没锁屏、没有屏保、设置助理已完成、屏幕亮着）：
//   单击 = 显示桌面（再按一次恢复窗口），等 DoubleWindow 秒确认不是双击才做（双击动作设为 none 时松开立即做）；
//   双击 = 调度中心；按住 LongPress 秒 = 启动台（按住期间到点就做，不等松开）。
//   动作经 Dock 的私有通知 CoreDockSendNotification（dlsym）；拿不到时调度中心/启动台改为打开对应的 .app，
//   显示桌面改为发 F11（系统默认快捷键）。
// 电源键（登录窗口、锁屏、设置助理、桌面都管；屏幕熄灭或刚唤醒时不管，按键唤醒照旧）：
//   短按（松开时按住不到 ShortMax 秒）= 锁屏并让系统睡眠（IOPMSleepSystem，失败时请 loginwindow 睡眠）；
//   按住 LongPress 秒 = 弹出"重新启动/睡眠/关机"对话框（给 loginwindow 发 'rrst'），从不直接关机；
//   两者之间松开：什么都不做。
// Home 与电源键同时按（组合键）= 截屏（只在桌面；发 ⌘⇧3），两边的单键动作都作废。
// 防重复：macOS 若自己也对电源键起了反应（收到将睡眠通知），短按就不再做；
//   唤醒后 WAKE_GUARD 秒内按下的、或动作执行前系统刚被唤醒的，一律不做（那一下是用来唤醒的）。
// 偏好（CFPreferences，用户域优先；全局用 sudo defaults write /Library/Preferences/<域> …），每次按下时读取，改完立即生效：
//   com.refract.homebutton：Enabled（默认 YES）、SingleAction（showdesktop）、DoubleAction（missioncontrol）、
//     LongAction（launchpad）、DoubleWindow（0.3，0.15–1.0）、LongPress（0.6，0.3–3.0）、Debug（NO：每笔按键记日志）、
//     ComboScreenshot（YES：Home+电源截屏）；
//     动作可选 showdesktop、missioncontrol、appwindows（当前应用的窗口）、launchpad、none。
//   com.refract.powerbutton：Enabled（YES）、ShortAction（sleep，可选 sleep、lock、none）、LongAction（dialog，可选
//     dialog、none）、LongPress（2.0，1.0–10.0）、ShortMax（1.0，0.2–LongPress）。
//   无效值按默认处理并记日志。
// 用法：refract-homed（LaunchAgent）；refract-homed --list 列出 HID 事件系统里的服务并标出按键服务，用于上机核对。
// 编译：clang -arch arm64 -mcpu=apple-a8 -mmacosx-version-min=12.0 -fobjc-arc
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreServices/CoreServices.h>
#import <IOKit/IOKitLib.h>
#import <IOKit/pwr_mgt/IOPMLib.h>
#include <dlfcn.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <math.h>
#include <os/log.h>
#include <servers/bootstrap.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <sys/sysctl.h>
#include <sys/time.h>
#include <unistd.h>

typedef struct __IOHIDEventSystemClient *ClientRef;
typedef struct __IOHIDServiceClient *ServiceRef;
typedef struct __IOHIDEvent *EventRef;
extern ClientRef IOHIDEventSystemClientCreateWithType(CFAllocatorRef, int, CFDictionaryRef);
extern void IOHIDEventSystemClientSetMatching(ClientRef, CFDictionaryRef);
extern CFArrayRef IOHIDEventSystemClientCopyServices(ClientRef);
extern void IOHIDEventSystemClientScheduleWithRunLoop(ClientRef, CFRunLoopRef, CFStringRef);
extern void IOHIDEventSystemClientRegisterEventCallback(ClientRef, void *, void *, void *);
extern CFTypeRef IOHIDServiceClientGetRegistryID(ServiceRef);
extern CFTypeRef IOHIDServiceClientCopyProperty(ServiceRef, CFStringRef);
extern int IOHIDEventGetType(EventRef);
extern CFIndex IOHIDEventGetIntegerValue(EventRef, int);
extern uint64_t IOHIDEventGetTimeStamp(EventRef);
extern uint64_t IOHIDEventGetSenderID(EventRef);

enum { CLIENT_MONITOR = 1 };                            // kIOHIDEventSystemClientTypeMonitor：只旁听，不影响投递
enum { KEYBOARD_EVENT = 3 };                            // kIOHIDEventTypeKeyboard
enum { FIELD_PAGE = KEYBOARD_EVENT << 16, FIELD_USAGE, FIELD_DOWN };   // kIOHIDEventFieldKeyboardUsagePage/Usage/Down
enum { PAGE_CONSUMER = 0x0C, USAGE_POWER = 0x30, USAGE_MENU = 0x40 };
#define BUTTON_CLASS "AppleM68Buttons"
#define HOME_DOMAIN CFSTR("com.refract.homebutton")
#define POWER_DOMAIN CFSTR("com.refract.powerbutton")
#define SETUP_DONE "/private/var/db/.AppleSetupDone"
#define MBSETUP_UID 248                                 // _mbsetupuser：设置助理的会话
// 秒：唤醒后多久内的按下不算（是用来唤醒的那一下）；电源键短按松开后等多久再做（看 macOS 自己有没有开始睡眠）；
// 锁屏后等多久再睡（让锁屏界面先起来）；将睡眠通知多久后仍没醒来的消息就不再当作"正在睡"
static const double WAKE_GUARD = 1.5, POWER_SETTLE = 0.3, LOCK_BEFORE_SLEEP = 0.3, SLEEP_STALE = 10.0;

typedef enum { ACT_NONE, ACT_SHOW_DESKTOP, ACT_MISSION_CONTROL, ACT_APP_WINDOWS, ACT_LAUNCHPAD } HomeAction;
typedef enum { PWR_NONE, PWR_SLEEP, PWR_LOCK } PowerShort;
typedef enum { PWR_LONG_NONE, PWR_LONG_DIALOG } PowerLong;
typedef enum { SESSION_OFF, SESSION_LOGIN, SESSION_SETUP, SESSION_LOCKED, SESSION_DESKTOP } SessionKind;
enum { BTN_HOME, BTN_POWER, BTN_COUNT };

typedef struct { const char *name; int value; } Choice;
static const Choice kHomeActions[] = {{"none", ACT_NONE}, {"showdesktop", ACT_SHOW_DESKTOP},
                                      {"missioncontrol", ACT_MISSION_CONTROL}, {"appwindows", ACT_APP_WINDOWS},
                                      {"launchpad", ACT_LAUNCHPAD}, {NULL, 0}};
static const Choice kPowerShort[] = {{"none", PWR_NONE}, {"sleep", PWR_SLEEP}, {"lock", PWR_LOCK}, {NULL, 0}};
static const Choice kPowerLong[] = {{"none", PWR_LONG_NONE}, {"dialog", PWR_LONG_DIALOG}, {NULL, 0}};

typedef struct {
    BOOL enabled, debug;
    int single, dbl, hold;                              // HomeAction
    double dbl_window, long_press;
} HomeConfig;

typedef struct {
    BOOL enabled;
    int shrt, hold;                                     // PowerShort / PowerLong
    double long_press, short_max;
} PowerConfig;

typedef struct {
    BOOL down;                                          // 正按着
    BOOL ignored;                                       // 这一下不处理（熄屏/刚唤醒/会话不对/关掉了），直到松开
    BOOL consumed;                                      // 已做过动作（长按到点）或被组合键作废，松开时不再做
    double down_ts;                                     // 按下的 HID 时间戳（秒）
    double down_at;                                     // 按下时的墙钟（CFAbsoluteTime），与唤醒时刻比较
    unsigned gen;                                       // 每次按下加一：过期的延时动作据此作废
} Press;

static os_log_t logger;
static uint64_t button_sender;                          // AppleM68Buttons 的注册表 ID（= 事件的 SenderID）
static Press press[BTN_COUNT];
static HomeConfig home_cfg;                             // 本轮 Home 操作（首次按下时读的）偏好
static PowerConfig power_cfg;
static BOOL home_pending;                               // 单击已松开，正等双击窗口
static BOOL home_second;                                // 这一下是双击的第二下
static double home_last_up_ts;
static unsigned home_gen;                               // 单击延时动作的代号
static BOOL screen_locked, saver_running;
static double last_wake_at = -1e9, sleep_at;            // sleep_at：收到将睡眠的时刻，0 = 醒着
static double timebase_scale;                           // mach 时间单位 → 秒

static double now(void) { return CFAbsoluteTimeGetCurrent(); }

static double event_seconds(EventRef e) { return (double)IOHIDEventGetTimeStamp(e) * timebase_scale; }

static void after(double seconds, dispatch_block_t block) {
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(seconds * NSEC_PER_SEC)), dispatch_get_main_queue(), block);
}

// ---- 偏好 ----

static CFPropertyListRef pref_copy(CFStringRef domain, CFStringRef key) {
    return CFPreferencesCopyAppValue(key, domain);
}

static BOOL pref_bool(CFStringRef domain, CFStringRef key, BOOL fallback) {
    Boolean exists = false;
    Boolean v = CFPreferencesGetAppBooleanValue(key, domain, &exists);
    return exists ? (BOOL)v : fallback;
}

static double pref_double(CFStringRef domain, CFStringRef key, double fallback, double lo, double hi) {
    CFPropertyListRef v = pref_copy(domain, key);
    double out = fallback;
    if (v) {
        double got = NAN;
        if (CFGetTypeID(v) == CFNumberGetTypeID()) CFNumberGetValue(v, kCFNumberDoubleType, &got);
        if (isfinite(got) && got >= lo && got <= hi) out = got;
        else os_log_error(logger, "偏好 %{public}@ %{public}@ 无效（应为 %.2f–%.2f 的数），按默认 %.2f",
                          (__bridge NSString *)domain, (__bridge NSString *)key, lo, hi, fallback);
        CFRelease(v);
    }
    return out;
}

static int pref_choice(CFStringRef domain, CFStringRef key, const Choice *choices, int fallback) {
    CFPropertyListRef v = pref_copy(domain, key);
    if (!v) return fallback;
    int out = fallback;
    BOOL found = NO;
    if (CFGetTypeID(v) == CFStringGetTypeID()) {
        char buf[32];
        if (CFStringGetCString(v, buf, sizeof buf, kCFStringEncodingUTF8))
            for (const Choice *c = choices; c->name; c++)
                if (!strcasecmp(buf, c->name)) {
                    out = c->value;
                    found = YES;
                    break;
                }
    }
    if (!found)
        os_log_error(logger, "偏好 %{public}@ %{public}@ 无效，按默认处理", (__bridge NSString *)domain,
                     (__bridge NSString *)key);
    CFRelease(v);
    return out;
}

static HomeConfig read_home_config(void) {
    CFPreferencesAppSynchronize(HOME_DOMAIN);
    HomeConfig c;
    c.enabled = pref_bool(HOME_DOMAIN, CFSTR("Enabled"), YES);
    c.debug = pref_bool(HOME_DOMAIN, CFSTR("Debug"), NO);
    c.single = pref_choice(HOME_DOMAIN, CFSTR("SingleAction"), kHomeActions, ACT_SHOW_DESKTOP);
    c.dbl = pref_choice(HOME_DOMAIN, CFSTR("DoubleAction"), kHomeActions, ACT_MISSION_CONTROL);
    c.hold = pref_choice(HOME_DOMAIN, CFSTR("LongAction"), kHomeActions, ACT_LAUNCHPAD);
    c.dbl_window = pref_double(HOME_DOMAIN, CFSTR("DoubleWindow"), 0.3, 0.15, 1.0);
    c.long_press = pref_double(HOME_DOMAIN, CFSTR("LongPress"), 0.6, 0.3, 3.0);
    return c;
}

static PowerConfig read_power_config(void) {
    CFPreferencesAppSynchronize(POWER_DOMAIN);
    PowerConfig c;
    c.enabled = pref_bool(POWER_DOMAIN, CFSTR("Enabled"), YES);
    c.shrt = pref_choice(POWER_DOMAIN, CFSTR("ShortAction"), kPowerShort, PWR_SLEEP);
    c.hold = pref_choice(POWER_DOMAIN, CFSTR("LongAction"), kPowerLong, PWR_LONG_DIALOG);
    c.long_press = pref_double(POWER_DOMAIN, CFSTR("LongPress"), 2.0, 1.0, 10.0);
    c.short_max = pref_double(POWER_DOMAIN, CFSTR("ShortMax"), 1.0, 0.2, c.long_press);
    return c;
}

// ---- 会话与屏幕状态 ----

static BOOL dict_true(CFDictionaryRef d, CFStringRef key) {
    CFTypeRef v = CFDictionaryGetValue(d, key);
    return v && CFGetTypeID(v) == CFBooleanGetTypeID() && CFBooleanGetValue(v);
}

// 本进程所在会话：不在控制台（快速用户切换到别人、会话还没建好）时什么都不做，避免两个会话的代理同时动作。
// 21G115 的会话字典里没有 CGSSessionScreenIsLocked（refract-osk 实测），锁屏主要靠 loginwindow 的分布式通知；
// 前台是 loginwindow 也按锁屏算（代理在锁屏期间重启、错过通知时的兜底）。
static SessionKind session_state(void) {
    CFDictionaryRef s = CGSessionCopyCurrentDictionary();
    if (!s) return SESSION_OFF;
    BOOL on = dict_true(s, kCGSessionOnConsoleKey), done = dict_true(s, kCGSessionLoginDoneKey);
    BOOL locked = dict_true(s, CFSTR("CGSSessionScreenIsLocked"));
    CFRelease(s);
    if (!on) return SESSION_OFF;
    if (!done || getuid() == 0) return SESSION_LOGIN;
    if (getuid() == MBSETUP_UID || access(SETUP_DONE, F_OK) != 0) return SESSION_SETUP;
    if (locked || screen_locked || saver_running) return SESSION_LOCKED;
    NSString *front = NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier;
    if ([front isEqualToString:@"com.apple.loginwindow"]) return SESSION_LOCKED;
    if ([front isEqualToString:@"com.apple.SetupAssistant"]) return SESSION_SETUP;
    return SESSION_DESKTOP;
}

static BOOL sleeping(void) { return sleep_at > 0 && now() - sleep_at < SLEEP_STALE; }

// 最近一次唤醒的时刻（CFAbsoluteTime）：内核 kern.waketime（IOPMrootDomain 在唤醒路径早期就记下，按键事件到达时
// 已是新值）与 NSWorkspace 的唤醒通知（可能比按键事件晚到）取较晚者
static double last_wake(void) {
    struct timeval tv = {0, 0};
    size_t len = sizeof tv;
    double kernel = -1e9;
    if (sysctlbyname("kern.waketime", &tv, &len, NULL, 0) == 0 && len == sizeof tv && tv.tv_sec > 0)
        kernel = tv.tv_sec + tv.tv_usec / 1e6 - kCFAbsoluteTimeIntervalSince1970;
    return fmax(kernel, last_wake_at);
}

// 按下这一刻能不能处理：屏幕亮着、不在睡眠过程中、离上次唤醒已超过 WAKE_GUARD
static BOOL awake_for_press(void) {
    return !CGDisplayIsAsleep(CGMainDisplayID()) && !sleeping() && now() - last_wake() >= WAKE_GUARD;
}

// 延时动作真正执行前再核对一次：按下之后（含按下前 WAKE_GUARD 内）系统被唤醒过，说明这一下是唤醒键，不做
static BOOL still_valid(const Press *p) {
    return awake_for_press() && last_wake() < p->down_at - WAKE_GUARD;
}

// ---- 动作 ----

static void post_key(CGKeyCode key, CGEventFlags flags) {
    CGEventSourceRef src = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
    CGEventRef dn = CGEventCreateKeyboardEvent(src, key, true), up = CGEventCreateKeyboardEvent(src, key, false);
    if (dn && up) {
        CGEventSetFlags(dn, flags);
        CGEventSetFlags(up, flags);
        CGEventPost(kCGHIDEventTap, dn);
        CGEventPost(kCGHIDEventTap, up);
    }
    if (dn) CFRelease(dn);
    if (up) CFRelease(up);
    if (src) CFRelease(src);
}

static BOOL open_app(NSString *path) {
    NSURL *url = [NSURL fileURLWithPath:path];
    if (![NSFileManager.defaultManager fileExistsAtPath:path]) return NO;
    NSWorkspaceOpenConfiguration *cfg = [NSWorkspaceOpenConfiguration configuration];
    cfg.activates = YES;
    [NSWorkspace.sharedWorkspace openApplicationAtURL:url configuration:cfg
                                    completionHandler:^(NSRunningApplication *app, NSError *err) {
        (void)app;
        if (err) os_log_error(logger, "打开 %{public}@ 失败：%{public}@", path, err.localizedDescription);
    }];
    return YES;
}

static void run_home(int action) {
    typedef void (*DockSend)(CFStringRef, void *);
    static DockSend dock_send;
    static BOOL resolved;
    if (!resolved) {
        resolved = YES;
        void *as = dlopen("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices", RTLD_LAZY);
        dock_send = (DockSend)dlsym(as ? as : RTLD_DEFAULT, "CoreDockSendNotification");
        if (!dock_send) os_log_error(logger, "没有 CoreDockSendNotification，改用打开应用/快捷键");
    }
    CFStringRef note = NULL;
    switch (action) {
        case ACT_SHOW_DESKTOP: note = CFSTR("com.apple.showdesktop.awake"); break;
        case ACT_MISSION_CONTROL: note = CFSTR("com.apple.expose.awake"); break;
        case ACT_APP_WINDOWS: note = CFSTR("com.apple.expose.front.awake"); break;
        case ACT_LAUNCHPAD: note = CFSTR("com.apple.launchpad.toggle"); break;
        default: return;
    }
    if (dock_send) {
        dock_send(note, NULL);
        return;
    }
    // 后备：调度中心、启动台各有一个只发同一通知的 .app；显示桌面、应用窗口用系统默认快捷键（F11、⌃↓）
    switch (action) {
        case ACT_SHOW_DESKTOP: post_key(103, 0); break;                                   // kVK_F11
        case ACT_MISSION_CONTROL:
            if (!open_app(@"/System/Applications/Mission Control.app")) post_key(126, kCGEventFlagMaskControl);
            break;
        case ACT_APP_WINDOWS: post_key(125, kCGEventFlagMaskControl); break;              // ⌃↓
        case ACT_LAUNCHPAD: open_app(@"/System/Applications/Launchpad.app"); break;
    }
}

// 给 loginwindow 发苹果事件（QA1134 的做法：发给系统进程）；'rrst' = 重新启动/睡眠/关机对话框，'slep' = 睡眠
static OSStatus send_loginwindow(AEEventID event) {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    ProcessSerialNumber psn = {0, kSystemProcess};
    AEAddressDesc target = {typeNull, NULL};
    OSStatus err = AECreateDesc(typeProcessSerialNumber, &psn, sizeof psn, &target);
#pragma clang diagnostic pop
    if (err != noErr) return err;
    AppleEvent ev = {typeNull, NULL};
    err = AECreateAppleEvent(kCoreEventClass, event, &target, kAutoGenerateReturnID, kAnyTransactionID, &ev);
    AEDisposeDesc(&target);
    if (err != noErr) return err;
    err = AESendMessage(&ev, NULL, kAENoReply, kAEDefaultTimeout);
    AEDisposeDesc(&ev);
    return err;
}

static void lock_screen(void) {
    typedef int (*LockFn)(void);
    static LockFn lock;
    static BOOL resolved;
    if (!resolved) {
        resolved = YES;
        void *login = dlopen("/System/Library/PrivateFrameworks/login.framework/Versions/A/login", RTLD_LAZY);
        lock = login ? (LockFn)dlsym(login, "SACLockScreenImmediate") : NULL;
    }
    if (lock) lock();
    else os_log_error(logger, "没有 SACLockScreenImmediate，不锁屏（睡眠后按\"唤醒后需要密码\"的设置）");
}

static void sleep_system(void) {
    if (sleeping()) return;                             // 已经在睡（macOS 自己的反应或上一次按键）
    io_connect_t pm = IOPMFindPowerManagement(kIOMainPortDefault);
    IOReturn r = pm ? IOPMSleepSystem(pm) : kIOReturnNotFound;
    if (pm) IOServiceClose(pm);
    if (r == kIOReturnSuccess) return;
    // 根域只放行控制台用户与 root；都不是时请 loginwindow 代为睡眠
    OSStatus err = send_loginwindow('slep');
    os_log_error(logger, "IOPMSleepSystem 失败 0x%x，改请 loginwindow 睡眠：%d", r, (int)err);
}

static void run_power_short(int action) {
    SessionKind s = session_state();
    if (s == SESSION_OFF || action == PWR_NONE) return;
    BOOL lock = s == SESSION_DESKTOP;                   // 登录窗口、设置助理没有可锁的；已锁屏的不用再锁
    if (lock) lock_screen();
    if (action == PWR_SLEEP) {
        os_log(logger, "电源键短按：%{public}s睡眠", lock ? "锁屏并" : "");
        if (lock) after(LOCK_BEFORE_SLEEP, ^{ sleep_system(); });
        else sleep_system();
    } else {
        os_log(logger, "电源键短按：锁屏");
    }
}

static void run_power_long(void) {
    if (session_state() == SESSION_OFF) return;
    OSStatus err = send_loginwindow('rrst');
    if (err != noErr) os_log_error(logger, "请 loginwindow 弹关机对话框失败：%d", (int)err);
    else os_log(logger, "电源键长按：关机对话框");
}

// ---- Home 键 ----

static void cancel_home_pending(void) {
    home_pending = NO;
    home_second = NO;
    home_gen++;
}

static void home_do(const Press *p, int action, const char *what) {
    if (action == ACT_NONE) return;
    if (!still_valid(p) || session_state() != SESSION_DESKTOP) return;
    if (home_cfg.debug) os_log(logger, "Home %{public}s → 动作 %d", what, action);
    run_home(action);
}

static void home_down(Press *p) {
    // 双击的第二下：本轮偏好沿用第一下读的，不计长按，松开时做双击动作
    if (home_pending && p->down_ts - home_last_up_ts <= home_cfg.dbl_window) {
        home_pending = NO;
        home_gen++;                                     // 作废等着的单击
        home_second = YES;
        return;
    }
    cancel_home_pending();
    home_cfg = read_home_config();
    if (!home_cfg.enabled || session_state() != SESSION_DESKTOP) {
        p->ignored = YES;
        return;
    }
    if (home_cfg.hold == ACT_NONE) return;
    unsigned gen = p->gen;
    after(home_cfg.long_press, ^{
        Press *q = &press[BTN_HOME];
        if (!q->down || q->gen != gen || q->ignored || q->consumed) return;
        q->consumed = YES;
        home_do(q, home_cfg.hold, "长按");
    });
}

static void home_up(Press *p, double ts) {
    if (p->ignored || p->consumed) {
        home_second = NO;
        return;
    }
    if (home_second) {
        home_second = NO;
        home_do(p, home_cfg.dbl, "双击");
        return;
    }
    if (home_cfg.hold != ACT_NONE && ts - p->down_ts >= home_cfg.long_press) {   // 系统卡顿、定时器没赶上：按时间戳补判
        home_do(p, home_cfg.hold, "长按");
        return;
    }
    if (home_cfg.dbl == ACT_NONE) {                     // 没有双击动作就不必等
        home_do(p, home_cfg.single, "单击");
        return;
    }
    home_pending = YES;
    home_last_up_ts = ts;
    unsigned gen = ++home_gen;
    Press snapshot = *p;
    after(home_cfg.dbl_window, ^{
        if (!home_pending || home_gen != gen) return;
        home_pending = NO;
        home_do(&snapshot, home_cfg.single, "单击");
    });
}

// ---- 电源键 ----

static void power_down(Press *p) {
    power_cfg = read_power_config();
    if (!power_cfg.enabled || session_state() == SESSION_OFF) {
        p->ignored = YES;
        return;
    }
    if (power_cfg.hold == PWR_LONG_NONE) return;
    unsigned gen = p->gen;
    after(power_cfg.long_press, ^{
        Press *q = &press[BTN_POWER];
        if (!q->down || q->gen != gen || q->ignored || q->consumed || !still_valid(q)) return;
        q->consumed = YES;
        run_power_long();
    });
}

static void power_up(Press *p, double ts) {
    if (p->ignored || p->consumed) return;
    double held = ts - p->down_ts;
    if (held > power_cfg.short_max) {                   // 比短按长、比长按短：不做（长按定时器若没赶上也不补做，免得误关）
        os_log(logger, "电源键按了 %.2f 秒，介于短按与长按之间，不做动作", held);
        return;
    }
    if (power_cfg.shrt == PWR_NONE) return;
    Press snapshot = *p;
    int action = power_cfg.shrt;
    after(POWER_SETTLE, ^{
        // macOS 自己已经开始睡眠（它也认电源键了）、或这一下是唤醒键：不再做，免得睡两次/刚醒又睡
        if (sleep_at >= snapshot.down_at - WAKE_GUARD || !still_valid(&snapshot)) return;
        run_power_short(action);
    });
}

// ---- 事件 ----

static void on_button(int b, BOOL down, double ts) {
    Press *p = &press[b], *other = &press[1 - b];
    if (down) {
        if (p->down) return;                            // 自动重复的按下
        *p = (Press){.down = YES, .down_ts = ts, .down_at = now(), .gen = p->gen + 1};
        if (other->down) {                              // 组合键（同 iPad：Home+电源 = 截屏）：两边的单键动作都作废
            p->consumed = other->consumed = YES;
            cancel_home_pending();
            // 只在桌面、屏幕亮着时截屏：发 ⌘⇧3，由系统截图（存桌面、带快门声和缩略图，同 Mac 的快捷键设置）。
            // 按住不放到 10 秒的强制重启由固件处理，不受影响
            if (pref_bool(HOME_DOMAIN, CFSTR("ComboScreenshot"), YES) && awake_for_press() &&
                session_state() == SESSION_DESKTOP) {
                post_key(0x14 /* kVK_ANSI_3 */, kCGEventFlagMaskCommand | kCGEventFlagMaskShift);
                os_log(logger, "Home 与电源键同时按下：截屏");
            } else {
                os_log(logger, "Home 与电源键同时按下，忽略");
            }
            return;
        }
        if (!awake_for_press()) {                       // 熄屏、睡眠中、刚唤醒：这一下只是唤醒，系统照常处理
            p->ignored = YES;
            if (b == BTN_HOME) cancel_home_pending();
            return;
        }
        if (b == BTN_HOME) home_down(p);
        else power_down(p);
    } else {
        if (!p->down) return;                           // 没见过按下（按下时还在睡）
        p->down = NO;
        if (b == BTN_HOME) home_up(p, ts);
        else power_up(p, ts);
    }
}

static void on_event(void *target, void *refcon, void *service, EventRef event) {
    (void)target; (void)refcon; (void)service;
    if (IOHIDEventGetType(event) != KEYBOARD_EVENT) return;
    if (button_sender && IOHIDEventGetSenderID(event) != button_sender) return;
    CFIndex page = IOHIDEventGetIntegerValue(event, FIELD_PAGE), usage = IOHIDEventGetIntegerValue(event, FIELD_USAGE);
    BOOL down = IOHIDEventGetIntegerValue(event, FIELD_DOWN) != 0;
    if (home_cfg.debug || pref_bool(HOME_DOMAIN, CFSTR("Debug"), NO))
        os_log(logger, "按键 页 0x%lx 用途 0x%lx %{public}s", (long)page, (long)usage, down ? "按下" : "松开");
    if (page != PAGE_CONSUMER) return;
    if (usage == USAGE_MENU) on_button(BTN_HOME, down, event_seconds(event));
    else if (usage == USAGE_POWER) on_button(BTN_POWER, down, event_seconds(event));
}

// ---- 启动 ----

static uint64_t registry_id(ServiceRef service) {
    CFTypeRef number = IOHIDServiceClientGetRegistryID(service);
    uint64_t v = 0;
    if (number && CFGetTypeID(number) == CFNumberGetTypeID()) CFNumberGetValue(number, kCFNumberSInt64Type, &v);
    return v;
}

static uint64_t find_button_service(void) {
    io_service_t s = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(BUTTON_CLASS));
    uint64_t rid = 0;
    if (s) {
        IORegistryEntryGetRegistryEntryID(s, &rid);
        IOObjectRelease(s);
    }
    return rid;
}

static CFDictionaryRef pair_dict(CFStringRef page_key, CFTypeRef page, CFStringRef usage_key, CFTypeRef usage) {
    const void *k[] = {page_key, usage_key}, *v[] = {page, usage};
    return CFDictionaryCreate(NULL, k, v, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
}

// 事件系统客户端的服务匹配，依次试：0 = 按驱动类名（IOClass）；1 = 按驱动在注册表里登记的主用途
// （PrimaryUsagePage/PrimaryUsage）；2 = 按设备用途"消费类控制"（0x0C/0x01）。都只是缩小范围（不收触摸等高频事件），
// 回调里还会按 SenderID 只认按键服务。返回 NULL 表示这一种拿不到。
static CFDictionaryRef matching_dict(int kind) {
    if (kind == 0) {
        const void *k[] = {CFSTR("IOClass")}, *v[] = {CFSTR(BUTTON_CLASS)};
        return CFDictionaryCreate(NULL, k, v, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    }
    if (kind == 1) {
        io_service_t s = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(BUTTON_CLASS));
        if (!s) return NULL;
        CFTypeRef page = IORegistryEntryCreateCFProperty(s, CFSTR("PrimaryUsagePage"), NULL, 0);
        CFTypeRef usage = IORegistryEntryCreateCFProperty(s, CFSTR("PrimaryUsage"), NULL, 0);
        IOObjectRelease(s);
        CFDictionaryRef d = page && usage ? pair_dict(CFSTR("PrimaryUsagePage"), page, CFSTR("PrimaryUsage"), usage) : NULL;
        if (page) CFRelease(page);
        if (usage) CFRelease(usage);
        return d;
    }
    int page = PAGE_CONSUMER, usage = 1;
    CFNumberRef p = CFNumberCreate(NULL, kCFNumberIntType, &page), u = CFNumberCreate(NULL, kCFNumberIntType, &usage);
    CFDictionaryRef d = pair_dict(CFSTR("DeviceUsagePage"), p, CFSTR("DeviceUsage"), u);
    CFRelease(p);
    CFRelease(u);
    return d;
}

// 匹配到的服务里有没有按键服务
static BOOL client_has_buttons(ClientRef client) {
    CFArrayRef services = IOHIDEventSystemClientCopyServices(client);
    BOOL found = NO;
    for (CFIndex i = 0, n = services ? CFArrayGetCount(services) : 0; i < n && !found; i++)
        found = registry_id((ServiceRef)CFArrayGetValueAtIndex(services, i)) == button_sender;
    if (services) CFRelease(services);
    return found;
}

static void print_property(ServiceRef s, CFStringRef key) {
    CFTypeRef v = IOHIDServiceClientCopyProperty(s, key);
    if (!v) return;
    CFStringRef desc = CFCopyDescription(v);
    char buf[160] = "";
    CFStringGetCString(desc, buf, sizeof buf, kCFStringEncodingUTF8);
    printf("  %s=%s", CFStringGetCStringPtr(key, kCFStringEncodingUTF8) ?: "?", buf);
    CFRelease(desc);
    CFRelease(v);
}

// --list：列出 HID 事件系统里的全部服务（上机核对按键服务在不在、用途是什么）
static int list_services(void) {
    button_sender = find_button_service();
    printf("%s 注册表 ID：0x%llx%s\n", BUTTON_CLASS, (unsigned long long)button_sender,
           button_sender ? "" : "（IOKit 里没有）");
    ClientRef client = IOHIDEventSystemClientCreateWithType(kCFAllocatorDefault, CLIENT_MONITOR, NULL);
    if (!client) {
        printf("建不了 HID 事件系统客户端\n");
        return 1;
    }
    CFArrayRef services = IOHIDEventSystemClientCopyServices(client);
    for (CFIndex i = 0, n = services ? CFArrayGetCount(services) : 0; i < n; i++) {
        ServiceRef s = (ServiceRef)CFArrayGetValueAtIndex(services, i);
        uint64_t rid = registry_id(s);
        printf("%s0x%llx", rid == button_sender ? "* " : "  ", (unsigned long long)rid);
        print_property(s, CFSTR("IOClass"));
        print_property(s, CFSTR("PrimaryUsagePage"));
        print_property(s, CFSTR("PrimaryUsage"));
        printf("\n");
    }
    if (services) CFRelease(services);
    CFRelease(client);
    return 0;
}

static void on_distributed(CFNotificationCenterRef center, void *observer, CFNotificationName name, const void *object,
                           CFDictionaryRef info) {
    (void)center; (void)observer; (void)object; (void)info;
    if (CFEqual(name, CFSTR("com.apple.screenIsLocked"))) screen_locked = YES;
    else if (CFEqual(name, CFSTR("com.apple.screenIsUnlocked"))) screen_locked = NO;
    else if (CFEqual(name, CFSTR("com.apple.screensaver.didstart"))) saver_running = YES;
    else if (CFEqual(name, CFSTR("com.apple.screensaver.didstop"))) saver_running = NO;
    if (screen_locked || saver_running) cancel_home_pending();
}

static void observe(void) {
    NSNotificationCenter *ws = NSWorkspace.sharedWorkspace.notificationCenter;
    [ws addObserverForName:NSWorkspaceWillSleepNotification object:nil queue:nil usingBlock:^(NSNotification *n) {
        (void)n;
        sleep_at = now();
        cancel_home_pending();
    }];
    for (NSNotificationName name in @[NSWorkspaceDidWakeNotification, NSWorkspaceScreensDidWakeNotification])
        [ws addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *n) {
            (void)n;
            sleep_at = 0;
            last_wake_at = now();
        }];
    [ws addObserverForName:NSWorkspaceScreensDidSleepNotification object:nil queue:nil usingBlock:^(NSNotification *n) {
        (void)n;
        cancel_home_pending();
    }];
    // 锁屏、屏保：loginwindow / 屏保引擎发的分布式通知（同 refract-osk）。用 CF 接口并要求立即投递，不被挂起
    CFNotificationCenterRef dnc = CFNotificationCenterGetDistributedCenter();
    const CFStringRef names[] = {CFSTR("com.apple.screenIsLocked"), CFSTR("com.apple.screenIsUnlocked"),
                                 CFSTR("com.apple.screensaver.didstart"), CFSTR("com.apple.screensaver.didstop")};
    for (size_t i = 0; i < sizeof names / sizeof names[0]; i++)
        CFNotificationCenterAddObserver(dnc, NULL, on_distributed, names[i], NULL,
                                        CFNotificationSuspensionBehaviorDeliverImmediately);
}

int main(int argc, char **argv) {
    @autoreleasepool {
        logger = os_log_create("com.refract.homed", "buttons");
        mach_timebase_info_data_t tb;
        mach_timebase_info(&tb);
        timebase_scale = (double)tb.numer / tb.denom / 1e9;
        if (argc > 1 && !strcmp(argv[1], "--list")) return list_services();

        button_sender = find_button_service();
        if (!button_sender) {
            os_log_error(logger, "IOKit 里没有 %{public}s（不是 iPad 的按键驱动），退出", BUTTON_CLASS);
            return 0;                                   // 退出码 0：launchd 不再拉起
        }
        // 会话还没建好（开机早期）时连 WindowServer 会被拒：非零退出，由 launchd 稍后重新拉起
        mach_port_t wsport;
        if (bootstrap_look_up(bootstrap_port, "com.apple.windowserver.active", &wsport) != KERN_SUCCESS) {
            sleep(5);
            return 1;
        }
        ClientRef client = NULL;
        for (int kind = 0; kind < 3 && !client; kind++) {
            CFDictionaryRef match = matching_dict(kind);
            if (!match) continue;
            client = IOHIDEventSystemClientCreateWithType(kCFAllocatorDefault, CLIENT_MONITOR, NULL);
            if (client) IOHIDEventSystemClientSetMatching(client, match);
            CFRelease(match);
            if (!client) break;
            if (!client_has_buttons(client)) {
                CFRelease(client);
                client = NULL;
            } else if (kind) {
                os_log(logger, "按 IOClass 匹配不到按键服务，改用第 %d 种匹配", kind);
            }
        }
        if (!client) {                                  // 驱动在但事件系统里还没有（WindowServer 刚起来）：稍后重来
            os_log_error(logger, "HID 事件系统里找不到按键服务（注册表 ID 0x%llx），稍后重试",
                         (unsigned long long)button_sender);
            sleep(5);
            return 1;
        }
        IOHIDEventSystemClientRegisterEventCallback(client, on_event, NULL, NULL);
        IOHIDEventSystemClientScheduleWithRunLoop(client, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
        observe();
        os_log(logger, "已监听按键服务 0x%llx（Home = 0x0C/0x40，电源键 = 0x0C/0x30）",
               (unsigned long long)button_sender);
        CFRunLoopRun();
    }
    return 0;
}
