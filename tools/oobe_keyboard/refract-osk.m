// 屏幕键盘：J81 没有实体键盘，Language Chooser、设置助理、登录窗口和桌面要输入时用。
//   refract-osk --login    LaunchAgent（LoginWindow 会话）：登录窗口（含 Language Chooser）先弹出右下角的数字键盘
//                          （全键盘会挡住密码框），点"全键盘"换成完整键盘，收起后留一个浮动圆按钮
//   refract-osk --desktop  LaunchAgent（Aqua 会话）：设置助理期间同上（一直显示）；设置完成后的桌面上由菜单栏的
//                          键盘按钮和常驻的浮动圆按钮开关（登录时恢复上次注销/关机时的开关状态；偏好见 osk_launcher.m）；
//                          锁屏时同登录窗口：右下角的数字键盘，抬到锁屏界面上方；解锁后回到锁屏前的全键盘状态
//   refract-osk --grant    LaunchDaemon（root）：每次开机在系统 TCC 库给本程序授权 PostEvent/Accessibility（按本程序的
//                          签名要求）；设置完成前守着控制台用户，设置助理换到 _mbsetupuser 会话时 kickstart 那边的 agent
//   --menubar              （与 --desktop、--grant 同用）把"菜单栏不自动隐藏、全屏时也显示"设成默认值，只设一次，
//                          用户或管理员之后的选择一律不动（见 seedMenuBarDefaults）
// 面板置顶、不抢焦点，点键用 CGEventPost 发给前台。键盘视图见 osk_keyboard.m，菜单栏/浮动按钮见 osk_launcher.m。
// 键盘面板和浮动按钮的位置发布给触摸插件（OSKSetRegion，协议见 touch_plugin.c），插件在这些区域里按下即按左键，
// 所以键能按住连发、按下高亮。
#import "osk.h"
#include <dlfcn.h>
#include <notify.h>
#include <signal.h>
#import <Security/Security.h>
#import <SystemConfiguration/SystemConfiguration.h>
#include <servers/bootstrap.h>
#include <spawn.h>
#include <sqlite3.h>
#include <sys/wait.h>
#include <unistd.h>

#define SETUP_DONE "/private/var/db/.AppleSetupDone"
#define SELF_PATH "/usr/libexec/refract-osk"
#define TCC_DB "/Library/Application Support/com.apple.TCC/TCC.db"

static int run(char *const args[]) {
    pid_t pid;
    int status;
    if (posix_spawn(&pid, args[0], NULL, NULL, args, NULL) || waitpid(pid, &status, 0) < 0) return -1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

// 键盘入口在菜单栏，所以默认让菜单栏常显：不自动隐藏（_HIHideMenuBar = NO），全屏 App 里也显示
// （AppleMenuBarVisibleInFullscreen = YES，"程序坞与菜单栏"里"在全屏幕下自动隐藏和显示菜单栏"不勾）。
// user = kCFPreferencesAnyUser（root 守护进程，写 /Library/Preferences/.GlobalPreferences.plist，对所有用户生效、
// 用户自己的设置优先）或 kCFPreferencesCurrentUser（桌面 agent，写用户自己的全局域，系统设置面板读写的就是这里）。
// 经 cfprefsd 合并写入，不覆盖文件里的其他键。这一层已有值的键不动；写用户层时，所有用户层
// （/Library/Preferences/.GlobalPreferences）已有值的键也不动（管理员的选择优先，用户层不写就沿用它）。
// 每层只种一次（com.refract.osk 里记 MenuBarDefaultsSeeded），之后用户在系统偏好设置里改、或者 defaults delete
// 删掉，都不会再被写回来。
static void seedMenuBarDefaults(CFStringRef user) {
    CFStringRef app = CFSTR("com.refract.osk"), marker = CFSTR("MenuBarDefaultsSeeded");
    CFPropertyListRef seeded = CFPreferencesCopyValue(marker, app, user, kCFPreferencesAnyHost);
    if (seeded) {
        CFRelease(seeded);
        return;
    }
    CFStringRef keys[] = {CFSTR("_HIHideMenuBar"), CFSTR("AppleMenuBarVisibleInFullscreen")};
    CFBooleanRef values[] = {kCFBooleanFalse, kCFBooleanTrue};
    for (int i = 0; i < 2; i++) {
        CFPropertyListRef old = CFPreferencesCopyValue(keys[i], kCFPreferencesAnyApplication, user,
                                                       kCFPreferencesAnyHost);
        if (!old && CFEqual(user, kCFPreferencesCurrentUser))
            old = CFPreferencesCopyValue(keys[i], kCFPreferencesAnyApplication, kCFPreferencesAnyUser,
                                         kCFPreferencesAnyHost);
        if (old) {
            CFRelease(old);
            continue;
        }
        CFPreferencesSetValue(keys[i], values[i], kCFPreferencesAnyApplication, user, kCFPreferencesAnyHost);
    }
    if (!CFPreferencesSynchronize(kCFPreferencesAnyApplication, user, kCFPreferencesAnyHost)) return;  // 下次再试
    CFPreferencesSetValue(marker, kCFBooleanTrue, app, user, kCFPreferencesAnyHost);
    CFPreferencesSynchronize(app, user, kCFPreferencesAnyHost);
}

static int grant(BOOL menubar) {
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(NULL, (const UInt8 *)SELF_PATH, strlen(SELF_PATH), false);
    SecStaticCodeRef code; SecRequirementRef req; CFDataRef csreq;
    if (SecStaticCodeCreateWithPath(url, 0, &code) || SecCodeCopyDesignatedRequirement(code, 0, &req) ||
        SecRequirementCopyData(req, 0, &csreq)) {
        fprintf(stderr, "refract-osk: 取签名要求失败\n");
        return 2;
    }
    for (int i = 0; i < 600 && access(TCC_DB, F_OK); i++) sleep(1);     // tccd 首次启动才建库
    sqlite3 *db;
    if (sqlite3_open(TCC_DB, &db) != SQLITE_OK) return 3;
    sqlite3_busy_timeout(db, 10000);
    sqlite3_exec(db, "begin immediate", NULL, NULL, NULL);      // 两行一个事务，占锁时间尽量短
    const char *services[] = {"kTCCServicePostEvent", "kTCCServiceAccessibility"};
    for (int i = 0; i < 2; i++) {
        sqlite3_stmt *st;
        if (sqlite3_prepare_v2(db, "insert or replace into access (service, client, client_type, auth_value, "
                               "auth_reason, auth_version, csreq, flags) values (?, ?, 1, 2, 4, 1, ?, 0)",
                               -1, &st, NULL) != SQLITE_OK) return 4;
        sqlite3_bind_text(st, 1, services[i], -1, SQLITE_STATIC);
        sqlite3_bind_text(st, 2, SELF_PATH, -1, SQLITE_STATIC);
        sqlite3_bind_blob(st, 3, CFDataGetBytePtr(csreq), (int)CFDataGetLength(csreq), SQLITE_STATIC);
        int rc = sqlite3_step(st);
        sqlite3_finalize(st);
        if (rc != SQLITE_DONE) { fprintf(stderr, "refract-osk: 写 TCC 失败 %d\n", rc); return 5; }
    }
    sqlite3_exec(db, "commit", NULL, NULL, NULL);
    sqlite3_close(db);
    // 开机时 tccd 也在动这个库：它的语句撞上我们的写锁会报 database is locked，连接坏掉（unfinalized statements），
    // 之后所有授权查询一律拒绝，键盘按键全被丢。写完重启 tccd，让它重新打开库并读到新授权
    char *restart[] = {"/bin/launchctl", "kickstart", "-k", "system/com.apple.tccd.system", NULL};
    run(restart);
    if (menubar) seedMenuBarDefaults(kCFPreferencesAnyUser);   // 放在授权之后：cfprefsd 慢也不耽误按键可用
    // 设置助理以 _mbsetupuser 登录 Aqua 会话时，launchd 不按 RunAtLoad 拉起第三方 agent（runs = 0），
    // 但 kickstart 可以：守着控制台用户，换人就 kickstart 一次，直到设置完成
    uid_t last = 0;
    while (access(SETUP_DONE, F_OK)) {
        uid_t uid = 0;
        CFStringRef name = SCDynamicStoreCopyConsoleUser(NULL, &uid, NULL);
        if (name) CFRelease(name);
        else uid = 0;
        if (uid && uid != last) {
            char target[64];
            snprintf(target, sizeof target, "gui/%u/com.refract.osk", uid);
            char *args[] = {"/bin/launchctl", "kickstart", target, NULL};
            if (run(args) == 0) last = uid;
        }
        sleep(2);
    }
    return 0;
}

// ---- 通用小工具（osk.h） ----

@interface Panel : NSPanel
@end
@implementation Panel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

NSPanel *OSKMakePanel(BOOL opaque) {
    Panel *panel = [[Panel alloc] initWithContentRect:NSMakeRect(0, 0, 100, 100)
                                            styleMask:NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
                                              backing:NSBackingStoreBuffered defer:NO];
    // 所有空间（含全屏空间）都在，调度中心里不动也不列出，不进 ⌘` 轮换
    panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary |
                               NSWindowCollectionBehaviorFullScreenAuxiliary | NSWindowCollectionBehaviorIgnoresCycle;
    panel.hidesOnDeactivate = NO;
    panel.floatingPanel = YES;
    panel.level = OSKPanelLevel();      // floatingPanel 会把层级改回 3，必须在它之后设
    panel.becomesKeyOnlyIfNeeded = YES;
    panel.canBecomeVisibleWithoutLogin = YES;      // 登录窗口阶段也能显示
    panel.opaque = opaque;
    panel.hasShadow = NO;
    panel.animationBehavior = NSWindowAnimationBehaviorNone;
    panel.releasedWhenClosed = NO;
    return panel;
}

// 桌面：NSStatusWindowLevel（25）。键盘贴底边整屏宽、要盖住程序坞（20），所以不能低于 21；菜单栏是 24，
// 菜单、弹出菜单、工具提示是 101 起，状态层在它们之下，菜单打开时能盖在键盘上面。比它低的 kCGUtilityWindowLevel（19）
// 会被程序坞盖住。代价：App 的模态面板（8 层）在键盘之下，被盖住时把键盘收起或拖开（键盘最多占屏幕高度的 40%）。
// 登录窗口、设置助理、锁屏：手动锁屏界面是 loginwindow 的 2000/2001 层，键盘要在它们之上，用屏蔽层 + 2
// （转屏遮罩 rotate_overlay.m 在 +3）。
static BOOL gShielded = YES;        // main 按模式设好之前保守地用屏蔽层
static BOOL gLoginWindow;          // --login：登录窗口会话（默认用数字键盘）
NSWindowLevel OSKPanelLevel(void) {
    return gShielded ? CGShieldingWindowLevel() + 2 : NSStatusWindowLevel;
}
void OSKSetShielded(BOOL shielded) {
    gShielded = shielded;
}

// 用事件自带的位置（CGEvent，左上角原点）而不是处理时的 NSEvent.mouseLocation：插件按下后指针马上跟着手指走，
// 等主线程处理到按下事件时光标可能已经挪开了。换成 AppKit 全局坐标（主屏左下角原点）
NSPoint OSKEventScreenLocation(NSEvent *e) {
    CGEventRef cg = e.CGEvent;
    NSScreen *primary = NSScreen.screens.firstObject;
    if (cg && primary) {
        CGPoint p = CGEventGetLocation(cg);
        return NSMakePoint(p.x, NSMaxY(primary.frame) - p.y);
    }
    return e.window ? [e.window convertPointToScreen:e.locationInWindow] : NSEvent.mouseLocation;
}

// 读屏文字。没有 .lproj（程序是单个可执行文件），所以先试 NSLocalizedString（以后加了 Bundle 资源时生效），
// 查不到再按系统首选语言查下面的表：中文（简体、繁体都用简体表）→ 简体中文，其他 → 英文原文
NSString *OSKLocalized(NSString *key) {
    static NSDictionary<NSString *, NSString *> *table;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSString *lang = NSLocale.preferredLanguages.firstObject ?: @"";
        table = ![lang hasPrefix:@"zh"] ? @{} : @{
            @"On-Screen Keyboard": @"屏幕键盘",
            @"Show or Hide On-Screen Keyboard": @"显示或收起屏幕键盘",
            @"Delete": @"删除", @"Return": @"换行", @"Shift": @"上档", @"Space": @"空格",
            @"Next Input Source": @"切换输入法", @"Hide Keyboard": @"收起键盘", @"Full Keyboard": @"全键盘",
            @"Drag to move the keyboard": @"拖动可移动键盘",
            @"Comma": @"逗号", @"Period": @"句号", @"Undo": @"撤销", @"Redo": @"重做",
            @"Numbers and Symbols": @"数字和符号", @"More Symbols": @"更多符号", @"Numbers": @"数字",
            @"Letters": @"字母", @"Escape": @"Esc", @"Tab": @"Tab",
            @"Left Arrow": @"左箭头", @"Up Arrow": @"上箭头", @"Down Arrow": @"下箭头", @"Right Arrow": @"右箭头",
            @"On": @"开", @"Off": @"关", @"Caps Lock": @"大写锁定",
        };
    });
    if (!key.length) return key;
    NSString *bundled = NSLocalizedString(key, nil);
    if (bundled.length && ![bundled isEqualToString:key]) return bundled;
    return table[key] ?: key;
}

NSUserDefaults *OSKDefaults(void) {
    static NSUserDefaults *defaults;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        defaults = [[NSUserDefaults alloc] initWithSuiteName:@"com.refract.osk"] ?: NSUserDefaults.standardUserDefaults;
    });
    return defaults;
}

CAMediaTimingFunction *OSKEase(void) {
    static CAMediaTimingFunction *ease;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ ease = [CAMediaTimingFunction functionWithControlPoints:0.22 :1 :0.36 :1]; });
    return ease;
}

BOOL OSKAnimationsEnabled(void) {
    NSUserDefaults *d = OSKDefaults();
    if ([d objectForKey:@"Animations"] && ![d boolForKey:@"Animations"]) return NO;
    return !NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceMotion;
}

// 手动锁屏：loginwindow 锁屏/解锁时发分布式通知 com.apple.screenIsLocked / screenIsUnlocked（日志里的
// "Sending com.apple.screenIsLocked"）。会话字典里没有 CGSSessionScreenIsLocked 这个键（21G115 实测）
// 手动锁屏时 loginwindow 把锁屏窗口放在自己的无管理空间（绝对层级 kSLSSpaceAbsoluteLevelScreenLock=300），
// WindowServer 此时只显示锁屏空间及更高层空间里的窗口，光把窗口层级调高没用（实测：加窗口标签、改窗口层级都不显示）。
// 键盘窗口要放进自己建的 300 级无管理空间并显示（LoginUIKit 的 LUIUnmanagedSpaceManager 也是这么做；上机实测可见）。
extern int CGSMainConnectionID(void);
extern unsigned long long CGSSpaceCreate(int cid, int type, void *options);
extern void CGSSpaceSetAbsoluteLevel(int cid, unsigned long long space, int level);
extern void CGSAddWindowsToSpaces(int cid, CFArrayRef windows, CFArrayRef spaces);
extern void CGSShowSpaces(int cid, CFArrayRef spaces);
static unsigned long long gLockSpace;
static NSMutableArray<NSNumber *> *gLockWindows;     // 加进锁屏空间的窗口号，解锁时移出
static void raiseOverLockScreen(NSWindow *window) {
    int cid = CGSMainConnectionID();
    if (!gLockSpace) {
        gLockSpace = CGSSpaceCreate(cid, 1, NULL);
        CGSSpaceSetAbsoluteLevel(cid, gLockSpace, 300);
    }
    // ARC 下 (__bridge CFArrayRef)@[...] 存进 C 指针时，临时数组在这条语句后就可以释放；用 NSArray 局部变量持有到调用结束
    NSArray *windows = @[@(window.windowNumber)], *spaces = @[@(gLockSpace)];
    CGSAddWindowsToSpaces(cid, (__bridge CFArrayRef)windows, (__bridge CFArrayRef)spaces);
    CGSShowSpaces(cid, (__bridge CFArrayRef)spaces);
    if (!gLockWindows) gLockWindows = [NSMutableArray new];
    if (![gLockWindows containsObject:windows[0]]) [gLockWindows addObject:windows[0]];
}

// 解锁：把窗口移出锁屏空间，再藏起、销毁这个空间，窗口回到用户空间、恢复桌面层级（层级由调用方重设）。
// 这几个函数在 21G115 上没有用过，dlsym 取（CGS 名字取不到试 SkyLight 的 SLS 名字），缺哪个跳过哪步。
// 移不出（取不到移出函数）就既不藏也不销毁：窗口还在这个空间里，藏起空间会连键盘一起藏掉，解锁后键盘就没了；
// 销毁一个还有窗口的空间行为未知。空间留着继续显示，键盘照样可见，下次锁屏接着用同一个空间
static void *cgsSymbol(const char *cgs, const char *sls) {
    void *f = dlsym(RTLD_DEFAULT, cgs);
    return f ?: dlsym(RTLD_DEFAULT, sls);
}
static void leaveLockScreen(void) {
    if (!gLockSpace) return;
    static void (*removeWindows)(int, CFArrayRef, CFArrayRef);
    static void (*hideSpaces)(int, CFArrayRef);
    static void (*destroySpace)(int, unsigned long long);
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        removeWindows = (void (*)(int, CFArrayRef, CFArrayRef))cgsSymbol("CGSRemoveWindowsFromSpaces",
                                                                          "SLSRemoveWindowsFromSpaces");
        hideSpaces = (void (*)(int, CFArrayRef))cgsSymbol("CGSHideSpaces", "SLSHideSpaces");
        destroySpace = (void (*)(int, unsigned long long))cgsSymbol("CGSSpaceDestroy", "SLSSpaceDestroy");
    });
    if (!removeWindows) return;                     // 窗口还在空间里：不藏不毁（见上）
    int cid = CGSMainConnectionID();
    NSArray *windows = [gLockWindows copy] ?: @[], *spaces = @[@(gLockSpace)];
    if (windows.count) removeWindows(cid, (__bridge CFArrayRef)windows, (__bridge CFArrayRef)spaces);
    [gLockWindows removeAllObjects];
    // 窗口都移出了，空间是空的，才可以藏起、销毁
    if (hideSpaces) hideSpaces(cid, (__bridge CFArrayRef)spaces);
    if (destroySpace) {
        destroySpace(cid, gLockSpace);
        gLockSpace = 0;
    }
}

static BOOL onConsole(void) {
    CFDictionaryRef session = CGSessionCopyCurrentDictionary();
    if (session) CFRelease(session);
    return session != NULL;
}

// ---- 屏幕键盘区域：发给触摸插件 ----
// 协议（插件一侧见 touch_plugin.c 的"屏幕键盘区域"）：每个区域一个 Darwin 通知名，notify_set_state 写 64 位状态再
// notify_post。状态 = x << 48 | y << 32 | 宽 << 16 | 高，四个数都是主屏（NSScreen.screens[0]，菜单栏所在、触摸屏
// 就是它）上的归一化坐标 × 65535，左上角原点、界面当前方向：即插件发绝对指针用的空间。0 = 不显示。
// AppKit 全局坐标是主屏左下角原点、y 向上，所以 y = (主屏 maxY − 区域 maxY) / 主屏高。转屏 90°/270° 后 NSScreen 的
// 宽高跟着换、键盘重新布局后重发；180° 翻转时 AppKit 坐标和插件坐标一起翻，归一化值不变。
// 写 0 的时机：区域隐藏；转屏中（插件此时也丢弃触摸）；转屏后屏幕宽高还没跟上新方向（还没收到屏幕参数变化，
// 等 fit 重发）；本会话不在控制台（快速用户切换）；退出。
// 同一个名字可能有两个会话的键盘（登录窗口和桌面交接、快速用户切换）：退出/让出控制台时只清自己写的值，
// 拿到控制台时强制重写一遍，登录窗口和设置助理阶段每 2 秒核对一次（notify_get_state 是一次 IPC，桌面上不轮询）。
#define ROTATION_NOTE "com.refract.display-rotation"     // refract-rotate 发布，格式见 rotate.c
#define ROTATION_VALID (1ULL << 16)
#define ROTATION_BUSY (1ULL << 17)
#define ROTATION_BUSY_TIMEOUT 3.0       // 秒：同插件的 BUSY_TIMEOUT，转屏代理崩溃时"转屏中"不会一直不清
static const char *const kRegionNotes[OSKRegionCount] = {"com.refract.osk.region.keyboard",
                                                         "com.refract.osk.region.button"};
static NSRect gRegionFrame[OSKRegionCount];
static uint64_t gRegionPublished[OSKRegionCount];   // 本进程最后写进去的值
static int gRegionToken[OSKRegionCount] = {-1, -1};
#define ROTATION_QUIET 1.0              // 秒：转屏收尾（遮罩淡出、各应用重新布局）还要这么久，OSKRotationSettling 仍算在转
static uint64_t gRotationState;
static BOOL gRotationBusy, gSessionInactive, gRegionsStopped;
static CFAbsoluteTime gRotationSettledAt;   // 最近一次"转屏中"清掉的时刻

// 转屏 90°/270° 后插件马上按新方向映射，NSScreen 却要等屏幕参数变化通知才换宽高：对不上时先不发
static BOOL screenMatchesRotation(NSRect screen) {
    int angle = (int)(gRotationState & 0xFFFF);
    if (!(gRotationState & ROTATION_VALID) || angle >= 360 || angle % 90) return YES;
    int r = (360 - angle) % 360;            // 插件的 R：90/270 时屏幕是横的（touch_plugin.c 的 screen_size）
    BOOL wide = r == 90 || r == 270;
    return NSWidth(screen) == NSHeight(screen) || wide == (NSWidth(screen) > NSHeight(screen));
}

static uint64_t packRegion(NSRect frame) {
    NSRect screen = NSScreen.screens.firstObject.frame;
    if (gRotationBusy || NSIsEmptyRect(frame) || NSIsEmptyRect(screen) || !screenMatchesRotation(screen)) return 0;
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

static BOOL regionToken(int i) {
    if (gRegionToken[i] >= 0) return YES;
    if (notify_register_check(kRegionNotes[i], &gRegionToken[i]) == NOTIFY_STATUS_OK) return YES;
    gRegionToken[i] = -1;
    return NO;
}

// verify：不信本地缓存，读回通知状态核对（别的会话的键盘可能写过）
static void publishRegion(int i, BOOL verify) {
    if (gSessionInactive || gRegionsStopped || !regionToken(i)) return;    // 不在控制台：区域归在控制台的那个会话
    uint64_t value = packRegion(gRegionFrame[i]), current = 0;
    if (verify ? (notify_get_state(gRegionToken[i], &current) == NOTIFY_STATUS_OK && current == value)
               : value == gRegionPublished[i]) {
        gRegionPublished[i] = value;
        return;
    }
    notify_set_state(gRegionToken[i], value);
    notify_post(kRegionNotes[i]);
    gRegionPublished[i] = value;
}

static void clearRegionIfMine(int i) {
    uint64_t current = 0;
    if (gRegionToken[i] >= 0 && gRegionPublished[i] &&
        notify_get_state(gRegionToken[i], &current) == NOTIFY_STATUS_OK && current == gRegionPublished[i]) {
        notify_set_state(gRegionToken[i], 0);
        notify_post(kRegionNotes[i]);
    }
    gRegionPublished[i] = 0;
}

void OSKSetRegion(OSKRegion region, NSRect frame) {
    if (region < 0 || region >= OSKRegionCount) return;
    gRegionFrame[region] = frame;
    publishRegion(region, NO);
}

void OSKRegionsRefresh(BOOL force) {
    for (int i = 0; i < OSKRegionCount; i++) publishRegion(i, force);
}

void OSKRegionsClear(void) {
    gRegionsStopped = YES;
    for (int i = 0; i < OSKRegionCount; i++) clearRegionIfMine(i);
}

BOOL OSKRotationSettling(void) {
    return gRotationBusy || CFAbsoluteTimeGetCurrent() - gRotationSettledAt < ROTATION_QUIET;
}

static void rotationChanged(int token) {
    uint64_t state = 0;
    if (notify_get_state(token, &state) != NOTIFY_STATUS_OK) return;
    BOOL wasBusy = gRotationBusy;
    gRotationState = state;
    gRotationBusy = (state & ROTATION_VALID) && (state & ROTATION_BUSY);
    if (wasBusy && !gRotationBusy) gRotationSettledAt = CFAbsoluteTimeGetCurrent();
    if (gRotationBusy) {
        uint64_t busyState = state;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(ROTATION_BUSY_TIMEOUT * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            if (!gRotationBusy || gRotationState != busyState) return;      // 已经清了，或者又来了新的一次
            gRotationBusy = NO;
            gRotationSettledAt = CFAbsoluteTimeGetCurrent();
            OSKRegionsRefresh(NO);
        });
    }
    OSKRegionsRefresh(NO);
}

void OSKRegionsStart(void) {
    int token;
    if (notify_register_dispatch(ROTATION_NOTE, &token, dispatch_get_main_queue(), ^(int t) { rotationChanged(t); }) ==
        NOTIFY_STATUS_OK)
        rotationChanged(token);         // 转屏代理已经发布过的状态
    NSNotificationCenter *wc = NSWorkspace.sharedWorkspace.notificationCenter;
    [wc addObserverForName:NSWorkspaceSessionDidResignActiveNotification object:nil queue:nil
                usingBlock:^(NSNotification *n) {
        for (int i = 0; i < OSKRegionCount; i++) clearRegionIfMine(i);
        gSessionInactive = YES;
    }];
    [wc addObserverForName:NSWorkspaceSessionDidBecomeActiveNotification object:nil queue:nil
                usingBlock:^(NSNotification *n) {
        gSessionInactive = NO;
        OSKRegionsRefresh(YES);
        // 让出控制台的会话可能晚一点才清"自己的"值（两边区域相同时会清掉我们的）：过一秒再核对一次
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), dispatch_get_main_queue(), ^{
            OSKRegionsRefresh(YES);
        });
    }];
}

// ---- 显示状态 ----
// 键盘贴屏幕底边、整屏宽（盖住程序坞）；按住收起键拖动可以抬高（位置记在偏好 KeyboardLift），拖回底边附近吸回停靠。
// 输密码的场合（锁屏、登录窗口）默认换成数字键盘：一块小面板停在右下角，不挡居中的密码框；"全键盘"换成上面的
// 完整键盘，完整键盘的收起键回到数字键盘，数字键盘的收起键（或浮动按钮）才真正收起。
#define PAD_MARGIN 16.0     // 数字键盘离屏幕右边、底边的距离（点）
@interface OSKController : NSObject <OSKKeyboardDelegate>
- (instancetype)initKiosk:(BOOL)kiosk;
- (void)fit;
- (void)raise;
- (void)screenLocked;
- (void)screenUnlocked;
- (void)shutdown;
@end

@implementation OSKController {
    BOOL _kiosk;                // 登录窗口、设置助理：键盘默认显示，没有菜单栏按钮
    BOOL _shown, _locked, _shownBeforeLock;
    BOOL _pad;                  // 面板是数字键盘（显示或收起时都记着，下次显示照它）
    NSPanel *_panel;
    OSKKeyboardView *_board;
    OSKLauncher *_launcher;
    NSRect _screen;             // 上次布局用的屏幕
    CGFloat _visibleTop, _height, _lift, _liftAtDragStart;
}

- (instancetype)initKiosk:(BOOL)kiosk {
    if ((self = [super init])) {
        _kiosk = kiosk;
        _panel = OSKMakePanel(YES);    // 不透明：WindowServer 不用和下面的窗口混合
        _board = [[OSKKeyboardView alloc] initWithFrame:NSMakeRect(0, 0, 100, 100)];
        _board.delegate = self;
        _pad = gLoginWindow;    // 登录窗口：输密码用数字键盘
        _board.pad = _pad;
        _panel.contentView = _board;
        _lift = MAX(0, [OSKDefaults() doubleForKey:@"KeyboardLift"]);
        __weak OSKController *weakSelf = self;
        _launcher = [[OSKLauncher alloc] initWithMenuBar:!kiosk action:^{ [weakSelf toggle]; }];
        _launcher.onShowWhileLocked = ^(NSWindow *window) { raiseOverLockScreen(window); };
        [self fit];
        // 设置助理：一直先显示。登录窗口：先显示数字键盘（全键盘会挡住密码框，上机反馈）。
        // 桌面：照上次注销或关机时的样子（偏好 KeyboardVisible，默认收起）
        if (kiosk || [OSKDefaults() boolForKey:@"KeyboardVisible"]) [self setShown:YES animated:NO];
    }
    return self;
}

- (CGFloat)maxLift {            // 抬高后顶边不超过菜单栏
    return MAX(0, _visibleTop - NSMinY(_screen) - _height);
}

- (NSRect)frameWithLift:(CGFloat)lift {
    return NSMakeRect(NSMinX(_screen), NSMinY(_screen) + MIN(MAX(lift, 0), [self maxLift]), NSWidth(_screen), _height);
}

// 数字键盘停在右下角：macOS 12 的密码框水平居中、在屏幕中线稍下，1024×768 横屏时面板（264 × 264）的左边在
// x = 744，离密码框右端还有一百多点
- (NSRect)padFrame {
    NSSize size = [OSKKeyboardView padSize];
    return NSMakeRect(NSMaxX(_screen) - PAD_MARGIN - size.width, NSMinY(_screen) + PAD_MARGIN, size.width, size.height);
}

- (NSRect)targetFrame {         // 显示时面板该在的位置
    return _pad ? [self padFrame] : [self frameWithLift:_lift];
}

- (BOOL)passwordEntry {         // 锁屏、登录窗口：默认用数字键盘
    return _locked || gLoginWindow;
}

// 开机时 agent 常比 WindowServer 配好屏幕早起来（没有屏幕、面板尺寸为 0），换分辨率、转屏后点数也会变：
// 屏幕参数变了就重新铺；屏幕没变不动（保留用户拖动的位置）
- (void)fit {
    NSScreen *screen = NSScreen.screens.firstObject;
    NSRect frame = screen.frame;
    if (NSIsEmptyRect(frame) || NSEqualRects(frame, _screen)) return;
    _screen = frame;
    _visibleTop = NSMaxY(screen.visibleFrame);
    _height = [OSKKeyboardView heightForScreen:frame];
    [_panel setFrame:[self targetFrame] display:_shown];
    if (_shown) [_board prepare];
    [self publishRegion];
    [_launcher screenChanged];
}

// 键盘在触摸插件那里的区域：显示中就是最终停靠的位置（动画途中也按终点算，手指落在正滑上来的键盘上照样按住），
// 收起时一开始就清掉
- (void)publishRegion {
    NSRect frame = _shown ? [self targetFrame] : NSZeroRect;
    OSKSetRegion(OSKRegionKeyboard, frame);
    _launcher.keyboardFrame = frame;    // 浮动按钮让到键盘上方（收起时回到原位）
}

- (void)animateTo:(NSRect)frame duration:(NSTimeInterval)duration then:(void (^)(void))done {
    [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
        ctx.duration = duration;
        ctx.timingFunction = OSKEase();
        [self->_panel.animator setFrame:frame display:YES];
    } completionHandler:done];
}

// 直接放到 frame：先用零时长的动画组顶掉进行中的位移动画（否则它跑完会把窗口拉回旧终点），再立即设好
- (void)placeAt:(NSRect)frame {
    [self animateTo:frame duration:0 then:nil];
    [_panel setFrame:frame display:YES];
}

// 数字键盘 ↔ 全键盘。尺寸一变图层树就整个重建，不能边动画边改尺寸：显示中先在底边下方换好尺寸，再滑上来
// （只动位置）；收起时只换尺寸，下次显示按新的样子
- (void)usePad:(BOOL)pad animated:(BOOL)animated {
    if (pad == _pad) return;
    _pad = pad;
    _board.pad = pad;
    NSRect target = [self targetFrame];
    if (!_shown) {
        [_panel orderOut:nil];      // 收起动画可能还没跑完：直接收掉
        [self placeAt:target];
        return;
    }
    animated = animated && OSKAnimationsEnabled() && !NSIsEmptyRect(_screen);
    NSRect start = target;
    if (animated) start.origin.y = NSMinY(_screen) - NSHeight(target);
    [self placeAt:start];
    [_board prepare];
    [self publishRegion];           // 触摸区域、浮动按钮的避让都按新面板的终点
    if (animated) [self animateTo:target duration:0.25 then:nil];
}

// 显示：从屏幕底边下滑上来（300 ms）；收起：滑下去（220 ms）后 orderOut。动的是窗口位置，WindowServer 直接挪
// 已有的窗口内容，键盘本身不重画
- (void)setShown:(BOOL)shown animated:(BOOL)animated {
    if (shown == _shown) {
        if (shown) [_panel orderFrontRegardless];
        return;
    }
    _shown = shown;
    // 记下桌面上用户自己选的状态；锁屏时的强制显示和登录窗口、设置助理阶段不算
    if (!_kiosk && !_locked) [OSKDefaults() setBool:shown forKey:@"KeyboardVisible"];
    NSRect target = [self targetFrame], below = target;
    below.origin.y = NSMinY(_screen) - NSHeight(target);
    animated = animated && OSKAnimationsEnabled() && !NSIsEmptyRect(_screen);
    // 先告诉启动按钮键盘停在哪（浮动按钮若要出现，一出来就在键盘上方），再改显示状态
    [self publishRegion];
    _launcher.keyboardShown = shown;
    if (shown) {
        if (!_panel.isVisible) [_panel setFrame:animated ? below : target display:NO];
        [_board prepare];
        [_panel orderFrontRegardless];
        if (_locked) raiseOverLockScreen(_panel);
        if (animated) [self animateTo:target duration:0.30 then:nil];
        else [_panel setFrame:target display:YES];
        return;
    }
    [_board reset];
    if (!animated) {
        [_panel orderOut:nil];
        return;
    }
    __weak OSKController *weakSelf = self;
    [self animateTo:below duration:0.22 then:^{
        OSKController *s = weakSelf;
        if (s && !s->_shown) [s->_panel orderOut:nil];
    }];
}

// 菜单栏、浮动按钮：开关键盘。输密码的场合弹出的总是数字键盘
- (void)toggle {
    if (!_shown && [self passwordEntry]) [self usePad:YES animated:NO];
    [self setShown:!_shown animated:YES];
}

- (void)raise {
    if (_shown) [_panel orderFrontRegardless];
    [_launcher raise];
}

// 收起键：输密码的场合，全键盘先回到数字键盘；其余情况收起
- (void)keyboardDismiss {
    if (!_pad && [self passwordEntry]) [self usePad:YES animated:YES];
    else [self setShown:NO animated:YES];
}

- (void)keyboardExpand {
    [self usePad:NO animated:YES];
}

- (void)keyboardDragBegan {
    _liftAtDragStart = NSMinY(_panel.frame) - NSMinY(_screen);
}

- (void)keyboardDraggedBy:(CGFloat)dy {
    _lift = MIN(MAX(_liftAtDragStart + dy, 0), [self maxLift]);
    [_panel setFrameOrigin:NSMakePoint(NSMinX(_screen), NSMinY(_screen) + _lift)];
}

- (void)keyboardDragEnded {
    if (_lift < 24) {           // 拖回底边附近：吸回停靠
        _lift = 0;
        if (OSKAnimationsEnabled()) [self animateTo:[self frameWithLift:0] duration:0.22 then:nil];
        else [_panel setFrame:[self frameWithLift:0] display:YES];
    }
    [OSKDefaults() setDouble:_lift forKey:@"KeyboardLift"];
    [self publishRegion];       // 拖动途中不发（手指一直按着，用不上），松手后按停下的位置发
}

// 锁屏：换到屏蔽层，弹出右下角的数字键盘（全键盘会挡住密码框，上机反馈）并抬到锁屏空间
- (void)screenLocked {
    BOOL again = _locked;           // 重复的锁屏通知：不动用户在锁屏上收起或换过的键盘
    if (!_locked) _shownBeforeLock = _shown;
    _locked = YES;
    OSKSetShielded(YES);
    _panel.level = OSKPanelLevel();
    [_launcher applyLevel];
    _launcher.locked = YES;
    [self fit];
    if (again) return;
    // 桌面上的全键盘先收掉（窗口还在用户空间），换成数字键盘后重新显示：setShown 会把它抬到锁屏空间
    [self setShown:NO animated:NO];
    [self usePad:YES animated:NO];
    [self setShown:YES animated:YES];
}

// 解锁：窗口移出锁屏空间、回到桌面层级，键盘恢复锁屏前的显示状态（锁屏时用户收起或弹出过都不算）
- (void)screenUnlocked {
    notify_post("com.refract.unlocked");           // 告诉 kbtoken 看门狗：用户解锁了，Touch ID 锁定可以复位
    if (!_locked) return;
    _locked = NO;
    leaveLockScreen();
    OSKSetShielded(_kiosk);
    _panel.level = OSKPanelLevel();
    [_launcher applyLevel];
    _launcher.locked = NO;
    // 数字键盘不留到桌面（登录窗口会话除外，那里一直是输密码的场合）：先收起再换回全键盘，免得闪一下全键盘；
    // 再恢复锁屏前的显示状态（设置助理期间保持当前的显示与否）
    BOOL show = _kiosk ? _shown : _shownBeforeLock;
    if (_pad && !gLoginWindow) {
        [self setShown:NO animated:NO];
        [self usePad:NO animated:NO];
    }
    [self setShown:show animated:NO];
    [self raise];
    OSKRegionsRefresh(YES);
}

// 退出（SIGTERM、exit）：按着的连发键补发 keyUp，清掉发给触摸插件的区域
- (void)shutdown {
    [_board releaseKeys];
    OSKRegionsClear();
}
@end

static __weak OSKController *gController;
static void shutdownAtExit(void) {
    [gController shutdown];
}

int main(int argc, char **argv) {
    BOOL login = NO, grantMode = NO, menubar = NO;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--grant")) grantMode = YES;
        else if (!strcmp(argv[i], "--login")) login = YES;
        else if (!strcmp(argv[i], "--menubar")) menubar = YES;
    }
    if (grantMode) return grant(menubar);
    // 开机时 agent 可能比登录窗口会话建好还早：连 WindowServer 被拒（SkyLight "not permitted to connect ... before
    // login"），这个进程之后也连不上，窗口永远出不来。拿不到会话就以非零退出，由 launchd（KeepAlive）稍后重新拉起
    mach_port_t ws;
    while (bootstrap_look_up(bootstrap_port, "com.apple.windowserver.active", &ws) != KERN_SUCCESS) sleep(1);
    if (!onConsole()) { sleep(3); return 1; }
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        // 登录窗口（含 Language Chooser）和设置助理期间没有可用的菜单栏，键盘常驻；设置完成后的桌面由菜单栏按钮开关
        BOOL kiosk = login || access(SETUP_DONE, F_OK) != 0;
        gLoginWindow = login;
        if (!kiosk && menubar) seedMenuBarDefaults(kCFPreferencesCurrentUser);
        OSKSetShielded(kiosk);          // 桌面用状态栏层，登录窗口、设置助理用屏蔽层（见 OSKPanelLevel）
        OSKRegionsStart();
        OSKController *ctl = [[OSKController alloc] initKiosk:kiosk];
        OSKRegionsRefresh(YES);         // 上一个实例被杀（SIGKILL）留下的区域：键盘没显示时也要清成 0
        // 退出时补发 keyUp、清区域：exit() 走 atexit；launchd 停止任务发 SIGTERM，在主线程收尾后按默认动作退出
        // （仍是被信号结束，launchd 的 KeepAlive 判断不变）
        gController = ctl;
        atexit(shutdownAtExit);
        signal(SIGTERM, SIG_IGN);
        static dispatch_source_t term;
        term = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(term, ^{
            [ctl shutdown];
            signal(SIGTERM, SIG_DFL);
            raise(SIGTERM);
        });
        dispatch_resume(term);
        [NSNotificationCenter.defaultCenter addObserverForName:NSApplicationDidChangeScreenParametersNotification
                                                        object:nil queue:nil usingBlock:^(NSNotification *n) {
            [ctl fit];
            OSKRegionsRefresh(NO);      // 屏幕宽高跟上转屏后，fit 没变位置（180°）的区域也要重新判断
        }];
        NSDistributedNotificationCenter *dnc = NSDistributedNotificationCenter.defaultCenter;
        [dnc addObserverForName:@"com.apple.screenIsLocked" object:nil queue:nil usingBlock:^(NSNotification *n) {
            [ctl screenLocked];
        }];
        [dnc addObserverForName:@"com.apple.screenIsUnlocked" object:nil queue:nil usingBlock:^(NSNotification *n) {
            [ctl screenUnlocked];
        }];
        if (!login) notify_post("com.refract.unlocked");   // Aqua 会话刚起来 = 刚登录
        if (kiosk) {
            // 登录窗口、设置助理会不断换自己的窗口，隔 0.5 秒把键盘（或浮动按钮）重新提到最前；会话没了就退出重来。
            // 只在这两个阶段跑，桌面上没有任何定时器
            __block int ticks = 0;
            NSTimer *timer = [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:YES block:^(NSTimer *t) {
                if (!onConsole()) exit(1);
                [ctl fit];
                [ctl raise];
                if (++ticks % 4 == 0) OSKRegionsRefresh(YES);    // 两个会话交接时互相清掉的区域补回来
            }];
            timer.tolerance = 0.1;
        } else {
            NSNotificationCenter *wc = NSWorkspace.sharedWorkspace.notificationCenter;
            for (NSNotificationName name in @[NSWorkspaceDidActivateApplicationNotification,
                                              NSWorkspaceActiveSpaceDidChangeNotification])
                [wc addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *n) { [ctl raise]; }];
            // 刚登录时登录窗口的键盘可能晚于我们退出、清掉同样位置的区域：启动后核对两次
            for (int64_t delay = 1; delay <= 3; delay += 2)
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, delay * (int64_t)NSEC_PER_SEC), dispatch_get_main_queue(),
                               ^{ OSKRegionsRefresh(YES); });
        }
        [NSApp run];
    }
    return 0;
}
