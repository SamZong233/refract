// refract-rotate 的转屏遮罩（流程在 rotate.c）：一块全屏黑色面板，转屏前淡入成全黑，SkyLight 在黑屏下重配置，
// 新角度发布（重配置结束 + RECONFIG_SETTLE，屏幕键盘与各应用已重新布局）时再淡出。视频等内容在下面照常播放，不截图定格。
// - 窗口属于本进程：进程崩溃或被杀，WindowServer 随连接一起回收，不会留下黑屏；没有别的进程参与。
// - 层级取 CGShieldingWindowLevel()+3：高于屏幕键盘在锁屏/登录窗口用的 +2（桌面上键盘只在 NSStatusWindowLevel），盖住菜单栏、程序坞、屏幕保护程序与登录窗口；
//   不超过 kCGMaximumWindowLevel。
// - 手动锁屏时 loginwindow 只显示自己的锁屏空间（绝对层级 300）及更高层空间里的窗口，光调窗口层级没用。照搬
//   refract-osk.m 的做法：本进程建一个 300 级无管理空间，把遮罩加进去并显示。锁屏状态跟 loginwindow 的分布式通知
//   com.apple.screenIsLocked / screenIsUnlocked，启动时和每次显示前另看会话字典的 CGSSessionScreenIsLocked
//   （锁屏期间启动的代理收不到之前的通知）。CGS 私有函数用 dlsym 取，缺哪个、建空间失败，就撤下遮罩
//   返回 false，rotate.c 照旧直接切换。空间同样属于本进程的连接，进程没了随之回收。
// - 不接收鼠标/触摸（ignoresMouseEvents）、不成为 key、不激活本进程、所有空间都在、登录前也能显示。
// - 透明度用 AppKit 的窗口动画（WindowServer 合成窗口 alpha，本进程不画任何内容），面板只建一次，反复使用。
// - 遮罩是边长 = 屏幕长边的正方形，左上角对齐主屏：转屏前后两个方向都整屏盖住，不怕重配置途中露边。
#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>

#include "rotate_overlay.h"

@interface RotateOverlayPanel : NSPanel
@end
@implementation RotateOverlayPanel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

static NSPanel *panel;
static CAMediaTimingFunction *ease_in, *ease_out;
static id<NSObject> no_nap;

// 锁屏空间（同 refract-osk.m 的 raiseOverLockScreen；kSLSSpaceAbsoluteLevelScreenLock = 300）
enum { LOCK_SPACE_LEVEL = 300 };
static struct {
    int (*main_connection)(void);
    unsigned long long (*space_create)(int cid, int type, void *options);
    void (*space_set_level)(int cid, unsigned long long space, int level);
    void (*add_windows)(int cid, CFArrayRef windows, CFArrayRef spaces);
    void (*show_spaces)(int cid, CFArrayRef spaces);
} cgs;
static unsigned long long lock_space;
static BOOL screen_locked;

static bool raise_over_lock_screen(void) {
    if (!cgs.main_connection || !cgs.space_create || !cgs.space_set_level || !cgs.add_windows || !cgs.show_spaces)
        return false;
    if (panel.windowNumber <= 0) return false;         // 还没真正建出窗口
    int cid = cgs.main_connection();
    if (!lock_space) {
        lock_space = cgs.space_create(cid, 1, NULL);
        if (!lock_space) return false;
        cgs.space_set_level(cid, lock_space, LOCK_SPACE_LEVEL);
    }
    // ARC 下 (__bridge CFArrayRef)@[...] 存进 C 指针时，临时数组在这条语句后就可以释放；用 NSArray 局部变量持有到调用结束
    NSArray *windows = @[@(panel.windowNumber)], *spaces = @[@(lock_space)];
    cgs.add_windows(cid, (__bridge CFArrayRef)windows, (__bridge CFArrayRef)spaces);
    cgs.show_spaces(cid, (__bridge CFArrayRef)spaces);
    return true;
}

// 会话字典里的锁屏标记：锁屏时 loginwindow 置 CGSSessionScreenIsLocked = YES，没锁时一般没有这个键。
// refract-osk.m 记录过 21G115 上没见到这个键，所以只把"有且为 YES"当锁屏，其余仍以分布式通知为准
static BOOL session_says_locked(void) {
    CFDictionaryRef session = CGSessionCopyCurrentDictionary();
    if (!session) return NO;
    CFTypeRef value = CFDictionaryGetValue(session, CFSTR("CGSSessionScreenIsLocked"));
    BOOL locked = value && CFGetTypeID(value) == CFBooleanGetTypeID() && CFBooleanGetValue(value);
    CFRelease(session);
    return locked;
}

bool overlay_init(void) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];   // 不进程序坞、没有菜单栏（同 refract-osk）
        // 成了 AppKit 应用后，没有可见窗口时会被 App Nap：定时器被合并推迟，重配置收尾、淡出都会拖长。
        // 这个活动只关 App Nap，不阻止空闲睡眠和显示器睡眠
        no_nap = [NSProcessInfo.processInfo beginActivityWithOptions:NSActivityUserInitiatedAllowingIdleSystemSleep
                                                              reason:@"refract-rotate 转屏需要及时响应"];
        ease_in = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseIn];
        ease_out = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseOut];
        // defer:YES：第一次转屏才建窗口后备存储
        panel = [[RotateOverlayPanel alloc] initWithContentRect:NSMakeRect(0, 0, 100, 100)
                                                      styleMask:NSWindowStyleMaskBorderless |
                                                                NSWindowStyleMaskNonactivatingPanel
                                                        backing:NSBackingStoreBuffered defer:YES];
        if (!panel) return false;
        panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary |
                                   NSWindowCollectionBehaviorFullScreenAuxiliary | NSWindowCollectionBehaviorIgnoresCycle;
        panel.hidesOnDeactivate = NO;
        panel.level = MIN(CGShieldingWindowLevel() + 3, CGWindowLevelForKey(kCGMaximumWindowLevelKey));
        panel.ignoresMouseEvents = YES;
        panel.canBecomeVisibleWithoutLogin = YES;
        panel.opaque = YES;
        panel.backgroundColor = NSColor.blackColor;
        panel.hasShadow = NO;
        panel.animationBehavior = NSWindowAnimationBehaviorNone;
        panel.releasedWhenClosed = NO;
        panel.excludedFromWindowsMenu = YES;
        panel.alphaValue = 0;

        cgs.main_connection = (int (*)(void))dlsym(RTLD_DEFAULT, "CGSMainConnectionID");
        cgs.space_create = (unsigned long long (*)(int, int, void *))dlsym(RTLD_DEFAULT, "CGSSpaceCreate");
        cgs.space_set_level = (void (*)(int, unsigned long long, int))dlsym(RTLD_DEFAULT, "CGSSpaceSetAbsoluteLevel");
        cgs.add_windows = (void (*)(int, CFArrayRef, CFArrayRef))dlsym(RTLD_DEFAULT, "CGSAddWindowsToSpaces");
        cgs.show_spaces = (void (*)(int, CFArrayRef))dlsym(RTLD_DEFAULT, "CGSShowSpaces");
        NSDistributedNotificationCenter *dnc = NSDistributedNotificationCenter.defaultCenter;
        [dnc addObserverForName:@"com.apple.screenIsLocked" object:nil queue:nil
                     usingBlock:^(NSNotification *n) { (void)n; screen_locked = YES; }];
        [dnc addObserverForName:@"com.apple.screenIsUnlocked" object:nil queue:nil
                     usingBlock:^(NSNotification *n) { (void)n; screen_locked = NO; }];
        // 代理在锁屏期间被拉起（崩溃后 KeepAlive 重启、快速切换用户）时收不到之前的锁屏通知：启动时读一次会话字典
        screen_locked = session_says_locked();
        return true;
    }
}

void overlay_run(void) { [NSApp run]; }

bool overlay_reduce_motion(void) {
    @autoreleasepool {
        return NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceMotion;
    }
}

bool overlay_show(void) {
    @autoreleasepool {
        CGRect b = CGDisplayBounds(CGMainDisplayID());   // 全局坐标（左上原点），重配置后立即是新值
        CGFloat side = MAX(b.size.width, b.size.height);
        // AppKit 换算到全局坐标用的是它自己缓存的主屏高度；这里也用同一个高度，缓存即使还没刷新，
        // 落到 WindowServer 的位置仍是全局 (b.origin.x, b.origin.y)
        NSScreen *primary = NSScreen.screens.firstObject;
        CGFloat top = primary ? NSMaxY(primary.frame) : b.size.height;
        [panel setFrame:NSMakeRect(b.origin.x, top - b.origin.y - side, side, side) display:NO];
        [panel orderFrontRegardless];
        if ((screen_locked || session_says_locked()) && !raise_over_lock_screen()) {
            [panel orderOut:nil];
            return false;
        }
        return true;
    }
}

void overlay_animate(double alpha, double seconds, unsigned seq) {
    @autoreleasepool {
        if (seconds <= 0) {
            // 零时长的动画组顶掉进行中的同属性动画，再直接设值
            [NSAnimationContext runAnimationGroup:^(NSAnimationContext *context) {
                context.duration = 0;
                panel.animator.alphaValue = alpha;
            }];
            panel.alphaValue = alpha;
            return;
        }
        [NSAnimationContext runAnimationGroup:^(NSAnimationContext *context) {
            context.duration = seconds;
            context.timingFunction = alpha > 0.5 ? ease_in : ease_out;   // 变黑 ease-in，恢复 ease-out
            panel.animator.alphaValue = alpha;
        } completionHandler:^{ overlay_animation_done(seq); }];
    }
}

void overlay_hide(void) {
    @autoreleasepool {
        [panel orderOut:nil];
        panel.alphaValue = 0;
    }
}
