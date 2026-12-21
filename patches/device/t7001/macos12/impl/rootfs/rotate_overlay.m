// refract-rotate 的转屏遮罩（流程在 rotate.c）：一块全屏黑色面板，转屏前淡入成全黑，SkyLight 在黑屏下重配置，
// 新角度发布（重配置结束 + RECONFIG_SETTLE，屏幕键盘与各应用已重新布局）时再淡出。视频等内容在下面照常播放，不截图定格。
// - 窗口属于本进程：进程崩溃或被杀，WindowServer 随连接一起回收，不会留下黑屏；没有别的进程参与。
// - 层级取 CGShieldingWindowLevel()+3：高于屏幕键盘在锁屏/登录窗口用的 +2（桌面上键盘只在 NSStatusWindowLevel），盖住菜单栏、程序坞、屏幕保护程序与登录窗口；
//   不超过 kCGMaximumWindowLevel。
// - 手动锁屏时 loginwindow 只显示自己的锁屏空间（绝对层级 300）及更高层空间里的窗口，光调窗口层级没用。照搬
//   refract-osk.m 的做法：本进程建一个 300 级无管理空间，把遮罩加进去并显示。锁屏状态跟 loginwindow 的分布式通知
//   com.apple.screenIsLocked / screenIsUnlocked，启动时和每次过渡开始时另看会话字典的 CGSSessionScreenIsLocked
//   （锁屏期间启动的代理收不到之前的通知）。CGS 私有函数用 dlsym 取，缺哪个、建空间失败，就撤下遮罩
//   返回 false，rotate.c 照旧直接切换。空间同样属于本进程的连接，进程没了随之回收。
// - 不接收鼠标/触摸（ignoresMouseEvents）、不成为 key、不激活本进程、所有空间都在、登录前也能显示。
// - 遮罩是边长 = 屏幕长边的正方形，左上角对齐主屏：转屏前后两个方向都整屏盖住，不怕重配置途中露边，恢复时也不用改尺寸。
//
// 淡入淡出交给 Core Animation，不靠主线程逐帧推进：
// - 以前动的是 NSWindow 的 alphaValue（AppKit 窗口动画），每一帧都要主线程醒来给 WindowServer 发一次改透明度；
//   转屏收尾正是全系统最忙的时候（各应用按新屏幕重新布局、重画），主线程一晚到就掉帧，用户看到的是一顿一顿的淡出。
//   现在窗口透明度固定为 1，内容视图挂一个纯黑 CALayer，动它的 opacity（显式 CABasicAnimation，变黑 ease-in、
//   恢复 ease-out）：先把模型值设成终值、再加从当前呈现值出发的动画，结束后不会跳回；动画一经提交，逐帧插值与合成由
//   Core Animation 的渲染服务完成，本进程主线程忙不忙都不影响帧率。
// - 窗口不能声明为不透明（opaque = NO、背景透明）：图层半透明时要让下面的内容透出来；而且 WindowServer 只把不透明窗口
//   算作"遮挡"，以前不透明的全屏遮罩一盖上，下面所有窗口都收到遮挡状态变化（应用停画、恢复时一起重画，屏幕键盘的
//   浮动按钮也因为菜单栏"被遮住"而闪现），现在不会再触发这些。无阴影、无毛玻璃，不引起别的窗口重新合成。
// - 过渡期间不建窗口、不改尺寸；恢复（淡出）前 rotate.c 会再调 overlay_show，已经显示时什么都不做（锁屏空间也只加一次）。
// - 空闲时的开销：不透明度为 0 的图层在一个透明度为 1 的窗口里，WindowServer 并不知道它是空的，每次合成都要把整屏
//   2048×2048 的透明表面混合一遍，弱 GPU 上不能常驻。所以收尾时先把窗口 alphaValue 设 0（立即看不见、不等图层重画；
//   全透明窗口按理不再参与混合，未上机量过），空闲 IDLE_ORDER_OUT 秒后再 orderOut（这一步肯定零开销）；这段时间里又开始转屏就直接复用，不用重新排序。
//   下次显示时图层不透明度已是 0，先把窗口透明度恢复成 1 也看不出任何变化。
// - 系统很忙（1 分钟平均负载超过在线核数的 BUSY_LOAD_PER_CPU 倍）时淡变缩短到 BUSY_FADE_OUT/BUSY_FADE_IN：动画本身
//   不怕主线程忙，但 WindowServer 和 GPU 也忙时帧会稀，短一点看起来更干脆。只会缩短，rotate.c 的兜底定时器仍按原时长。
// - CATransaction 的完成回调（在主线程）对应 rotate.c 的 overlay_animation_done；被新动画顶掉或撤下的动画也会回调，
//   rotate.c 按序号丢弃。窗口不在屏上时回调可能不来，rotate.c 有定时器兜底，不会一直黑屏。
#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <dlfcn.h>
#include <math.h>
#include <stdlib.h>
#include <unistd.h>

#include "rotate_overlay.h"

#define IDLE_ORDER_OUT 3.0      // 秒：收尾后窗口还留在屏上（alpha 0）这么久，期间再转屏直接复用；之后 orderOut
#define BUSY_LOAD_PER_CPU 2.0   // 1 分钟平均负载超过 在线核数 × 这个倍数 算重负载
#define BUSY_FADE_OUT 0.10      // 秒：重负载时变黑的上限
#define BUSY_FADE_IN 0.14       // 秒：重负载时恢复的上限
#define OPACITY_KEY @"opacity"

@interface RotateOverlayPanel : NSPanel
@end
@implementation RotateOverlayPanel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

static NSPanel *panel;
static CALayer *shade;                  // 纯黑图层，动它的 opacity
static CAMediaTimingFunction *ease_in, *ease_out;
static id<NSObject> no_nap;
static double busy_load;                // 重负载门槛（BUSY_LOAD_PER_CPU × 在线核数）
static BOOL shown;                      // 本次过渡已摆好、窗口透明度为 1
static BOOL in_lock_space;              // 窗口这次上屏后已加进锁屏空间
static unsigned idle_gen;               // 每次显示/撤下加一：过期的延迟 orderOut 作废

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

// 主屏的全局矩形（左上原点）换成 AppKit 坐标下覆盖它的正方形。AppKit 换算全局坐标用的是它自己缓存的主屏高度；
// 这里也用同一个高度，缓存即使还没刷新，落到 WindowServer 的位置仍是全局 (b.origin.x, b.origin.y)
static NSRect cover_frame(void) {
    CGRect b = CGDisplayBounds(CGMainDisplayID());     // 重配置后立即是新值
    CGFloat side = MAX(b.size.width, b.size.height);
    NSScreen *primary = NSScreen.screens.firstObject;
    CGFloat top = primary ? NSMaxY(primary.frame) : b.size.height;
    return NSMakeRect(b.origin.x, top - b.origin.y - side, side, side);
}

static void place(void) {
    NSRect want = cover_frame();
    if (NSIsEmptyRect(want) || NSEqualRects(panel.frame, want)) return;
    [panel setFrame:want display:NO];
}

// 空闲一阵后再 orderOut：此前窗口透明度已是 0，WindowServer 不合成它
static void order_out_later(void) {
    unsigned gen = ++idle_gen;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(IDLE_ORDER_OUT * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        if (gen != idle_gen || shown) return;
        [panel orderOut:nil];
        in_lock_space = NO;                             // 下次上屏重新加进锁屏空间
    });
}

// 图层此刻显示的不透明度（动画途中取插值）
static float shade_opacity_now(void) {
    CALayer *p = shade.presentationLayer;
    return p ? p.opacity : shade.opacity;
}

static double adapt_duration(double alpha, double seconds) {
    double load = 0;
    if (busy_load > 0 && getloadavg(&load, 1) == 1 && load > busy_load)
        return fmin(seconds, alpha > 0.5 ? BUSY_FADE_OUT : BUSY_FADE_IN);
    return seconds;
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
        long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
        busy_load = BUSY_LOAD_PER_CPU * (ncpu > 0 ? (double)ncpu : 1);
        // defer:NO：窗口在 WindowServer 里现在就建好，第一次转屏不用再建
        panel = [[RotateOverlayPanel alloc] initWithContentRect:NSMakeRect(0, 0, 100, 100)
                                                      styleMask:NSWindowStyleMaskBorderless |
                                                                NSWindowStyleMaskNonactivatingPanel
                                                        backing:NSBackingStoreBuffered defer:NO];
        if (!panel) return false;
        panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary |
                                   NSWindowCollectionBehaviorFullScreenAuxiliary | NSWindowCollectionBehaviorIgnoresCycle;
        panel.hidesOnDeactivate = NO;
        panel.level = MIN(CGShieldingWindowLevel() + 3, CGWindowLevelForKey(kCGMaximumWindowLevelKey));
        panel.ignoresMouseEvents = YES;
        panel.canBecomeVisibleWithoutLogin = YES;
        panel.opaque = NO;                              // 见文件头：图层半透明要透出下面；也不让下面的窗口变成"被遮挡"
        panel.backgroundColor = NSColor.clearColor;
        panel.hasShadow = NO;
        panel.animationBehavior = NSWindowAnimationBehaviorNone;
        panel.releasedWhenClosed = NO;
        panel.excludedFromWindowsMenu = YES;
        panel.alphaValue = 0;                           // 空闲时为 0（随后 orderOut）；过渡期间固定为 1

        // 承载图层的视图（layer-hosting）：AppKit 不往里画东西，只跟着窗口改它的尺寸；关掉隐式动画，改尺寸、
        // 设模型值都不会自己动起来
        shade = [CALayer layer];
        shade.backgroundColor = CGColorGetConstantColor(kCGColorBlack);
        shade.opacity = 0;
        shade.actions = @{OPACITY_KEY: [NSNull null], @"bounds": [NSNull null], @"position": [NSNull null],
                          @"frame": [NSNull null], @"contentsScale": [NSNull null]};
        NSView *content = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 100, 100)];
        content.layer = shade;
        content.wantsLayer = YES;
        panel.contentView = content;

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

        // 预热：主循环跑起来后按屏幕摆好、以透明度 0 上屏一次（图层树第一次提交、后备存储都在这时建好），
        // 空闲期满自动 orderOut。第一次转屏前就已到位，变黑开头不会因为首次上屏卡一下
        dispatch_async(dispatch_get_main_queue(), ^{
            if (shown) return;                          // 已经开始转屏了
            place();
            [panel orderFrontRegardless];
            order_out_later();
        });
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
        idle_gen++;                                     // 作废等着的延迟 orderOut
        if (!shown) {
            // 过渡开头（图层不透明度此时为 0，下面几步都看不出来）：摆好、上屏、窗口透明度恢复成 1
            place();
            if (!panel.isVisible) {
                [panel orderFrontRegardless];
                in_lock_space = NO;
            }
            panel.alphaValue = 1;
            shown = YES;
        } else if (NSWidth(panel.frame) < NSWidth(cover_frame())) {
            place();                                    // 过渡途中屏幕长边变长（换了分辨率）才需要改尺寸
        }
        // 锁屏空间每次上屏只加一次：恢复前再调时不重复发 CGS 请求（锁屏状态途中变了照样补上）
        if (!in_lock_space && (screen_locked || session_says_locked())) {
            if (!raise_over_lock_screen()) {
                overlay_hide();
                return false;
            }
            in_lock_space = YES;
        }
        return true;
    }
}

void overlay_animate(double alpha, double seconds, unsigned seq) {
    @autoreleasepool {
        float to = (float)alpha, from = shade_opacity_now();
        if (seconds > 0) seconds = adapt_duration(alpha, seconds);
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        if (seconds > 0) [CATransaction setCompletionBlock:^{ overlay_animation_done(seq); }];
        // 先设模型值（动画结束、被移除后停在终值，不跳回），再加从当前呈现值出发的显式动画，同名键顶掉进行中的那个
        [shade removeAnimationForKey:OPACITY_KEY];
        shade.opacity = to;
        if (seconds > 0) {
            CABasicAnimation *fade = [CABasicAnimation animationWithKeyPath:OPACITY_KEY];
            fade.fromValue = @(from);
            fade.toValue = @(to);
            fade.duration = seconds;
            fade.timingFunction = alpha > 0.5 ? ease_in : ease_out;   // 变黑 ease-in，恢复 ease-out
            [shade addAnimation:fade forKey:OPACITY_KEY];
        }
        [CATransaction commit];
        // 立即送出，不等这一轮主循环结束：零时长的全黑紧接着就要 SLSSetDisplayRotation，动画也从现在起算
        [CATransaction flush];
    }
}

void overlay_hide(void) {
    @autoreleasepool {
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        [shade removeAnimationForKey:OPACITY_KEY];
        shade.opacity = 0;
        [CATransaction commit];
        [CATransaction flush];
        panel.alphaValue = 0;                           // 立即看不见（不等图层重画）；窗口留着，空闲期满再 orderOut
        shown = NO;
        order_out_later();
    }
}
