// 启动按钮：登录后在菜单栏放一个键盘图标（NSStatusItem），点一下显示/收起键盘。
// 菜单栏按钮看不见时（建不出来、全屏 App 或全屏空间、菜单栏自动隐藏、登录窗口、锁屏）换成浮动圆按钮：
// 半透明、可拖动（移动超过 OSK_SLOP 才算拖，否则算点按）、松手吸到最近的屏幕边、位置记在偏好里，
// 换屏幕/转屏后按记下的"哪条边 + 沿边比例"重新放回可见区内。
// 是否可见全靠通知判断（状态栏窗口遮挡状态变化、切空间、切 App、屏幕参数变化），不轮询。
// 浮动按钮显示时把它的位置发给触摸插件（OSKSetRegion），按下即按左键，慢慢点、按住拖都跟手。
//
// 偏好（defaults write com.refract.osk …）：
//   LauncherMode  auto（默认）| button（只用浮动按钮）| menubar（有菜单栏按钮就不出浮动按钮）
//   ButtonWhileKeyboardShown  YES 时键盘显示期间浮动按钮也留着（默认 NO：键盘上有收起键）
#import "osk.h"

#define BUTTON_SIZE 56.0        // 浮动按钮直径（点），手指好按
#define BUTTON_MARGIN 8.0       // 吸边后离屏幕可见区边缘的距离
enum { EDGE_LEFT, EDGE_RIGHT, EDGE_BOTTOM, EDGE_TOP };

@interface OSKFloatButton : NSView
@property (copy) void (^onTap)(void);
@property (copy) void (^onDragEnd)(void);
@property (copy) NSRect (^limit)(void);        // 拖动时限制在这个屏幕矩形里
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

@implementation OSKLauncher {
    void (^_action)(void);
    NSStatusItem *_item;
    NSImage *_icon, *_iconShown;
    NSPanel *_panel;
    OSKFloatButton *_button;
    BOOL _menuBarVisible;       // 最近一次判断：菜单栏按钮看得见
    BOOL _menuBarOnly, _keepWhileShown;
    NSRect _buttonFrame;        // 浮动按钮的停放位置（吸边动画的终点），发给触摸插件的就是它
}

- (instancetype)initWithMenuBar:(BOOL)menuBar action:(void (^)(void))action {
    if ((self = [super init])) {
        _action = [action copy];
        NSString *mode = [OSKDefaults() stringForKey:@"LauncherMode"];
        _menuBarOnly = [mode isEqualToString:@"menubar"];
        _keepWhileShown = [OSKDefaults() boolForKey:@"ButtonWhileKeyboardShown"];
        if (menuBar && ![mode isEqualToString:@"button"]) [self makeStatusItem];
        NSNotificationCenter *nc = NSNotificationCenter.defaultCenter;
        [nc addObserver:self selector:@selector(occlusionChanged:) name:NSWindowDidChangeOcclusionStateNotification
                 object:nil];
        NSNotificationCenter *wc = NSWorkspace.sharedWorkspace.notificationCenter;
        [wc addObserver:self selector:@selector(workspaceChanged:) name:NSWorkspaceActiveSpaceDidChangeNotification
                 object:nil];
        [wc addObserver:self selector:@selector(workspaceChanged:) name:NSWorkspaceDidActivateApplicationNotification
                 object:nil];
        // 刚登录时菜单栏可能还没画出来，给它一秒，免得浮动按钮先闪一下；没有菜单栏按钮也推迟到下一轮，
        // 等主程序设好键盘的初始显示状态再决定要不要出浮动按钮
        [self performSelector:@selector(evaluate) withObject:nil afterDelay:_item ? 1.0 : 0];
    }
    return self;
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
    NSWindow *w = _item.button.window;
    NSScreen *screen = w.screen;
    _menuBarVisible = _item && _item.isVisible && w && screen &&
                      (w.occlusionState & NSWindowOcclusionStateVisible) && NSIntersectsRect(w.frame, screen.frame);
    [self update];
}

- (void)update {
    BOOL want = !_menuBarVisible || _locked;
    if (_menuBarOnly && _item && !_locked) want = NO;
    if (_keyboardShown && !_keepWhileShown) want = NO;
    if (!want) {
        [_panel orderOut:nil];
        OSKSetRegion(OSKRegionButton, NSZeroRect);
        return;
    }
    BOOL wasVisible = _panel.isVisible;
    [self ensurePanel];
    if (!wasVisible) [self place];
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
    _button.limit = ^NSRect { return [weakSelf visibleFrame]; };
    _panel.contentView = _button;
    [_panel setFrame:NSMakeRect(0, 0, BUTTON_SIZE, BUTTON_SIZE) display:NO];
    _buttonFrame = _panel.frame;
}

- (NSRect)visibleFrame {
    NSScreen *screen = _panel.screen ?: NSScreen.screens.firstObject;
    return screen.visibleFrame;
}

// 记下的位置 = 哪条边 + 沿边的比例（0–1），换分辨率、转屏后照样落在可见区里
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

- (void)place {
    NSUserDefaults *d = OSKDefaults();
    NSInteger edge = [d objectForKey:@"ButtonEdge"] ? [d integerForKey:@"ButtonEdge"] : EDGE_RIGHT;
    double t = [d objectForKey:@"ButtonAlong"] ? [d doubleForKey:@"ButtonAlong"] : 0.35;
    NSRect vf = [self visibleFrame];
    if (NSIsEmptyRect(vf)) return;
    NSRect frame = [self frameForEdge:edge along:t in:vf];
    [_panel setFrame:frame display:YES];
    [self setButtonFrame:frame];
}

- (void)snap {
    NSRect vf = [self visibleFrame], f = _panel.frame;
    if (NSIsEmptyRect(vf)) return;
    NSPoint c = NSMakePoint(NSMidX(f), NSMidY(f));
    CGFloat dist[4] = {c.x - NSMinX(vf), NSMaxX(vf) - c.x, c.y - NSMinY(vf), NSMaxY(vf) - c.y};
    NSInteger edge = 0;
    for (NSInteger i = 1; i < 4; i++)
        if (dist[i] < dist[edge]) edge = i;
    NSRect inner = NSInsetRect(vf, BUTTON_MARGIN, BUTTON_MARGIN);
    double t = (edge == EDGE_LEFT || edge == EDGE_RIGHT)
                   ? (NSMinY(f) - NSMinY(inner)) / MAX(1, NSHeight(inner) - BUTTON_SIZE)
                   : (NSMinX(f) - NSMinX(inner)) / MAX(1, NSWidth(inner) - BUTTON_SIZE);
    t = MIN(MAX(t, 0), 1);
    [OSKDefaults() setInteger:edge forKey:@"ButtonEdge"];
    [OSKDefaults() setDouble:t forKey:@"ButtonAlong"];
    NSRect target = [self frameForEdge:edge along:t in:vf];
    [self setButtonFrame:target];       // 拖动途中不发（手指一直按着），松手后按吸边的终点发
    if (!OSKAnimationsEnabled()) {
        [_panel setFrame:target display:YES];
        return;
    }
    [NSAnimationContext runAnimationGroup:^(NSAnimationContext *ctx) {
        ctx.duration = 0.22;
        ctx.timingFunction = OSKEase();
        [self->_panel.animator setFrame:target display:YES];
    } completionHandler:nil];
}

- (void)screenChanged {
    if (_panel.isVisible) [self place];
    [self evaluateSoon];
}

- (void)raise {
    if (_panel.isVisible) [_panel orderFrontRegardless];
}
@end
