// refract-winbuttons：把前台窗口三个标准按钮（关闭、最小化、缩放，即"红绿灯"）在屏幕上的位置发布给触摸插件，
// 插件把附近的点按吸到按钮上（触摸目标变大，外观不变）。LaunchAgent（Aqua 会话），每个登录会话一个。
//
// 取位置：辅助功能 API。NSWorkspace 的前台应用 → AXFocusedWindow（没有时 AXMainWindow）→ 窗口的 AXCloseButton、
// AXMinimizeButton、AXZoomButton（及 AXFullScreenButton）→ 各自的 AXPosition/AXSize，取存在且非空的那几个的外接矩形。
// 窗口没有这些按钮（无边框）、全屏、已最小化，或前台是本项目自己的进程（/usr/libexec/refract-*，屏幕键盘、遮罩等），
// 一律发 0。外接矩形大得不像三个按钮（宽 > MAX_W 或高 > MAX_H 点）时也发 0，免得应用给的怪数据让插件吸一大片。
//
// 事件驱动，空闲时不唤醒：
// - NSWorkspace：前台应用切换、应用退出、桌面空间切换、唤醒；
// - 前台应用的 AXObserver：应用元素上挂焦点窗口/主窗口变化、窗口移动/缩放/最小化/还原、应用隐藏/显示；
//   当前窗口元素上再挂销毁、移动、缩放（应用元素上的窗口移动通知在部分应用里不可靠，重复的由合并吸收）；
// - 屏幕：NSApplicationDidChangeScreenParametersNotification 与 CGDisplay 重配置回调；
// - 转屏：Darwin 通知 com.refract.display-rotation（refract-rotate 发布，格式见 rotate.c），"转屏中"（位 17）时发 0，
//   清掉后重新取，再过 ROTATION_QUIET 秒（各应用重新布局）补取一次；
// - 锁屏：分布式通知 com.apple.screenIsLocked / screenIsUnlocked（同 refract-osk），锁着时发 0；
// - 快速用户切换：本会话让出控制台时清掉自己写的值，拿回控制台时强制重写；
// - 退出（SIGTERM、exit）：清掉自己写的值。
// 拖动窗口时通知很密：收到通知后 COALESCE 秒内只取一次（取的时候清标记，之后的通知再排下一次，最后一次不会丢）；
// 合并窗口里只有当前窗口的移动通知时，只取窗口位置、把上次的按钮矩形平移过去（尺寸变了或别的通知就完整重取）。
// 锁屏与授权变化的分布式通知用 CF 接口、立即投递（本程序永远不是活跃应用，NSApplication 会把它们压着不发）。
// 前台应用卡住时 AX 调用最多等 AX_TIMEOUT 秒；取不到（应用刚启动、忙）先发 0，1 秒后重试，连续 MAX_RETRIES 次为止。
//
// 授权：需要"辅助功能"（kTCCServiceAccessibility）。程序在 TrustCache 里（平台二进制），签名带
// com.apple.private.tcc.allow = [kTCCServiceAccessibility]（同 refract-trackpadd 的 kTCCServiceListenEvent），tccd 直接
// 放行、不弹窗。AXIsProcessTrusted 为假时记一条日志、发 0，等分布式通知 com.apple.accessibility.api（授权列表变化）
// 再查；手动授权：系统偏好设置 → 安全性与隐私 → 辅助功能，加入 /usr/libexec/refract-winbuttons。
//
// 协议（插件一侧见 touch_plugin.c）：Darwin 通知 com.refract.winbuttons，notify_set_state 写 64 位状态再 notify_post。
// 状态 = x << 48 | y << 32 | 宽 << 16 | 高，四个数都是主屏（NSScreen.screens[0]，菜单栏所在、触摸屏就是它）上的
// 归一化坐标 × 65535，左上角原点、界面当前方向；0 = 没有。打包与取整照抄 refract-osk.m 的 packRegion。
// 坐标换算：AX 的 AXPosition 是全局"翻转"坐标——原点在主屏左上角、y 向下、单位为点（与 CGDisplayBounds 同一空间）；
// AppKit 全局坐标原点在主屏左下角、y 向上。主屏在两边都从 (0, 0) 起、高 H 相同，所以
//   AppKit 矩形 = (AX x, H − (AX y + 高), 宽, 高)，
// 再走 packRegion：y0 = (H − AppKit maxY) / H = AX y / H，y1 = (H − AppKit minY) / H = (AX y + 高) / H，x 不变。
// 即结果就是"AX 坐标 ÷ 主屏点数"，只是借同一个函数保证取整、裁剪、转屏判断与屏幕键盘区域完全一致。
// 转屏 90°/270° 后 AX（CoreGraphics）坐标先变、NSScreen 要等屏幕参数变化通知才换宽高：对不上时（方向不符，或
// NSScreen 与 CGDisplayBounds 尺寸不等）先发 0，等通知来了重发；180° 翻转时两边一起翻，归一化值不变。
//
// 偏好（CFPreferences，域 com.refract.winbuttons；用户域优先，全局用 sudo defaults write /Library/Preferences/…）：
//   Enabled（默认 YES）。设为 NO 后 notifyutil -p com.refract.winbuttons.config（或重新登录）：清掉位置并退出
//   （退出码 0，launchd 不再拉起）；改回 YES 后 launchctl kickstart gui/$UID/com.refract.winbuttons。
// 编译：clang -arch arm64 -mcpu=apple-a8 -mmacosx-version-min=12.0 -fobjc-arc
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <math.h>
#include <notify.h>
#include <os/log.h>
#include <signal.h>
#include <unistd.h>

#define NOTE "com.refract.winbuttons"
#define CONFIG_NOTE "com.refract.winbuttons.config"
#define PREF_DOMAIN CFSTR("com.refract.winbuttons")
#define ROTATION_NOTE "com.refract.display-rotation"    // refract-rotate 发布，格式见 rotate.c
#define ROTATION_VALID (1ULL << 16)
#define ROTATION_BUSY (1ULL << 17)
#define ROTATION_BUSY_TIMEOUT 3.0       // 秒：同插件的 BUSY_TIMEOUT，转屏代理崩溃时"转屏中"不会一直不清
#define ROTATION_QUIET 1.0              // 秒：转屏收尾后各应用还在重新布局，再补取一次
#define COALESCE 0.05                   // 秒：通知合并窗口（拖动窗口时约 20 次/秒）
#define AX_TIMEOUT 0.25f                // 秒：单次 AX 调用的最长等待（前台应用卡住时不拖住本进程）
#define RETRY_DELAY 1.0                 // 秒：取不到时的重试间隔
#define MAX_RETRIES 5
#define MAX_W 200.0                     // 点：三个按钮的外接矩形最大宽高（标准约 52 × 16）
#define MAX_H 60.0
#define SELF_PREFIX @"/usr/libexec/refract-"

static os_log_t gLog;
static int gToken = -1;
static uint64_t gPublished;             // 本进程最后写进去的值
static CGRect gButtonsAX;               // 最近一次取到的按钮外接矩形（AX 坐标），CGRectNull = 没有
static uint64_t gRotationState;
static BOOL gRotationBusy, gSessionInactive, gLocked, gStopped, gTrusted, gPending, gUntrustedLogged;
static int gRetries;
static pid_t gObservedPid;
static AXObserverRef gObserver;
static AXUIElementRef gApp;             // 观察中的前台应用
static AXUIElementRef gWindow;          // 观察中的窗口（挂销毁/移动/缩放）
// 只是窗口挪了位置时不必重取三个按钮（每次约 12 次 IPC）：按钮相对窗口的偏移不变，只取窗口位置（2 次 IPC）平移。
// gCacheValid：上次完整查询时的窗口矩形 gCachedWin 与按钮外接矩形 gButtonsAX 对得上 gWindow；
// gNeedFull：合并窗口里来过窗口移动以外的通知（或别的触发），这次要完整查询
static CGRect gCachedWin;
static BOOL gCacheValid, gNeedFull;

static void scheduleRefresh(void);
static void scheduleMove(void);

// ---- 发布（与 refract-osk.m 的区域发布同一套） ----

// 转屏 90°/270° 后插件马上按新方向映射，NSScreen 却要等屏幕参数变化通知才换宽高：对不上时先不发
static BOOL screenMatchesRotation(NSRect screen) {
    int angle = (int)(gRotationState & 0xFFFF);
    if (!(gRotationState & ROTATION_VALID) || angle >= 360 || angle % 90) return YES;
    int r = (360 - angle) % 360;            // 插件的 R：90/270 时屏幕是横的（touch_plugin.c 的 screen_size）
    BOOL wide = r == 90 || r == 270;
    return NSWidth(screen) == NSHeight(screen) || wide == (NSWidth(screen) > NSHeight(screen));
}

// 照抄 refract-osk.m 的 packRegion（另加锁屏判断，以及 NSScreen 与 CoreGraphics 主屏尺寸一致的判断：AX 坐标跟
// CoreGraphics 走，两边不一致时说明 NSScreen 还没跟上重配置）
static uint64_t packRegion(NSRect frame) {
    NSRect screen = NSScreen.screens.firstObject.frame;
    if (gLocked || gRotationBusy || NSIsEmptyRect(frame) || NSIsEmptyRect(screen) || !screenMatchesRotation(screen))
        return 0;
    CGRect cg = CGDisplayBounds(CGMainDisplayID());
    if (!CGSizeEqualToSize(cg.size, NSSizeToCGSize(screen.size))) return 0;
    NSRect r = NSIntersectionRect(frame, screen);
    if (NSIsEmptyRect(r)) return 0;
    double x0 = (NSMinX(r) - NSMinX(screen)) / NSWidth(screen), x1 = (NSMaxX(r) - NSMinX(screen)) / NSWidth(screen);
    double y0 = (NSMaxY(screen) - NSMaxY(r)) / NSHeight(screen), y1 = (NSMaxY(screen) - NSMinY(r)) / NSHeight(screen);
    // 往外取整（最多大 1/65535，约 0.03 像素），边上的触摸不会因为舍入落到区域外
    uint64_t qx0 = (uint64_t)floor(fmin(fmax(x0, 0), 1) * 65535), qy0 = (uint64_t)floor(fmin(fmax(y0, 0), 1) * 65535);
    uint64_t qx1 = (uint64_t)ceil(fmin(fmax(x1, 0), 1) * 65535), qy1 = (uint64_t)ceil(fmin(fmax(y1, 0), 1) * 65535);
    uint64_t w = qx1 > qx0 ? qx1 - qx0 : 1, h = qy1 > qy0 ? qy1 - qy0 : 1;
    return qx0 << 48 | qy0 << 32 | w << 16 | h;
}

// AX 全局坐标（主屏左上角原点、y 向下）→ AppKit 全局坐标（主屏左下角原点、y 向上）。主屏 frame 的原点恒为 (0, 0)，
// NSMaxY(主屏) 就是主屏高 H：AppKit y = H − AX maxY（推导见文件头）
static NSRect appKitRectFromAX(CGRect ax) {
    if (CGRectIsNull(ax) || CGRectIsEmpty(ax)) return NSZeroRect;
    NSRect primary = NSScreen.screens.firstObject.frame;
    return NSMakeRect(ax.origin.x, NSMaxY(primary) - CGRectGetMaxY(ax), ax.size.width, ax.size.height);
}

static BOOL token(void) {
    if (gToken >= 0) return YES;
    if (notify_register_check(NOTE, &gToken) == NOTIFY_STATUS_OK) return YES;
    gToken = -1;
    return NO;
}

// verify：不信本地缓存，读回通知状态核对（别的会话的代理可能写过）
static void publish(BOOL verify) {
    if (gSessionInactive || gStopped || !token()) return;  // 不在控制台：位置归在控制台的那个会话
    uint64_t value = packRegion(appKitRectFromAX(gButtonsAX)), current = 0;
    if (verify ? (notify_get_state(gToken, &current) == NOTIFY_STATUS_OK && current == value)
               : value == gPublished) {
        gPublished = value;
        return;
    }
    notify_set_state(gToken, value);
    notify_post(NOTE);
    gPublished = value;
}

// 只清自己写的值：快速用户切换时另一个会话的代理可能已经写了它的
static void clearIfMine(void) {
    uint64_t current = 0;
    if (gToken >= 0 && gPublished && notify_get_state(gToken, &current) == NOTIFY_STATUS_OK &&
        current == gPublished) {
        notify_set_state(gToken, 0);
        notify_post(NOTE);
    }
    gPublished = 0;
}

static void stopAndClear(void) {
    if (gStopped) return;
    clearIfMine();
    gStopped = YES;
}

// ---- 辅助功能 ----

static BOOL copyRect(AXUIElementRef el, CGRect *out, AXError *err) {
    CFTypeRef pos = NULL, size = NULL;
    CGPoint p;
    CGSize s;
    AXError e = AXUIElementCopyAttributeValue(el, kAXPositionAttribute, &pos);
    if (e == kAXErrorSuccess) e = AXUIElementCopyAttributeValue(el, kAXSizeAttribute, &size);
    BOOL ok = e == kAXErrorSuccess && pos && size && CFGetTypeID(pos) == AXValueGetTypeID() &&
              CFGetTypeID(size) == AXValueGetTypeID() && AXValueGetValue(pos, kAXValueTypeCGPoint, &p) &&
              AXValueGetValue(size, kAXValueTypeCGSize, &s) && s.width > 0 && s.height > 0;
    if (pos) CFRelease(pos);
    if (size) CFRelease(size);
    if (err && e != kAXErrorSuccess) *err = e;
    if (ok) *out = CGRectMake(p.x, p.y, s.width, s.height);
    return ok;
}

static BOOL boolAttr(AXUIElementRef el, CFStringRef name) {
    CFTypeRef v = NULL;
    BOOL on = AXUIElementCopyAttributeValue(el, name, &v) == kAXErrorSuccess && v &&
              CFGetTypeID(v) == CFBooleanGetTypeID() && CFBooleanGetValue(v);
    if (v) CFRelease(v);
    return on;
}

// 返回 +1 的元素（没有时 NULL）
static AXUIElementRef copyElement(AXUIElementRef el, CFStringRef name, AXError *err) {
    CFTypeRef v = NULL;
    AXError e = AXUIElementCopyAttributeValue(el, name, &v);
    if (err) *err = e;
    if (e != kAXErrorSuccess || !v) return NULL;
    if (CFGetTypeID(v) != AXUIElementGetTypeID()) {
        CFRelease(v);
        return NULL;
    }
    return (AXUIElementRef)v;
}

static void markUntrusted(void) {
    gTrusted = NO;
    if (!gUntrustedLogged)
        os_log_error(gLog, "没有辅助功能授权（AXIsProcessTrusted 为假），窗口按钮位置发 0；等授权变化再查");
    gUntrustedLogged = YES;
}

static const CFStringRef kWindowNotes[] = {kAXUIElementDestroyedNotification, kAXWindowMovedNotification,
                                           kAXWindowResizedNotification};

static void unwatchWindow(void) {
    gCacheValid = NO;
    if (!gWindow) return;
    for (size_t i = 0; i < sizeof kWindowNotes / sizeof *kWindowNotes; i++)
        AXObserverRemoveNotification(gObserver, gWindow, kWindowNotes[i]);   // 窗口已销毁时会失败，无妨
    CFRelease(gWindow);
    gWindow = NULL;
}

// win：借用的引用（可为 NULL）
static void watchWindow(AXUIElementRef win) {
    if (win && gWindow && CFEqual(win, gWindow)) return;
    unwatchWindow();
    if (!win || !gObserver) return;
    gWindow = (AXUIElementRef)CFRetain(win);
    for (size_t i = 0; i < sizeof kWindowNotes / sizeof *kWindowNotes; i++)
        AXObserverAddNotification(gObserver, gWindow, kWindowNotes[i], NULL);
}

static void unwatchApp(void) {
    unwatchWindow();
    if (gObserver) {
        CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(gObserver), kCFRunLoopDefaultMode);
        CFRelease(gObserver);
        gObserver = NULL;
    }
    if (gApp) CFRelease(gApp);
    gApp = NULL;
    gObservedPid = 0;
}

static void axCallback(AXObserverRef observer, AXUIElementRef element, CFStringRef note, void *refcon) {
    (void)observer; (void)refcon;
    BOOL ours = gWindow && CFEqual(element, gWindow);
    if (ours && CFEqual(note, kAXUIElementDestroyedNotification)) unwatchWindow();
    if (ours && CFEqual(note, kAXWindowMovedNotification)) scheduleMove();     // 当前窗口只是挪了位置
    else scheduleRefresh();
}

static BOOL watchApp(pid_t pid) {
    if (gObserver && pid == gObservedPid) return YES;
    unwatchApp();
    AXObserverRef obs = NULL;
    AXError e = AXObserverCreate(pid, axCallback, &obs);
    if (e != kAXErrorSuccess || !obs) {
        if (e == kAXErrorAPIDisabled) markUntrusted();
        return NO;
    }
    AXUIElementRef app = AXUIElementCreateApplication(pid);
    const CFStringRef notes[] = {kAXFocusedWindowChangedNotification, kAXMainWindowChangedNotification,
                                 kAXWindowMovedNotification, kAXWindowResizedNotification,
                                 kAXWindowMiniaturizedNotification, kAXWindowDeminiaturizedNotification,
                                 kAXApplicationHiddenNotification, kAXApplicationShownNotification};
    int added = 0;
    for (size_t i = 0; i < sizeof notes / sizeof *notes; i++) {
        AXError r = AXObserverAddNotification(obs, app, notes[i], NULL);
        if (r == kAXErrorSuccess || r == kAXErrorNotificationAlreadyRegistered) added++;
        else if (r == kAXErrorAPIDisabled) markUntrusted();
    }
    if (!added) {                       // 应用刚启动还没准备好 AX、或根本不支持：稍后重试
        CFRelease(obs);
        CFRelease(app);
        return NO;
    }
    CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(obs), kCFRunLoopDefaultMode);
    gObserver = obs;
    gApp = app;
    gObservedPid = pid;
    return YES;
}

static BOOL ownProcess(NSRunningApplication *app) {
    return app.processIdentifier == getpid() || [app.executableURL.path hasPrefix:SELF_PREFIX];
}

// 前台窗口三个按钮的外接矩形（AX 坐标），没有时 CGRectNull；*retry = 这次没取到、值得稍后再试
static CGRect frontButtons(BOOL *retry) {
    NSRunningApplication *front = NSWorkspace.sharedWorkspace.frontmostApplication;
    if (!front || ownProcess(front)) {
        unwatchApp();
        return CGRectNull;
    }
    if (!watchApp(front.processIdentifier)) {
        *retry = gTrusted;
        return CGRectNull;
    }
    AXError err = kAXErrorSuccess;
    AXUIElementRef win = copyElement(gApp, kAXFocusedWindowAttribute, &err);
    if (!win && err != kAXErrorCannotComplete) win = copyElement(gApp, kAXMainWindowAttribute, &err);
    if (err == kAXErrorAPIDisabled) {
        markUntrusted();
        unwatchApp();
        return CGRectNull;
    }
    watchWindow(win);
    if (!win) {
        *retry = err == kAXErrorCannotComplete;     // 应用忙；没有窗口（kAXErrorNoValue 等）就是没有
        return CGRectNull;
    }
    AXError werr = kAXErrorSuccess;
    gCacheValid = copyRect(win, &gCachedWin, &werr);   // 记下窗口矩形，之后窗口只移动时按它平移
    CGRect bounds = CGRectNull;
    // 全屏（按钮藏在要鼠标移上去才出来的标题栏里）、已最小化：不算
    if (!boolAttr(win, CFSTR("AXFullScreen")) && !boolAttr(win, kAXMinimizedAttribute)) {
        const CFStringRef buttons[] = {kAXCloseButtonAttribute, kAXMinimizeButtonAttribute, kAXZoomButtonAttribute,
                                       CFSTR("AXFullScreenButton")};
        for (size_t i = 0; i < sizeof buttons / sizeof *buttons; i++) {
            AXError e = kAXErrorSuccess;
            AXUIElementRef b = copyElement(win, buttons[i], &e);
            CGRect r;
            if (b && copyRect(b, &r, &e)) bounds = CGRectUnion(bounds, r);
            if (b) CFRelease(b);
            if (e == kAXErrorCannotComplete) {      // 应用卡住：别的按钮也会超时，不再一个个等
                *retry = YES;
                bounds = CGRectNull;
                break;
            }
        }
    }
    CFRelease(win);
    if (*retry || werr == kAXErrorCannotComplete) {
        *retry = YES;
        gCacheValid = NO;
        return CGRectNull;
    }
    if (!CGRectIsNull(bounds) && (bounds.size.width > MAX_W || bounds.size.height > MAX_H)) {
        os_log(gLog, "按钮外接矩形 %.0f×%.0f 不像标准按钮，不发布", bounds.size.width, bounds.size.height);
        bounds = CGRectNull;
    }
    return bounds;
}

// 当前窗口只是移动：取窗口位置，尺寸没变就把按钮矩形跟着平移。返回 NO = 走完整查询
static BOOL followMove(void) {
    if (!gCacheValid || !gWindow) return NO;
    CGRect w;
    if (!copyRect(gWindow, &w, NULL) || !CGSizeEqualToSize(w.size, gCachedWin.size)) return NO;
    if (!CGRectIsNull(gButtonsAX))      // 没有按钮的窗口（全屏、无边框）挪了也还是没有
        gButtonsAX = CGRectOffset(gButtonsAX, w.origin.x - gCachedWin.origin.x, w.origin.y - gCachedWin.origin.y);
    gCachedWin = w;
    return YES;
}

static void refresh(void) {
    BOOL full = gNeedFull;
    gPending = gNeedFull = NO;
    if (gStopped) return;
    BOOL retry = NO;
    if (!gTrusted || gLocked || gSessionInactive) {
        gButtonsAX = CGRectNull;
        gCacheValid = NO;
    } else if (full || !followMove()) gButtonsAX = frontButtons(&retry);
    publish(NO);
    if (!retry) {
        gRetries = 0;
    } else if (gRetries < MAX_RETRIES) {
        gRetries++;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(RETRY_DELAY * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{ scheduleRefresh(); });
    }
}

// COALESCE 秒内的通知合并成一次；取的时候清标记，之后来的通知会再排一次，最后的位置不会丢
static void scheduleMove(void) {
    if (gPending || gStopped) return;
    gPending = YES;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(COALESCE * NSEC_PER_SEC)), dispatch_get_main_queue(),
                   ^{ refresh(); });
}

static void scheduleRefresh(void) {
    gNeedFull = YES;                    // 已排的那次（可能只打算跟随移动）也改成完整查询
    scheduleMove();
}

static void checkTrust(void) {
    BOOL was = gTrusted;
    gTrusted = AXIsProcessTrusted();
    if (!gTrusted) {
        markUntrusted();
        unwatchApp();
    } else if (!was) {
        os_log(gLog, "辅助功能已授权");
        gUntrustedLogged = NO;
        gRetries = 0;
    }
    scheduleRefresh();
}

// ---- 转屏、会话、偏好 ----

static void rotationChanged(int t) {
    uint64_t state = 0;
    if (notify_get_state(t, &state) != NOTIFY_STATUS_OK) return;
    BOOL wasBusy = gRotationBusy;
    gRotationState = state;
    gRotationBusy = (state & ROTATION_VALID) && (state & ROTATION_BUSY);
    if (gRotationBusy) {
        publish(NO);                    // 转屏中：packRegion 给 0
        uint64_t busyState = state;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(ROTATION_BUSY_TIMEOUT * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            if (!gRotationBusy || gRotationState != busyState) return;      // 已经清了，或者又来了新的一次
            gRotationBusy = NO;
            scheduleRefresh();
        });
        return;
    }
    scheduleRefresh();
    if (wasBusy)                        // 各应用转屏后还在重新布局：过一会儿再取一次
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(ROTATION_QUIET * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{ scheduleRefresh(); });
}

static void displayReconfigured(CGDirectDisplayID display, CGDisplayChangeSummaryFlags flags, void *info) {
    (void)display; (void)info;
    if (!(flags & kCGDisplayBeginConfigurationFlag)) scheduleRefresh();
}

static BOOL prefEnabled(void) {
    Boolean exists = false;
    Boolean v = CFPreferencesGetAppBooleanValue(CFSTR("Enabled"), PREF_DOMAIN, &exists);
    return exists ? v : YES;
}

// 0 = 有会话但不在控制台，1 = 在控制台，-1 = 还没有会话（WindowServer 没准备好）
static int sessionState(void) {
    CFDictionaryRef session = CGSessionCopyCurrentDictionary();
    if (!session) return -1;
    CFTypeRef on = CFDictionaryGetValue(session, kCGSessionOnConsoleKey);
    int state = on && CFGetTypeID(on) == CFBooleanGetTypeID() && CFBooleanGetValue(on) ? 1 : 0;
    CFRelease(session);
    return state;
}

static int gObserverTag;                // 分布式通知的观察者标识（只取地址）
static const CFStringRef kDistributedNotes[] = {CFSTR("com.apple.screenIsLocked"), CFSTR("com.apple.screenIsUnlocked"),
                                                CFSTR("com.apple.accessibility.api")};

static void distributedNote(CFNotificationCenterRef center, void *observer, CFNotificationName name,
                            const void *object, CFDictionaryRef info) {
    (void)center; (void)observer; (void)object; (void)info;
    if (CFEqual(name, kDistributedNotes[0])) {
        gLocked = YES;
        publish(NO);                    // packRegion 给 0
    } else if (CFEqual(name, kDistributedNotes[1])) {
        gLocked = NO;
        scheduleRefresh();
    } else {                            // 辅助功能授权列表变化：tccd 更新略有延迟，过半秒再查
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 2), dispatch_get_main_queue(), ^{
            checkTrust();
        });
    }
}

static void atExitClear(void) {
    stopAndClear();
}

int main(void) {
    @autoreleasepool {
        gLog = os_log_create("com.refract.winbuttons", "winbuttons");
        gButtonsAX = CGRectNull;
        int session = sessionState();
        if (session < 0) {              // 会话还没建好：非零退出，launchd（KeepAlive）稍后重新拉起
            sleep(3);
            return 1;
        }
        if (!prefEnabled()) {
            os_log(gLog, "Enabled = NO，不发布");
            // 上一个实例被 SIGKILL 时留下的值没人清：在控制台时清成 0（不在控制台的会话不碰别人的值）
            uint64_t current = 0;
            if (session == 1 && token() && notify_get_state(gToken, &current) == NOTIFY_STATUS_OK && current) {
                notify_set_state(gToken, 0);
                notify_post(NOTE);
            }
            return 0;                   // 退出码 0：launchd 不再拉起
        }
        gSessionInactive = session == 0;
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];   // 不进程序坞、永远不会成为前台
        AXUIElementRef systemWide = AXUIElementCreateSystemWide();
        AXUIElementSetMessagingTimeout(systemWide, AX_TIMEOUT);    // 对系统范围元素设置 = 所有元素的默认超时
        CFRelease(systemWide);

        // 退出时清掉自己写的值：exit() 走 atexit；launchd 停止任务发 SIGTERM，在主线程收尾后按默认动作退出
        atexit(atExitClear);
        signal(SIGTERM, SIG_IGN);
        static dispatch_source_t term;
        term = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(term, ^{
            stopAndClear();
            signal(SIGTERM, SIG_DFL);
            raise(SIGTERM);
        });
        dispatch_resume(term);

        int t;
        if (notify_register_dispatch(ROTATION_NOTE, &t, dispatch_get_main_queue(), ^(int tk) { rotationChanged(tk); }) ==
            NOTIFY_STATUS_OK)
            rotationChanged(t);         // 转屏代理已经发布过的状态
        if (notify_register_dispatch(CONFIG_NOTE, &t, dispatch_get_main_queue(), ^(int tk) {
                (void)tk;
                CFPreferencesAppSynchronize(PREF_DOMAIN);
                if (prefEnabled()) return;
                os_log(gLog, "Enabled 改为 NO：清掉位置并退出");
                exit(0);                // atexit 清值
            }) != NOTIFY_STATUS_OK)
            os_log_error(gLog, "注册 %{public}s 失败", CONFIG_NOTE);

        NSNotificationCenter *wc = NSWorkspace.sharedWorkspace.notificationCenter;
        for (NSNotificationName name in @[NSWorkspaceDidActivateApplicationNotification,
                                          NSWorkspaceActiveSpaceDidChangeNotification,
                                          NSWorkspaceDidWakeNotification, NSWorkspaceScreensDidWakeNotification])
            [wc addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *n) { scheduleRefresh(); }];
        [wc addObserverForName:NSWorkspaceDidTerminateApplicationNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) {
            NSRunningApplication *app = n.userInfo[NSWorkspaceApplicationKey];
            if (app && app.processIdentifier == gObservedPid) unwatchApp();
            scheduleRefresh();
        }];
        [wc addObserverForName:NSWorkspaceSessionDidResignActiveNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) {
            clearIfMine();
            gSessionInactive = YES;
            unwatchApp();               // 不在控制台时不做 AX 查询
        }];
        [wc addObserverForName:NSWorkspaceSessionDidBecomeActiveNotification object:nil queue:nil
                    usingBlock:^(NSNotification *n) {
            gSessionInactive = NO;
            refresh();
            publish(YES);
            // 让出控制台的会话可能晚一点才清"自己的"值（两边相同时会清掉我们的）：过一秒再核对一次
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), dispatch_get_main_queue(), ^{ publish(YES); });
        }];
        [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidChangeScreenParametersNotification
                                                        object:nil queue:nil
                                                    usingBlock:^(NSNotification *n) { scheduleRefresh(); }];
        CGDisplayRegisterReconfigurationCallback(displayReconfigured, NULL);

        // 锁屏（loginwindow 发，同 refract-osk.m 的说明，会话字典里没有锁屏键）、辅助功能授权变化：分布式通知。
        // 用 CF 接口并且立即投递：NSApplication 在应用不活跃时会暂停分布式通知，而本程序永远不会成为活跃应用
        CFNotificationCenterRef dnc = CFNotificationCenterGetDistributedCenter();
        for (size_t i = 0; i < sizeof kDistributedNotes / sizeof *kDistributedNotes; i++)
            CFNotificationCenterAddObserver(dnc, &gObserverTag, distributedNote, kDistributedNotes[i], NULL,
                                            CFNotificationSuspensionBehaviorDeliverImmediately);

        gTrusted = AXIsProcessTrusted();
        if (!gTrusted) markUntrusted();
        else os_log(gLog, "已启动，辅助功能已授权");
        refresh();
        publish(YES);                   // 上一个实例被 SIGKILL 留下的值：按实际值核对重写
        [NSApp run];
    }
    return 0;
}
