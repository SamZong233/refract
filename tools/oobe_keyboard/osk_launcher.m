// 启动按钮：登录后在菜单栏放一个键盘图标（NSStatusItem），桌面上再常驻一个浮动圆按钮，两个都能显示/收起键盘。
// 浮动圆按钮：半透明、可拖动（移动超过 OSK_SLOP 才算拖，否则算点按）、松手吸到最近的屏幕边、位置记在偏好里，
// 换屏幕/转屏后按记下的"哪条边 + 沿边比例"直接放回可见区内（转屏时在黑场下完成，不做位移动画）。
// 键盘显示期间按钮留在键盘上方的可见区里（右下角的数字键盘则是它旁边，同一条边、同一比例），键盘弹出/收起时
// 跟着平移，不挡键。
// 菜单栏按钮看不见时（建不出来、登录窗口、锁屏）浮动按钮是唯一入口。auto 模式下按通知判断菜单栏是否可见
// （状态栏窗口遮挡状态变化、切空间、切 App、屏幕参数变化），不轮询；转屏中和刚转完、屏幕参数刚变时先不判断，
// 免得重配置途中的遮挡变化让按钮闪现。
// 浮动按钮显示时把它停放的位置发给触摸插件（OSKSetRegion），按下即按左键，慢慢点、按住拖都跟手。
//
// 偏好（defaults write com.refract.osk …）：
//   LauncherMode  both（默认：菜单栏按钮和浮动按钮都在）| auto（以前的默认：菜单栏按钮看不见时才出浮动按钮）
//                 | button（只用浮动按钮）| menubar（有菜单栏按钮就不出浮动按钮）
//   ButtonWhileKeyboardShown  键盘显示期间浮动按钮也留着（桌面默认 YES，按钮让到键盘上方；登录窗口、设置助理默认 NO：
//                 键盘一直在，上面有收起键，收起后才出按钮）
// 改完重启 agent 生效：launchctl kickstart -k gui/$UID/com.refract.osk
#import "osk.h"

#define BUTTON_SIZE 56.0        // 浮动按钮直径（点），手指好按
#define BUTTON_MARGIN 8.0       // 吸边后离屏幕可见区边缘的距离
enum { EDGE_LEFT, EDGE_RIGHT, EDGE_BOTTOM, EDGE_TOP };

@interface OSKFloatButton : NSView
@property (copy) void (^onTap)(void);
@property (copy) void (^onDragEnd)(void);
@property (copy) NSRect (^limit)(void);        // 拖动时限制在这个屏幕矩形里
@property (readonly) BOOL tracking;            // 手指正按着（拖动中不从外面挪窗口）
@end

@implementation OSKFloatButton {
    CALayer *_disc, *_glyph;
    NSPoint _start, _origin;    // 按下那一刻的指针位置（事件自带的位置）、窗口原点（屏幕坐标）
    BOOL _tracking, _dragging;
    BOOL _viaRight;             // 这次按下是右键（插件在区域外的长按会变成右键）
}

- (instancetype)initWithFrame:(NSRect)frame {
    if ((self = [super initWithFrame:frame])) {
        CALayer *root = [CALayer layer];
        self.layer = root;
        self.wantsLayer = YES;
        _disc = [CALayer layer];
        _disc.frame = CGRectMake(0, 0, BUTTON_SIZE, BUTTON_SIZE);
        _disc.cornerRadius = BUTTON_SIZE / 2;
        _disc.borderWidth = 1;
        CGColorRef rim = CGColorCreateSRGB(1, 1, 1, 0.18);         // 一圈细亮边：深色背景上也看得出轮廓
        _disc.borderColor = rim;
        CGColorRelease(rim);
        [root addSublayer:_disc];
        _glyph = [CALayer layer];
        [_disc addSublayer:_glyph];
        [self setPressed:NO animated:NO];
    }
    return self;
}

- (void)viewDidMoveToWindow {
    [super viewDidMoveToWindow];
    CGFloat scale = self.window.backingScaleFactor ?: 2;
    CGColorRef white = CGColorCreateSRGB(0.96, 0.96, 0.96, 1);
    OSKGlyph *g = OSKIconGlyph(OSKIconKeyboard, 20, white, scale);
    CGColorRelease(white);
    _disc.borderWidth = 1 / scale;
    _glyph.contentsScale = scale;
    _glyph.contents = (__bridge id)g.image;
    _glyph.frame = CGRectMake(round((BUTTON_SIZE - g.size.width) / 2 * scale) / scale,
                              round((BUTTON_SIZE - g.size.height) / 2 * scale) / scale, g.size.width, g.size.height);
}

- (BOOL)tracking { return _tracking; }
- (BOOL)acceptsFirstMouse:(NSEvent *)e { return YES; }
- (BOOL)mouseDownCanMoveWindow { return NO; }

// 按下：底色加深并缩到 0.97（立即）；松开 150 ms 缓回
- (void)setPressed:(BOOL)pressed animated:(BOOL)animated {
    [CATransaction begin];
    [CATransaction setDisableActions:!animated];
    [CATransaction setAnimationDuration:0.15];
    [CATransaction setAnimationTimingFunction:OSKEase()];
    CGColorRef fill = CGColorCreateSRGB(0.11, 0.11, 0.12, pressed ? 0.82 : 0.62);
    _disc.backgroundColor = fill;
    CGColorRelease(fill);
    _disc.transform = pressed ? CATransform3DMakeScale(0.97, 0.97, 1) : CATransform3DIdentity;
    [CATransaction commit];
}

- (void)mouseDown:(NSEvent *)e {
    _viaRight = NO;
    _start = OSKEventScreenLocation(e);
    _origin = self.window.frame.origin;
    _tracking = YES;
    _dragging = NO;
    [self setPressed:YES animated:NO];
}

- (void)mouseDragged:(NSEvent *)e {
    if (!_tracking) return;
    NSPoint p = OSKEventScreenLocation(e);
    CGFloat dx = p.x - _start.x, dy = p.y - _start.y;
    if (!_dragging && hypot(dx, dy) < OSK_SLOP) return;
    _dragging = YES;
    NSRect limit = self.limit ? self.limit() : NSZeroRect;
    NSPoint o = NSMakePoint(_origin.x + dx, _origin.y + dy);
    if (!NSIsEmptyRect(limit)) {
        o.x = MIN(MAX(o.x, NSMinX(limit)), NSMaxX(limit) - BUTTON_SIZE);
        o.y = MIN(MAX(o.y, NSMinY(limit)), NSMaxY(limit) - BUTTON_SIZE);
    }
    [self.window setFrameOrigin:o];
}

- (void)mouseUp:(NSEvent *)e {
    if (!_tracking || _viaRight) return;
    [self finishPress];
}

- (void)finishPress {
    _tracking = NO;
    [self setPressed:NO animated:YES];
    if (_dragging) {
        if (self.onDragEnd) self.onDragEnd();
    } else if (self.onTap) {
        self.onTap();
    }
    _dragging = NO;
}

// 右键当左键用（兜底：插件没拿到区域、按在区域外长按时出的是右键单击）
- (void)rightMouseDown:(NSEvent *)e {
    if (_tracking) return;
    [self mouseDown:e];
    _viaRight = YES;
}
- (void)rightMouseDragged:(NSEvent *)e {
    if (_viaRight) [self mouseDragged:e];
}
- (void)rightMouseUp:(NSEvent *)e {
    if (!_tracking || !_viaRight) return;
    _viaRight = NO;
    [self finishPress];
}

- (BOOL)isAccessibilityElement { return YES; }
- (NSAccessibilityRole)accessibilityRole { return NSAccessibilityButtonRole; }
- (NSString *)accessibilityLabel { return OSKLocalized(@"On-Screen Keyboard"); }
- (NSString *)accessibilityHelp { return OSKLocalized(@"Show or Hide On-Screen Keyboard"); }
- (BOOL)accessibilityPerformPress {
    if (self.onTap) self.onTap();
    return YES;
}
@end

typedef NS_ENUM(int, OSKLauncherMode) { OSKModeBoth, OSKModeAuto, OSKModeButton, OSKModeMenuBar };
#define SCREEN_QUIET 0.5        // 秒：屏幕参数变了之后这么久内不判断菜单栏是否可见（auto 模式）
#define MOVE_DURATION 0.22      // 秒：吸边、给键盘让位的平移

@implementation OSKLauncher {
    void (^_action)(void);
    NSStatusItem *_item;
    NSImage *_icon, *_iconShown;
    NSPanel *_panel;
    OSKFloatButton *_button;
    OSKLauncherMode _mode;
    BOOL _menuBarVisible;       // 最近一次判断：菜单栏按钮看得见（只有 auto 模式用）
    BOOL _keepWhileShown;
    NSRect _buttonFrame;        // 浮动按钮的停放位置（平移动画的终点），发给触摸插件的就是它
    NSRect _placedIn;           // 上次摆放时的屏幕可见区：变了说明换了屏幕/转了屏，直接放不做动画
    CFAbsoluteTime _quietUntil; // 屏幕参数刚变：到这时之前不判断菜单栏是否可见
}

static OSKLauncherMode modeFromDefaults(void) {
    NSString *mode = [OSKDefaults() stringForKey:@"LauncherMode"];
    if ([mode isEqualToString:@"auto"]) return OSKModeAuto;
    if ([mode isEqualToString:@"button"]) return OSKModeButton;
    if ([mode isEqualToString:@"menubar"]) return OSKModeMenuBar;
    return OSKModeBoth;         // 没设或不认识的值
}

- (instancetype)initWithMenuBar:(BOOL)menuBar action:(void (^)(void))action {
    if ((self = [super init])) {
        _action = [action copy];
        _mode = modeFromDefaults();
        // 没设时：桌面（有菜单栏）默认留着；登录窗口、设置助理键盘常驻、上面有收起键，默认不留
        NSUserDefaults *d = OSKDefaults();
        _keepWhileShown = [d objectForKey:@"ButtonWhileKeyboardShown"] ? [d boolForKey:@"ButtonWhileKeyboardShown"] : menuBar;
        if (menuBar && _mode != OSKModeButton) [self makeStatusItem];
        if ([self tracksMenuBar]) {
            NSNotificationCenter *nc = NSNotificationCenter.defaultCenter;
            [nc addObserver:self selector:@selector(occlusionChanged:) name:NSWindowDidChangeOcclusionStateNotification
                     object:nil];
            NSNotificationCenter *wc = NSWorkspace.sharedWorkspace.notificationCenter;
            [wc addObserver:self selector:@selector(workspaceChanged:) name:NSWorkspaceActiveSpaceDidChangeNotification
                     object:nil];
            [wc addObserver:self selector:@selector(workspaceChanged:) name:NSWorkspaceDidActivateApplicationNotification
                     object:nil];
        }
        // auto 模式刚登录时菜单栏可能还没画出来，给它一秒，免得浮动按钮先闪一下；其余推迟到下一轮，
        // 等主程序设好键盘的初始显示状态再决定要不要出浮动按钮
        [self performSelector:@selector(evaluate) withObject:nil afterDelay:[self tracksMenuBar] ? 1.0 : 0];
    }
    return self;
}

// 只有 auto 模式、且真有菜单栏按钮时，浮动按钮的去留取决于菜单栏是否可见
- (BOOL)tracksMenuBar {
    return _mode == OSKModeAuto && _item;
}

- (void)makeStatusItem {
    _item = [NSStatusBar.systemStatusBar statusItemWithLength:NSVariableStatusItemLength];
    NSStatusBarButton *button = _item.button;
    if (!button) {
        [NSStatusBar.systemStatusBar removeStatusItem:_item];
        _item = nil;
        return;
    }
    _icon = OSKTemplateImage(OSKIconKeyboard, 15);
    _iconShown = OSKTemplateImage(OSKIconKeyboardFill, 15);    // 键盘显示中：实心图标
    button.image = _icon;
    button.target = self;
    button.action = @selector(statusClicked:);
    button.toolTip = OSKLocalized(@"Show or Hide On-Screen Keyboard");
    button.accessibilityLabel = OSKLocalized(@"On-Screen Keyboard");
}

- (void)statusClicked:(id)sender {
    _action();
}

- (void)setKeyboardShown:(BOOL)shown {
    _keyboardShown = shown;
    _item.button.image = shown ? _iconShown : _icon;
    [self update];
}

// 键盘停靠位置变了（弹出、收起、拖动松手、屏幕变了）：按钮挪到不挡键的地方。同一屏幕上跟着键盘平移，
// 换屏幕/转屏时直接放（见 placeAllowingAnimation:）
- (void)setKeyboardFrame:(NSRect)frame {
    if (NSEqualRects(frame, _keyboardFrame)) return;
    _keyboardFrame = frame;
    if (_panel.isVisible && !_button.tracking) [self placeAllowingAnimation:YES];
}

- (void)setLocked:(BOOL)locked {
    _locked = locked;
    [self update];
}

- (void)occlusionChanged:(NSNotification *)n {
    if (_item && n.object == _item.button.window) [self evaluateSoon];
}

- (void)workspaceChanged:(NSNotification *)n {     // 切空间、切 App（全屏 App 会收起菜单栏）
    [self evaluateSoon];
}

- (void)evaluateSoon {          // 菜单栏滑进滑出有动画：等它停下再判断，也把一串通知合成一次
    [NSObject cancelPreviousPerformRequestsWithTarget:self selector:@selector(evaluate) object:nil];
    [self performSelector:@selector(evaluate) withObject:nil afterDelay:0.3];
}

- (void)evaluate {
    if ([self tracksMenuBar]) {
        // 转屏中、刚转完、屏幕参数刚变：遮挡状态还在变（遮罩、重配置），这时判断会让按钮闪现，等安定了再看
        if (OSKRotationSettling() || CFAbsoluteTimeGetCurrent() < _quietUntil) {
            [self evaluateSoon];
            return;
        }
        NSWindow *w = _item.button.window;
        NSScreen *screen = w.screen;
        _menuBarVisible = _item.isVisible && w && screen && (w.occlusionState & NSWindowOcclusionStateVisible) &&
                          NSIntersectsRect(w.frame, screen.frame);
    }
    [self update];
}

- (BOOL)wantButton {
    if (_keyboardShown && !_keepWhileShown) return NO;
    if (_locked || !_item) return YES;      // 锁屏、没有菜单栏按钮（登录窗口、设置助理、建不出来）：只能靠浮动按钮
    switch (_mode) {
    case OSKModeMenuBar: return NO;
    case OSKModeAuto: return !_menuBarVisible;
    default: return YES;                    // both、button
    }
}

- (void)update {
    if (![self wantButton]) {
        [_panel orderOut:nil];
        OSKSetRegion(OSKRegionButton, NSZeroRect);
        return;
    }
    BOOL wasVisible = _panel.isVisible;
    [self ensurePanel];
    if (!wasVisible) [self placeAllowingAnimation:NO];
    [_panel orderFrontRegardless];
    if (_locked && self.onShowWhileLocked) self.onShowWhileLocked(_panel);
    OSKSetRegion(OSKRegionButton, _buttonFrame);
}

- (void)setButtonFrame:(NSRect)frame {
    _buttonFrame = frame;
    if (_panel.isVisible) OSKSetRegion(OSKRegionButton, frame);
}

- (void)applyLevel {
    _panel.level = OSKPanelLevel();
}

- (void)ensurePanel {
    if (_panel) return;
    _panel = OSKMakePanel(NO);
    _panel.backgroundColor = NSColor.clearColor;
    _button = [[OSKFloatButton alloc] initWithFrame:NSMakeRect(0, 0, BUTTON_SIZE, BUTTON_SIZE)];
    __weak OSKLauncher *weakSelf = self;
    _button.onTap = ^{
        OSKLauncher *s = weakSelf;
        if (s) s->_action();
    };
    _button.onDragEnd = ^{ [weakSelf snap]; };
    _button.limit = ^NSRect { return [weakSelf usableFrame]; };
    _panel.contentView = _button;
    [_panel setFrame:NSMakeRect(0, 0, BUTTON_SIZE, BUTTON_SIZE) display:NO];
    _buttonFrame = _panel.frame;
}

- (NSRect)visibleFrame {
    NSScreen *screen = _panel.screen ?: NSScreen.screens.firstObject;
    return screen.visibleFrame;
}

// 按钮能停的区域：屏幕可见区；键盘显示（且按钮留着）时去掉键盘占的部分。不铺满屏宽的键盘（锁屏、登录窗口
// 右下角的数字键盘）用它旁边整屏高的一条（取宽的一边）：按钮在底边时仍贴底边，不会被抬到屏幕中部、靠近居中的
// 密码框。整屏宽的键盘优先用上方，上方放不下（键盘被拖得很高）就用下方，都放不下才和键盘重叠
- (NSRect)usableFrame {
    NSRect vf = [self visibleFrame], kb = _keyboardFrame;  // 收起时主程序已设成 NSZeroRect
    if (NSIsEmptyRect(vf) || NSIsEmptyRect(kb) || !NSIntersectsRect(vf, kb)) return vf;
    CGFloat need = BUTTON_SIZE + 2 * BUTTON_MARGIN;
    if (NSWidth(kb) < NSWidth(vf)) {
        NSRect left = vf, right = vf;
        left.size.width = MAX(0, NSMinX(kb) - NSMinX(vf));
        right.origin.x = MIN(NSMaxX(vf), NSMaxX(kb));
        right.size.width = NSMaxX(vf) - NSMinX(right);
        NSRect side = NSWidth(left) >= NSWidth(right) ? left : right;
        if (NSWidth(side) >= need) return side;
    }
    NSRect above = vf;
    above.origin.y = MAX(NSMinY(vf), NSMaxY(kb));
    above.size.height = NSMaxY(vf) - NSMinY(above);
    if (NSHeight(above) >= need) return above;
    NSRect below = vf;
    below.size.height = MIN(NSMaxY(vf), NSMinY(kb)) - NSMinY(vf);
    if (NSHeight(below) >= need) return below;
    return vf;
}

// 记下的位置 = 哪条边 + 沿边的比例（0–1），换分辨率、转屏、键盘弹出后照样落在可停区域里
- (NSRect)frameForEdge:(NSInteger)edge along:(double)t in:(NSRect)vf {
    NSRect inner = NSInsetRect(vf, BUTTON_MARGIN, BUTTON_MARGIN);
    t = MIN(MAX(t, 0), 1);
    CGFloat x = NSMinX(inner) + t * MAX(0, NSWidth(inner) - BUTTON_SIZE);
    CGFloat y = NSMinY(inner) + t * MAX(0, NSHeight(inner) - BUTTON_SIZE);
    switch (edge) {
    case EDGE_LEFT: x = NSMinX(inner); break;
    case EDGE_BOTTOM: y = NSMinY(inner); break;
    case EDGE_TOP: y = NSMaxY(inner) - BUTTON_SIZE; break;
    default: x = NSMaxX(inner) - BUTTON_SIZE; break;
    }
    return NSMakeRect(round(x), round(y), BUTTON_SIZE, BUTTON_SIZE);
}

// 挪到 target：先把终点发给触摸插件（动画途中手指落在终点照样按住）。不做动画时用零时长的动画组顶掉进行中的
// 平移，免得它跑完又把窗口拉回旧终点
- (void)moveTo:(NSRect)target animated:(BOOL)animated {
    if (NSEqualRects(target, _buttonFrame) && NSEqualRects(_panel.frame, target)) return;
    [self setButtonFrame:target];
    [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
        ctx.duration = animated ? MOVE_DURATION : 0;
        ctx.timingFunction = OSKEase();
        [self->_panel.animator setFrame:target display:YES];
    } completionHandler:nil];
    if (!animated) [_panel setFrame:target display:YES];
}

// 按记下的边和比例摆到可停区域里。allowAnimation 时（键盘弹出/收起）平移过去；屏幕可见区变了（换屏幕、转屏，
// 黑场下完成）、正在转屏、关了动画时直接放
- (void)placeAllowingAnimation:(BOOL)allowAnimation {
    NSUserDefaults *d = OSKDefaults();
    NSInteger edge = [d objectForKey:@"ButtonEdge"] ? [d integerForKey:@"ButtonEdge"] : EDGE_RIGHT;
    double t = [d objectForKey:@"ButtonAlong"] ? [d doubleForKey:@"ButtonAlong"] : 0.35;
    NSRect vf = [self visibleFrame], area = [self usableFrame];
    if (NSIsEmptyRect(area)) return;
    BOOL sameScreen = NSEqualRects(vf, _placedIn);
    _placedIn = vf;
    BOOL animated = allowAnimation && sameScreen && _panel.isVisible && !OSKRotationSettling() && OSKAnimationsEnabled();
    [self moveTo:[self frameForEdge:edge along:t in:area] animated:animated];
}

- (void)snap {
    NSRect area = [self usableFrame], f = _panel.frame;
    if (NSIsEmptyRect(area)) return;
    NSPoint c = NSMakePoint(NSMidX(f), NSMidY(f));
    CGFloat dist[4] = {c.x - NSMinX(area), NSMaxX(area) - c.x, c.y - NSMinY(area), NSMaxY(area) - c.y};
    NSInteger edge = 0;
    for (NSInteger i = 1; i < 4; i++)
        if (dist[i] < dist[edge]) edge = i;
    NSRect inner = NSInsetRect(area, BUTTON_MARGIN, BUTTON_MARGIN);
    double t = (edge == EDGE_LEFT || edge == EDGE_RIGHT)
                   ? (NSMinY(f) - NSMinY(inner)) / MAX(1, NSHeight(inner) - BUTTON_SIZE)
                   : (NSMinX(f) - NSMinX(inner)) / MAX(1, NSWidth(inner) - BUTTON_SIZE);
    t = MIN(MAX(t, 0), 1);
    [OSKDefaults() setInteger:edge forKey:@"ButtonEdge"];
    [OSKDefaults() setDouble:t forKey:@"ButtonAlong"];
    _placedIn = [self visibleFrame];
    // 拖动途中不发区域（手指一直按着），松手后按吸边的终点发
    [self moveTo:[self frameForEdge:edge along:t in:area] animated:OSKAnimationsEnabled()];
}

// 屏幕参数变了（转屏、换分辨率）：按钮一直留着，只按新屏幕直接摆好（转屏时还在黑场下）；auto 模式等安定了再判断菜单栏
- (void)screenChanged {
    _quietUntil = CFAbsoluteTimeGetCurrent() + SCREEN_QUIET;
    if (_panel.isVisible && !_button.tracking) [self placeAllowingAnimation:NO];
    if ([self tracksMenuBar]) [self evaluateSoon];
}

- (void)raise {
    if (_panel.isVisible) [_panel orderFrontRegardless];
}
@end
