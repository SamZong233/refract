// 键盘视图：照 9.7 寸 iPad 的英文键盘排 4 行，上面加一行常驻的数字键 1–0（照 12.9 寸 iPad Pro，字母、123、#+=
// 三层都有），最顶上一条 macOS 快捷栏：esc、tab、⌃⌥⌘、方向键。
// 另有一个数字键盘模式（pad，锁屏和登录窗口输密码用）：右下角一块 4 × 4 格的小面板，见下面的 PAD。
//
// 渲染：本视图是 layer-hosting（图层树由我们管，AppKit 不调 drawRect）。每个键一个键帽图层（纯色 + 圆角 +
// 指定 shadowPath 的 1 点阴影，没有 backing store，也不走离屏渲染），里面一个字形图层，contents 是预渲染好、
// 多键共享的位图。按下只改那一个键帽的 backgroundColor，不重画任何东西；上档、换层才换字形图层的 contents。
// 三层键盘（字母、123、#+=）各一个容器图层，第一次用到才建，切换只改 hidden。
//
// 触摸插件只在键盘发布的区域里按下即按左键（见 refract-osk.m 的 OSKSetRegion），区域外落下的触摸仍是抬手才点、
// 长按变右键；右键也当左键处理，兜底。
// 输入：照 iPad，按下只高亮，手指可以滑到别的键，抬起时发手指下那个键（keyDown + keyUp，CGEventPost，键码按
// 美式 ANSI 布局），滑出键盘作废；系统输入法照常处理，拼音等可用。删除和方向键例外：按下就发、按住连发并逐渐加快，
// 用一个常驻但不触发的 GCD 定时器，空闲时没有任何唤醒。
#import "osk.h"
#import <Carbon/Carbon.h>

typedef NS_ENUM(uint8_t, KeyAction) {
    KA_LETTER,      // 字母：上档或大写锁定时发 shift
    KA_CHAR,        // 字符：flags 里 F_SH 表示要带 shift；有 alt 的键上档时改发 altCode
    KA_SPACE, KA_RETURN, KA_DELETE,
    KA_KEY,         // 顶栏的 esc、tab、方向键
    KA_COMBO,       // 固定组合键（撤销 ⌘Z、重做 ⇧⌘Z）：arg 是修饰键
    KA_SHIFT,
    KA_MOD,         // 顶栏的 ⌃⌥⌘：一次性，作用于下一个键
    KA_LAYER,       // 切到 arg 层
    KA_GLOBE,       // 切换输入法
    KA_DISMISS,     // 收起键盘；按住拖动可上下移动键盘（数字键盘上只收起，不拖）
    KA_FULL,        // 数字键盘的"全键盘"：换成完整键盘
    KA_FLEX,        // 顶栏中间的空位，不是键
};
enum { F_SH = 1, F_ALTSH = 2, F_FUNC = 4, F_BAR = 8, F_REPEAT = 16 };
enum { LAYER_ABC, LAYER_123, LAYER_SYM, LAYER_PAD, LAYER_COUNT };    // LAYER_PAD 只在数字键盘模式用
enum { MOD_CTRL = 1, MOD_OPT = 2, MOD_CMD = 4 };

typedef struct {
    const char *label, *alt;    // 键面文字（UTF-8）；alt 是上档字符（逗号键的 "!"）
    const char *name;           // 读屏用的名称（英文原文，显示时经 OSKLocalized 翻译），NULL 时用 label
    uint16_t code, altCode;     // kVK_*
    uint8_t action, arg, flags;
    uint8_t icon;               // 图标 + 1，0 表示文字键
    float w;                    // 宽度（单位）
} KeyDef;

#define IC(i) ((i) + 1)
#define CH(l, k) {l, NULL, NULL, kVK_ANSI_##k, 0, KA_CHAR, 0, 0, 0, 1}
#define CHS(l, k) {l, NULL, NULL, kVK_ANSI_##k, 0, KA_CHAR, 0, F_SH, 0, 1}
#define CHW(l, k, w) {l, NULL, NULL, kVK_ANSI_##k, 0, KA_CHAR, 0, 0, 0, w}
#define CHSW(l, k, w) {l, NULL, NULL, kVK_ANSI_##k, 0, KA_CHAR, 0, F_SH, 0, w}
#define LT(l, k) {l, NULL, NULL, kVK_ANSI_##k, 0, KA_LETTER, 0, 0, 0, 1}
#define DELETE {NULL, NULL, "Delete", kVK_Delete, 0, KA_DELETE, 0, F_FUNC | F_REPEAT, IC(OSKIconDelete), 1.5f}
#define RETURN {"return", NULL, "Return", kVK_Return, 0, KA_RETURN, 0, F_FUNC, 0, 2}
#define SHIFT(w) {NULL, NULL, "Shift", 0, 0, KA_SHIFT, 0, F_FUNC, IC(OSKIconShift), w}
#define LAYER(l, n, to, w) {l, NULL, n, 0, 0, KA_LAYER, to, F_FUNC, 0, w}
#define GLOBE {NULL, NULL, "Next Input Source", 0, 0, KA_GLOBE, 0, F_FUNC, IC(OSKIconGlobe), 1}
#define SPACE {NULL, NULL, "Space", kVK_Space, 0, KA_SPACE, 0, 0, 0, 6}
#define DISMISS {NULL, NULL, "Hide Keyboard", 0, 0, KA_DISMISS, 0, F_FUNC, IC(OSKIconDismiss), 1.5f}
#define W7 (9.0f / 7)           // 123、#+= 层倒数第二行 7 个键分 9 个单位
#define W10 (11.5f / 10)        // 数字行 10 个键铺满整行
#define COMBO(l, n, k, sh, w) {l, NULL, n, kVK_ANSI_##k, 0, KA_COMBO, MOD_CMD, (sh), 0, w}
// 字母层的数字键：键面上方小字是上档符号（12.9 寸 iPad Pro 的样子），上档时发 ⇧数字，由系统按布局出 !@#…
#define DIGIT(l, a, k) {l, a, NULL, kVK_ANSI_##k, kVK_ANSI_##k, KA_CHAR, 0, F_ALTSH, 0, W10}

// 数字行：字母层带上档符号；123、#+= 层没有上档键，只标数字。发的都是数字键的键码（kVK_ANSI_1…0）
static const KeyDef DIGITS[] = {DIGIT("1", "!", 1), DIGIT("2", "@", 2), DIGIT("3", "#", 3), DIGIT("4", "$", 4),
                                DIGIT("5", "%", 5), DIGIT("6", "^", 6), DIGIT("7", "&", 7), DIGIT("8", "*", 8),
                                DIGIT("9", "(", 9), DIGIT("0", ")", 0)};
static const KeyDef DIGITS_PLAIN[] = {CHW("1", 1, W10), CHW("2", 2, W10), CHW("3", 3, W10), CHW("4", 4, W10),
                                      CHW("5", 5, W10), CHW("6", 6, W10), CHW("7", 7, W10), CHW("8", 8, W10),
                                      CHW("9", 9, W10), CHW("0", 0, W10)};

// 每行 11.5 个单位：数字行 10 键各 1.15；字母行 10 键 + 删除 1.5；第二行左缩半键 + 9 键 + 换行 2；
// 第三行 ⇧1 + 9 + ⇧1.5；底行 1.5 + 1 + 空格 6 + 1.5 + 1.5
static const KeyDef ABC1[] = {LT("q", Q), LT("w", W), LT("e", E), LT("r", R), LT("t", T), LT("y", Y), LT("u", U),
                              LT("i", I), LT("o", O), LT("p", P), DELETE};
static const KeyDef ABC2[] = {LT("a", A), LT("s", S), LT("d", D), LT("f", F), LT("g", G), LT("h", H), LT("j", J),
                              LT("k", K), LT("l", L), RETURN};
static const KeyDef ABC3[] = {SHIFT(1), LT("z", Z), LT("x", X), LT("c", C), LT("v", V), LT("b", B), LT("n", N),
                              LT("m", M),
                              {",", "!", "Comma", kVK_ANSI_Comma, kVK_ANSI_1, KA_CHAR, 0, F_ALTSH, 0, 1},
                              {".", "?", "Period", kVK_ANSI_Period, kVK_ANSI_Slash, KA_CHAR, 0, F_ALTSH, 0, 1},
                              SHIFT(1.5f)};
static const KeyDef ABC4[] = {LAYER(".?123", "Numbers and Symbols", LAYER_123, 1.5f), GLOBE, SPACE,
                              LAYER(".?123", "Numbers and Symbols", LAYER_123, 1.5f), DISMISS};

// 123 层：数字已经在常驻数字行里，原来的数字那一行换成 #+= 层的第一行（括号和 # % ^ * + =），
// 这样 123 一层就有 25 个常用符号，只有 _ \ | ~ < > ` 还要再切到 #+=；#+= 层的排法不变
static const KeyDef NUM1[] = {CH("[", LeftBracket), CH("]", RightBracket), CHS("{", LeftBracket),
                              CHS("}", RightBracket), CHS("#", 3), CHS("%", 5), CHS("^", 6), CHS("*", 8),
                              CHS("+", Equal), CH("=", Equal), DELETE};
static const KeyDef NUM2[] = {CH("-", Minus), CH("/", Slash), CHS(":", Semicolon), CH(";", Semicolon), CHS("(", 9),
                              CHS(")", 0), CHS("$", 4), CHS("&", 7), CHS("@", 2), RETURN};
static const KeyDef NUM3[] = {LAYER("#+=", "More Symbols", LAYER_SYM, 1), COMBO("undo", "Undo", Z, 0, W7),
                              CHW(".", Period, W7), CHW(",", Comma, W7), CHSW("?", Slash, W7), CHSW("!", 1, W7),
                              CHW("'", Quote, W7), CHSW("\"", Quote, W7), LAYER("#+=", "More Symbols", LAYER_SYM, 1.5f)};
static const KeyDef NUM4[] = {LAYER("ABC", "Letters", LAYER_ABC, 1.5f), GLOBE, SPACE,
                              LAYER("ABC", "Letters", LAYER_ABC, 1.5f), DISMISS};

// #+= 层只放美式键盘打得出的 ASCII 符号（iPad 这里的 € £ ¥ • 没有键码，用 Unicode 串发又会被输入法当成按键），
// 和 123 层合起来正好覆盖全部 32 个 ASCII 符号（第一行与 123 层第一行相同）
static const KeyDef SYM1[] = {CH("[", LeftBracket), CH("]", RightBracket), CHS("{", LeftBracket),
                              CHS("}", RightBracket), CHS("#", 3), CHS("%", 5), CHS("^", 6), CHS("*", 8),
                              CHS("+", Equal), CH("=", Equal), DELETE};
static const KeyDef SYM2[] = {CHSW("_", Minus, W7), CHW("\\", Backslash, W7), CHSW("|", Backslash, W7),
                              CHSW("~", Grave, W7), CHSW("<", Comma, W7), CHSW(">", Period, W7), CHW("`", Grave, W7),
                              RETURN};
static const KeyDef SYM3[] = {LAYER("123", "Numbers", LAYER_123, 1), COMBO("redo", "Redo", Z, F_SH, W7),
                              CHW(".", Period, W7), CHW(",", Comma, W7), CHSW("?", Slash, W7), CHSW("!", 1, W7),
                              CHW("'", Quote, W7), CHSW("\"", Quote, W7), LAYER("123", "Numbers", LAYER_123, 1.5f)};

#define BARKEY(l, n, k) {l, NULL, n, k, 0, KA_KEY, 0, F_BAR, 0, 0.85f}
#define BARMOD(l, n, m) {l, NULL, n, 0, 0, KA_MOD, m, F_BAR, 0, 0.85f}
#define BARARROW(i, n, k) {NULL, NULL, n, k, 0, KA_KEY, 0, F_BAR | F_REPEAT, IC(i), 0.85f}
static const KeyDef BAR[] = {BARKEY("esc", "Escape", kVK_Escape), BARKEY("tab", "Tab", kVK_Tab),
                             BARMOD("⌃", "Control", MOD_CTRL), BARMOD("⌥", "Option", MOD_OPT),
                             BARMOD("⌘", "Command", MOD_CMD), {NULL, NULL, NULL, 0, 0, KA_FLEX, 0, F_BAR, 0, 0},
                             BARARROW(OSKIconLeft, "Left Arrow", kVK_LeftArrow), BARARROW(OSKIconUp, "Up Arrow", kVK_UpArrow),
                             BARARROW(OSKIconDown, "Down Arrow", kVK_DownArrow),
                             BARARROW(OSKIconRight, "Right Arrow", kVK_RightArrow)};

typedef struct {
    const KeyDef *keys;
    int count;
    float lead;     // 行首缩进（单位）；缩进处的点按算给最近的键
} RowDef;
#define N(a) (int)(sizeof(a) / sizeof(*(a)))
#define ROW(a, lead) {a, N(a), lead}
#define KEY_ROWS 5          // 每层的键行数（数字行 + 4 行），顶栏另算
static const RowDef LAYOUT[LAYER_PAD][KEY_ROWS] = {
    {ROW(DIGITS, 0), ROW(ABC1, 0), ROW(ABC2, 0.5f), ROW(ABC3, 0), ROW(ABC4, 0)},
    {ROW(DIGITS_PLAIN, 0), ROW(NUM1, 0), ROW(NUM2, 0.5f), ROW(NUM3, 0), ROW(NUM4, 0)},
    {ROW(DIGITS_PLAIN, 0), ROW(SYM1, 0), ROW(SYM2, 0.5f), ROW(SYM3, 0), ROW(NUM4, 0)},
};
static const RowDef BAR_ROW = ROW(BAR, 0);

// 数字键盘：照 iPad 的密码键盘排 1 2 3 / 4 5 6 / 7 8 9 / 全键盘 0 ⌫，右边加一列：收起，下面是占三行的换行
// （Mac 的密码框要按换行才提交）。按格子摆，不按单位宽度：KeyDef 的 w 不用
typedef struct {
    KeyDef def;
    uint8_t col, row, rows;     // 所在列、行（左上角起），竖着占几行
} PadKey;
#define FULLKB {"ABC", NULL, "Full Keyboard", 0, 0, KA_FULL, 0, F_FUNC, 0, 1}
static const PadKey PAD[] = {
    {CH("1", 1), 0, 0, 1}, {CH("2", 2), 1, 0, 1}, {CH("3", 3), 2, 0, 1}, {DISMISS, 3, 0, 1},
    {CH("4", 4), 0, 1, 1}, {CH("5", 5), 1, 1, 1}, {CH("6", 6), 2, 1, 1}, {RETURN, 3, 1, 3},
    {CH("7", 7), 0, 2, 1}, {CH("8", 8), 1, 2, 1}, {CH("9", 9), 2, 2, 1},
    {FULLKB, 0, 3, 1},     {CH("0", 0), 1, 3, 1}, {DELETE, 2, 3, 1},
};
#define PAD_COLS 4
#define PAD_ROWS 4
#define PAD_PITCH 64        // 每格（含键缝）64 点：键 56 × 56，面板 264 × 264

#define UNITS 11.5          // 每行的单位数（字母键宽 1 单位）
// 键盘最多占屏幕高度的比例。加数字行后从 0.40 提到 0.44：仍用 0.40 的话 1024×768 横屏键高只剩 39 点，
// 低于 44 点的触控下限。现在横屏行距从 63 收到 57（键高 45），面板高 304 → 337，只长约半行；
// 竖屏行距受宽度限制（unit × 0.84），不变，面板整整长一行（264 → 319）
#define SCREEN_SHARE 0.44
#define REPEAT_DELAY 0.45   // 按住多久开始连发（秒）
#define REPEAT_MAX 30.0     // 一次按住最多连发多久（秒）：收不到松开事件时也会停下
#define DOUBLE_TAP 0.35     // 两次点 shift 间隔小于它 = 大写锁定

typedef struct {
    CGFloat gap, side, top, barH, unit, pitch, keyH, radius, height;
    CGFloat fLetter, fFunc;
} Metrics;

// 横屏（宽 ≥ 900 点）键缝 12、顶栏 40；竖屏键缝 8、顶栏 36。四周留边 = 一个键缝
static Metrics baseMetrics(CGFloat width) {
    Metrics m = {0};
    BOOL wide = width >= 900;
    m.gap = wide ? 12 : 8;
    m.side = m.gap / 2;
    m.top = m.gap / 2;
    m.barH = wide ? 40 : 36;
    m.unit = (width - 2 * m.side) / UNITS;
    return m;
}

static void setPitch(Metrics *m, CGFloat pitch) {
    m->pitch = MAX(36, floor(pitch));
    m->keyH = m->pitch - m->gap;
    m->radius = MIN(7, MAX(5, round(m->keyH * 0.095)));
    m->height = m->top + m->barH + KEY_ROWS * m->pitch + m->top;
    m->fLetter = MIN(26, MAX(16, round(m->keyH * 0.40)));
    m->fFunc = MIN(18, MAX(13, round(m->keyH * 0.29)));
}

// 数字键盘：键缝 8、四周留边 4（同全键盘竖屏），尺寸固定，不随屏幕变
static Metrics padMetrics(void) {
    Metrics m = {0};
    m.gap = 8;
    m.side = m.top = m.gap / 2;
    m.unit = PAD_PITCH;
    setPitch(&m, PAD_PITCH);
    m.height = 2 * m.top + PAD_ROWS * m.pitch;
    m.fLetter = 26;     // 数字照 iPad 密码键盘放大
    m.fFunc = 15;       // "全键盘"三个字、"return" 放进 56 点宽的键
    return m;
}

static NSDictionary *noActions(void) {      // 图层属性一律立即生效，不要隐式动画
    static NSDictionary *actions;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSNull *none = NSNull.null;
        actions = @{@"contents": none, @"backgroundColor": none, @"bounds": none, @"position": none,
                    @"hidden": none, @"shadowColor": none, @"shadowPath": none, @"opacity": none,
                    @"sublayers": none, kCAOnOrderIn: none, kCAOnOrderOut: none};
    });
    return actions;
}

static NSString *str(const char *s) {
    return s ? [NSString stringWithUTF8String:s] : @"";
}

static BOOL sendsKey(const KeyDef *d) {
    switch (d->action) {
    case KA_LETTER: case KA_CHAR: case KA_SPACE: case KA_RETURN: case KA_DELETE: case KA_KEY: case KA_COMBO:
        return YES;
    default:
        return NO;
    }
}

@class OSKKeyboardView;

// 一个键：命中区、图层，兼作读屏元素
@interface OSKKey : NSAccessibilityElement
@property (nonatomic) const KeyDef *def;
@property (nonatomic) CGRect cell;          // 命中区（左上角原点，含键缝）
@property (nonatomic) int row;              // 0（数字行）到 KEY_ROWS - 1；顶栏为 -1；数字键盘为所在行（左上格）
@property (nonatomic, strong) CALayer *bg;
@property (nonatomic, strong) CALayer *glyph;
@property (nonatomic, weak) OSKKeyboardView *board;
@end

@interface OSKKeyboardView ()
- (void)tapKey:(OSKKey *)key;
- (NSString *)toggleStateForKey:(OSKKey *)key;
@end

@implementation OSKKey
- (BOOL)accessibilityPerformPress {
    [self.board tapKey:self];
    return YES;
}
- (id)accessibilityValue {             // 上档、⌃⌥⌘ 的开关状态；其他键没有
    return [self.board toggleStateForKey:self];
}
@end

@implementation OSKKeyboardView {
    CALayer *_root, *_hairline, *_barLayer;
    CALayer *_containers[LAYER_COUNT];
    NSMutableArray<OSKKey *> *_keys[LAYER_COUNT];
    NSMutableArray<OSKKey *> *_bar;
    int _labelStamp[LAYER_COUNT];       // 各层字形对应的状态版本；与 _stamp 不同说明切回来时要换字
    int _stamp;
    NSMutableDictionary<NSString *, OSKGlyph *> *_glyphs;
    NSArray *_axChildren;
    const OSKPalette *_pal;
    Metrics _m;
    CGFloat _scale;
    NSSize _built;                      // 图层树按这个尺寸建；与 bounds 不同就要重建
    BOOL _dirty;
    int _layer;
    BOOL _shift, _caps;
    uint8_t _mods;
    NSTimeInterval _lastShift;
    OSKKey *_down;                      // 手指下高亮的键（抬起时发它）
    OSKKey *_held;                      // 已发 keyDown、正在连发的键（删除、方向键）
    BOOL _tracking, _dismissGesture, _dragging;
    BOOL _viaRight;                     // 这次触摸是右键按下的（兜底：插件在区域外长按出右键）
    CGFloat _dragStart;                 // 按下那一刻的指针 y（屏幕坐标，事件自带的位置）
    dispatch_source_t _repeat;
    int _repeats;
    NSTimeInterval _heldSince;          // 连发键按下的时间
    NSString *_spaceHint;               // 切换输入法后在空格键上短暂显示的输入法名
}

+ (CGFloat)heightForScreen:(NSRect)screen {
    Metrics m = baseMetrics(screen.size.width);
    setPitch(&m, MIN(m.unit * 0.84, (screen.size.height * SCREEN_SHARE - m.barH - 2 * m.top) / KEY_ROWS));
    return m.height;
}

+ (NSSize)padSize {
    Metrics m = padMetrics();
    return NSMakeSize(2 * m.side + PAD_COLS * m.pitch, m.height);
}

- (void)setPad:(BOOL)pad {
    if (pad == _pad) return;
    [self cancelTouch];
    _pad = pad;
    _shift = _caps = NO;            // 上档等状态不能带进数字键盘（⇧数字会打出 !@#）
    _mods = 0;
    _layer = pad ? LAYER_PAD : LAYER_ABC;
    _stamp++;
    _dirty = YES;                   // 尺寸、排法都变了：下次 prepare 整个重建
    _axChildren = nil;
}

- (instancetype)initWithFrame:(NSRect)frame {
    if ((self = [super initWithFrame:frame])) {
        _root = [CALayer layer];
        _root.actions = noActions();
        self.layer = _root;         // 先设图层再 wantsLayer = layer-hosting
        self.wantsLayer = YES;
        _hairline = [CALayer layer];
        _hairline.actions = noActions();
        [_root addSublayer:_hairline];
        _glyphs = [NSMutableDictionary new];
        _scale = NSScreen.mainScreen.backingScaleFactor ?: 2;
        _dirty = YES;
        __weak OSKKeyboardView *weakSelf = self;
        _repeat = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(_repeat, ^{ [weakSelf repeatTick]; });
        dispatch_source_set_timer(_repeat, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
        dispatch_resume(_repeat);
        [self applyPalette];
    }
    return self;
}

- (void)dealloc {
    dispatch_source_cancel(_repeat);
}

- (BOOL)acceptsFirstMouse:(NSEvent *)e { return YES; }
- (BOOL)mouseDownCanMoveWindow { return NO; }

// ---- 外观、尺寸 ----

- (void)applyPalette {
    const OSKPalette *pal = OSKPaletteFor(self.effectiveAppearance);
    if (pal == _pal) return;
    _pal = pal;
    [_glyphs removeAllObjects];
    _root.backgroundColor = pal->bg;
    _hairline.backgroundColor = pal->hairline;
    self.window.backgroundColor = [NSColor colorWithCGColor:pal->bg];
    for (int l = 0; l < LAYER_COUNT; l++)
        for (OSKKey *k in _keys[l]) k.bg.shadowColor = pal->shadow;
    [self stateChanged];
    for (OSKKey *k in _bar) [self label:k];
    [self refillBar];
}

- (void)viewDidChangeEffectiveAppearance {
    [super viewDidChangeEffectiveAppearance];
    [self applyPalette];
}

- (void)viewDidMoveToWindow {
    [super viewDidMoveToWindow];
    self.window.backgroundColor = [NSColor colorWithCGColor:_pal->bg];
    [self viewDidChangeBackingProperties];
}

- (void)viewDidChangeBackingProperties {
    [super viewDidChangeBackingProperties];
    CGFloat scale = self.window.backingScaleFactor;
    if (scale > 0 && scale != _scale) {
        _scale = scale;
        _dirty = YES;
        [_glyphs removeAllObjects];
        if (self.window.isVisible) [self prepare];
    }
}

- (void)setFrameSize:(NSSize)size {
    [super setFrameSize:size];
    if (!NSEqualSizes(size, _built)) {
        _dirty = YES;
        if (self.window.isVisible) [self prepare];
    }
}

- (void)prepare {
    NSSize size = self.bounds.size;
    if (!_dirty || size.width < 100 || size.height < 100) return;
    [self cancelTouch];
    _dirty = NO;
    _built = size;
    if (_pad) {
        _m = padMetrics();
    } else {
        _m = baseMetrics(size.width);
        setPitch(&_m, (size.height - _m.barH - 2 * _m.top) / KEY_ROWS);
    }
    for (int l = 0; l < LAYER_COUNT; l++) {
        [_containers[l] removeFromSuperlayer];
        _containers[l] = nil;
        _keys[l] = nil;
    }
    [_barLayer removeFromSuperlayer];
    _barLayer = nil;
    _bar = nil;
    _hairline.frame = CGRectMake(0, size.height - 1 / _scale, size.width, 1 / _scale);
    if (!_pad) {                    // 数字键盘没有顶栏
        _barLayer = [self newContainer];
        _bar = [self buildRow:&BAR_ROW index:-1 y:_m.top height:_m.barH in:_barLayer];
    }
    [self ensureLayer:_layer];
    _containers[_layer].hidden = NO;
    _axChildren = nil;
}

- (CALayer *)newContainer {
    CALayer *c = [CALayer layer];
    c.actions = noActions();
    c.frame = CGRectMake(0, 0, _built.width, _built.height);
    [_root insertSublayer:c below:_hairline];
    return c;
}

- (void)ensureLayer:(int)l {
    if (_containers[l]) return;
    CALayer *c = [self newContainer];
    c.hidden = YES;
    NSMutableArray *keys = [NSMutableArray arrayWithCapacity:56];
    if (l == LAYER_PAD) {
        for (int i = 0; i < N(PAD); i++) {
            const PadKey *p = &PAD[i];
            CGRect cell = CGRectMake(_m.side + p->col * _m.pitch, _m.top + p->row * _m.pitch, _m.pitch,
                                     p->rows * _m.pitch);
            [keys addObject:[self makeKey:&p->def cell:cell row:p->row in:c]];
        }
    } else {
        for (int r = 0; r < KEY_ROWS; r++)
            [keys addObjectsFromArray:[self buildRow:&LAYOUT[l][r] index:r y:_m.top + _m.barH + r * _m.pitch
                                              height:_m.pitch in:c]];
    }
    _containers[l] = c;
    _keys[l] = keys;
    _labelStamp[l] = _stamp;
}

- (NSMutableArray *)buildRow:(const RowDef *)row index:(int)index y:(CGFloat)y height:(CGFloat)h in:(CALayer *)c {
    float used = row->lead;
    for (int i = 0; i < row->count; i++) used += row->keys[i].w;
    CGFloat x = _m.side + row->lead * _m.unit;
    NSMutableArray *keys = [NSMutableArray arrayWithCapacity:row->count];
    for (int i = 0; i < row->count; i++) {
        const KeyDef *d = &row->keys[i];
        CGFloat w = (d->action == KA_FLEX ? UNITS - used : d->w) * _m.unit;
        if (d->action != KA_FLEX) [keys addObject:[self makeKey:d cell:CGRectMake(x, y, w, h) row:index in:c]];
        x += w;
    }
    return keys;
}

- (CGFloat)px:(CGFloat)v {
    return round(v * _scale) / _scale;
}

// 左上角原点的矩形 → 图层坐标（左下角原点），并对齐到像素
- (CGRect)flip:(CGRect)r {
    CGFloat x0 = [self px:r.origin.x], x1 = [self px:CGRectGetMaxX(r)];
    CGFloat y0 = [self px:_built.height - CGRectGetMaxY(r)], y1 = [self px:_built.height - r.origin.y];
    return CGRectMake(x0, y0, x1 - x0, y1 - y0);
}

- (OSKKey *)makeKey:(const KeyDef *)d cell:(CGRect)cell row:(int)row in:(CALayer *)container {
    BOOL bar = (d->flags & F_BAR) != 0;
    OSKKey *k = [OSKKey new];
    k.def = d;
    k.cell = cell;
    k.row = row;
    k.board = self;
    CALayer *bg = [CALayer layer];
    bg.actions = noActions();
    bg.frame = [self flip:CGRectInset(cell, _m.gap / 2, bar ? 4 : _m.gap / 2)];
    bg.cornerRadius = bar ? 8 : _m.radius;
    if (!bar) {
        bg.shadowOpacity = 1;
        bg.shadowRadius = 0;
        bg.shadowOffset = CGSizeMake(0, -1);
        bg.shadowColor = _pal->shadow;
        CGPathRef path = CGPathCreateWithRoundedRect(bg.bounds, _m.radius, _m.radius, NULL);
        bg.shadowPath = path;       // 给了形状，阴影不用离屏渲染
        CGPathRelease(path);
    }
    CALayer *glyph = [CALayer layer];
    glyph.actions = noActions();
    glyph.contentsScale = _scale;
    [bg addSublayer:glyph];
    [container addSublayer:bg];
    k.bg = bg;
    k.glyph = glyph;
    k.accessibilityRole = NSAccessibilityButtonRole;
    k.accessibilityLabel = OSKLocalized(str(d->name ?: d->label));
    if (d->action == KA_DISMISS && !_pad) k.accessibilityHelp = OSKLocalized(@"Drag to move the keyboard");
    k.accessibilityParent = self;
    k.accessibilityFrameInParentSpace = NSRectFromCGRect(bg.frame);
    bg.backgroundColor = [self fillFor:k pressed:NO];
    [self label:k];
    return k;
}

// ---- 键的外观 ----

- (CGColorRef)fillFor:(OSKKey *)k pressed:(BOOL)pressed {
    const KeyDef *d = k.def;
    if (d->flags & F_BAR) {
        if (pressed) return _pal->funcKey;
        return (d->action == KA_MOD && (_mods & d->arg)) ? _pal->charKey : NULL;
    }
    BOOL func = (d->flags & F_FUNC) != 0;
    if (d->action == KA_SHIFT && (_shift || _caps)) func = NO;     // 上档、大写锁定时 shift 键亮起
    if (pressed) func = !func;                                      // 按下：亮键变暗、暗键变亮（iPad 的反馈）
    return func ? _pal->funcKey : _pal->charKey;
}

- (OSKGlyph *)text:(NSString *)s alt:(NSString *)alt size:(CGFloat)size secondary:(BOOL)secondary {
    NSString *key = [NSString stringWithFormat:@"t|%@|%@|%g|%d", s, alt ?: @"", size, secondary];
    OSKGlyph *g = _glyphs[key];
    if (!g) {
        g = OSKTextGlyph(s, alt, size, secondary ? _pal->text2 : _pal->text, _pal->text2, _scale);
        if (g) _glyphs[key] = g;
    }
    return g;
}

- (OSKGlyph *)icon:(OSKIcon)icon {
    CGFloat h;
    switch (icon) {
    case OSKIconDelete: h = round(_m.keyH * 0.30); break;
    case OSKIconDismiss: h = round(_m.keyH * 0.42); break;
    case OSKIconLeft: case OSKIconRight: case OSKIconUp: case OSKIconDown: h = round(_m.barH * 0.40); break;
    default: h = round(_m.keyH * 0.36); break;
    }
    NSString *key = [NSString stringWithFormat:@"i|%d|%g", icon, h];
    OSKGlyph *g = _glyphs[key];
    if (!g) {
        g = OSKIconGlyph(icon, h, _pal->text, _scale);
        if (g) _glyphs[key] = g;
    }
    return g;
}

- (OSKGlyph *)glyphFor:(OSKKey *)k {
    const KeyDef *d = k.def;
    switch (d->action) {
    case KA_LETTER:
        return [self text:(_shift || _caps) ? str(d->label).uppercaseString : str(d->label) alt:nil
                     size:_m.fLetter secondary:NO];
    case KA_CHAR:
        if (d->alt && _shift) return [self text:str(d->alt) alt:nil size:_m.fLetter secondary:NO];
        return [self text:str(d->label) alt:d->alt ? str(d->alt) : nil
                     size:strlen(d->label) == 1 ? _m.fLetter : _m.fFunc secondary:NO];
    case KA_SHIFT:
        return [self icon:_caps ? OSKIconCapsLock : _shift ? OSKIconShiftOn : OSKIconShift];
    case KA_SPACE:
        return _spaceHint ? [self text:_spaceHint alt:nil size:_m.fFunc secondary:YES] : nil;
    case KA_FULL: {                 // 系统语言是中文时显示"全键盘"，其他语言显示 ABC
        NSString *name = str(d->name), *shown = OSKLocalized(name);
        return [self text:[shown isEqualToString:name] ? str(d->label) : shown alt:nil size:_m.fFunc secondary:NO];
    }
    default:
        if (d->icon) return [self icon:(OSKIcon)(d->icon - 1)];
        return [self text:str(d->label) alt:nil size:_m.fFunc secondary:NO];
    }
}

- (void)label:(OSKKey *)k {
    OSKGlyph *g = [self glyphFor:k];
    CALayer *l = k.glyph;
    if (!g) {
        l.contents = nil;
        return;
    }
    l.contents = (__bridge id)g.image;
    CGSize b = k.bg.bounds.size;
    l.frame = CGRectMake([self px:(b.width - g.size.width) / 2], [self px:b.height / 2 - g.center], g.size.width,
                         g.size.height);
}

// 上档、大写锁定、修饰键、提示等状态变了：当前层马上换字，其他层等切过去再换
- (void)stateChanged {
    _stamp++;
    [self relabelLayer:_layer];
    [self announceToggles];
}

// 读屏：上档、大写锁定、⌃⌥⌘ 的状态变了，通知辅助功能客户端重读 value
- (void)announceToggles {
    for (OSKKey *k in _keys[_layer])
        if (k.def->action == KA_SHIFT) NSAccessibilityPostNotification(k, NSAccessibilityValueChangedNotification);
    for (OSKKey *k in _bar)
        if (k.def->action == KA_MOD) NSAccessibilityPostNotification(k, NSAccessibilityValueChangedNotification);
}

- (void)relabelLayer:(int)l {
    if (!_keys[l] || _labelStamp[l] == _stamp) return;
    _labelStamp[l] = _stamp;
    for (OSKKey *k in _keys[l]) {
        k.bg.backgroundColor = [self fillFor:k pressed:k == _down];
        [self label:k];
    }
}

- (void)refillBar {
    for (OSKKey *k in _bar) k.bg.backgroundColor = [self fillFor:k pressed:k == _down];
    [self announceToggles];
}

// ---- 触摸（指针）事件 ----

- (OSKKey *)keyAt:(CGPoint)p {      // p：左上角原点
    if (_layer == LAYER_PAD) return [self padKeyAt:p];
    if (p.y < _m.top + _m.barH) {
        for (OSKKey *k in _bar)
            if (p.x >= CGRectGetMinX(k.cell) && p.x < CGRectGetMaxX(k.cell)) return k;
        return nil;                 // 顶栏中间的空位不算
    }
    int row = MAX(0, MIN(KEY_ROWS - 1, (int)floor((p.y - _m.top - _m.barH) / _m.pitch)));
    OSKKey *best = nil;
    CGFloat bestDistance = CGFLOAT_MAX;
    for (OSKKey *k in _keys[_layer]) {      // 键缝、行首缩进、左右留边都算给最近的键，手指不会落空
        if (k.row != row) continue;
        CGRect c = k.cell;
        CGFloat dist = p.x < CGRectGetMinX(c) ? CGRectGetMinX(c) - p.x
                     : p.x > CGRectGetMaxX(c) ? p.x - CGRectGetMaxX(c) : 0;
        if (dist < bestDistance) {
            best = k;
            bestDistance = dist;
            if (dist == 0) break;
        }
    }
    return best;
}

// 数字键盘：换行键占三行，不能按行找；取离手指最近的键（键缝、四周留边都算给它，手指不会落空）
- (OSKKey *)padKeyAt:(CGPoint)p {
    OSKKey *best = nil;
    CGFloat bestDistance = CGFLOAT_MAX;
    for (OSKKey *k in _keys[LAYER_PAD]) {
        CGRect c = k.cell;
        CGFloat dx = MAX(0, MAX(CGRectGetMinX(c) - p.x, p.x - CGRectGetMaxX(c)));
        CGFloat dy = MAX(0, MAX(CGRectGetMinY(c) - p.y, p.y - CGRectGetMaxY(c)));
        CGFloat dist = hypot(dx, dy);
        if (dist < bestDistance) {
            best = k;
            bestDistance = dist;
            if (dist == 0) break;
        }
    }
    return best;
}

// 一次触摸：按下时高亮手指下的键，滑动时高亮跟着走，抬起时发手指下那个键（iPad 的做法）；滑出键盘就作废。
// 例外：删除和方向键按下就发、按住连发，抬起发 keyUp，滑动不换键；从收起键开始的触摸是"点按收起 / 拖动移键盘"。
- (BOOL)firesOnPress:(OSKKey *)k {
    return (k.def->flags & F_REPEAT) != 0;
}

- (void)highlight:(OSKKey *)k on:(BOOL)on {
    k.bg.backgroundColor = [self fillFor:k pressed:on];
}

- (void)mouseDown:(NSEvent *)e {
    if (_dirty) return;
    [self cancelTouch];             // 上一次触摸没收到抬起（不该发生）：先收尾
    _viaRight = NO;
    NSPoint p = [self convertPoint:e.locationInWindow fromView:nil];
    OSKKey *k = [self keyAt:CGPointMake(p.x, _built.height - p.y)];
    _tracking = YES;
    _down = k;
    if (!k) return;                 // 顶栏空位：不高亮，但滑到键上照样跟
    if ([self firesOnPress:k]) {
        [self post:k down:YES autorepeat:NO];   // 先发事件再改颜色
        _held = k;
        _heldSince = NSProcessInfo.processInfo.systemUptime;
        [self armRepeat:REPEAT_DELAY];
    } else if (k.def->action == KA_DISMISS && !_pad) {     // 数字键盘的收起键只能点，不拖
        _dismissGesture = YES;
        _dragging = NO;
        _dragStart = OSKEventScreenLocation(e).y;   // 按下那一刻的位置；处理到这里时光标可能已经跟着手指走了
    }
    [self highlight:k on:YES];
}

- (void)mouseDragged:(NSEvent *)e {
    if (!_tracking) return;
    if (_dismissGesture) {
        CGFloat dy = OSKEventScreenLocation(e).y - _dragStart;     // 屏幕坐标：窗口自己在动，不能用窗口内坐标
        if (!_dragging) {
            if (fabs(dy) < OSK_SLOP) return;
            _dragging = YES;
            [self.delegate keyboardDragBegan];
        }
        [self.delegate keyboardDraggedBy:dy];
        return;
    }
    NSPoint p = [self convertPoint:e.locationInWindow fromView:nil];
    if (!NSPointInRect(p, self.bounds)) {           // 滑出键盘：这次触摸作废
        [self cancelTouch];
        return;
    }
    if (_held) return;                              // 连发键不跟着滑
    OSKKey *k = [self keyAt:CGPointMake(p.x, _built.height - p.y)];
    if (k == _down) return;
    if (_down) [self highlight:_down on:NO];
    _down = k;
    if (k) [self highlight:k on:YES];
}

- (void)mouseUp:(NSEvent *)e {
    if (!_tracking || _viaRight) return;
    [self finishTouch];
}

// 右键当左键用（兜底：插件没拿到区域、或在区域外长按时出的是右键单击，按下、抬起一起到）
- (void)rightMouseDown:(NSEvent *)e {
    if (_tracking) return;
    [self mouseDown:e];
    _viaRight = _tracking;
}
- (void)rightMouseDragged:(NSEvent *)e {
    if (_viaRight) [self mouseDragged:e];
}
- (void)rightMouseUp:(NSEvent *)e {
    if (!_tracking || !_viaRight) return;
    _viaRight = NO;
    [self finishTouch];
}

- (void)finishTouch {
    _tracking = NO;
    if (_held) {
        [self endHeld];
        return;
    }
    OSKKey *k = _down;
    _down = nil;
    if (_dismissGesture) {
        _dismissGesture = NO;
        [self highlight:k on:NO];
        BOOL dragged = _dragging;
        _dragging = NO;
        if (dragged) [self.delegate keyboardDragEnded];
        else [self.delegate keyboardDismiss];
        return;
    }
    if (k) [self activate:k];
}

// 抬起时生效：先发按键事件（keyDown + keyUp），再改任何外观
- (void)activate:(OSKKey *)k {
    const KeyDef *d = k.def;
    if (sendsKey(d)) {
        [self post:k down:YES autorepeat:NO];
        [self post:k down:NO autorepeat:NO];
        [self highlight:k on:NO];
        [self consumeOneShot];
        return;
    }
    switch (d->action) {
    case KA_SHIFT: [self tapShift]; break;
    case KA_MOD: _mods ^= d->arg; [self announceToggles]; break;
    case KA_LAYER: [self showLayer:d->arg]; break;
    case KA_GLOBE: [self nextInputSource]; break;
    case KA_DISMISS: [self highlight:k on:NO]; [self.delegate keyboardDismiss]; return;
    case KA_FULL: [self highlight:k on:NO]; [self.delegate keyboardExpand]; return;    // 会切模式、重建键：先取消高亮
    default: break;
    }
    [self highlight:k on:NO];       // 按状态取色：上档、锁定、⌃⌥⌘ 选中后的样子
}

// 上档和 ⌃⌥⌘ 只管下一个键；大写锁定一直保持
- (void)consumeOneShot {
    BOOL modsChanged = _mods != 0;
    _mods = 0;
    if (_shift) {
        _shift = NO;
        [self stateChanged];
    }
    if (modsChanged) [self refillBar];
}

- (void)endHeld {                   // 连发键抬起（或滑出）：停连发、发 keyUp
    OSKKey *k = _held;
    if (!k) return;
    _held = nil;
    _down = nil;
    [self disarmRepeat];
    [self post:k down:NO autorepeat:NO];
    [self highlight:k on:NO];
    [self consumeOneShot];
}

- (void)cancelTouch {
    if (_held) [self endHeld];      // 已经发了 keyDown 的必须配一个 keyUp
    if (_down) [self highlight:_down on:NO];
    _down = nil;
    if (_dismissGesture && _dragging) [self.delegate keyboardDragEnded];
    _dismissGesture = _dragging = NO;
    _tracking = _viaRight = NO;
}

- (void)releaseKeys {
    [self cancelTouch];
}

- (void)tapKey:(OSKKey *)k {        // 读屏的"按下"动作
    [self cancelTouch];
    [self activate:k];
}

- (void)tapShift {
    NSTimeInterval now = NSProcessInfo.processInfo.systemUptime;
    if (_caps) {
        _caps = _shift = NO;
    } else if (_shift && now - _lastShift < DOUBLE_TAP) {
        _caps = YES;
        _shift = NO;
    } else {
        _shift = !_shift;
    }
    _lastShift = now;
    [self stateChanged];
}

- (void)showLayer:(int)layer {
    if (layer == _layer) return;
    [self ensureLayer:layer];
    _containers[_layer].hidden = YES;
    _layer = layer;
    if (_shift) {
        _shift = NO;
        _stamp++;
    }
    [self relabelLayer:layer];
    _containers[layer].hidden = NO;
    _axChildren = nil;
    NSAccessibilityPostNotification(self, NSAccessibilityLayoutChangedNotification);
}

- (void)reset {
    [self cancelTouch];
    int home = _pad ? LAYER_PAD : LAYER_ABC;
    if (!_shift && !_caps && !_mods && _layer == home) return;
    _shift = _caps = NO;
    _mods = 0;
    if (_containers[home]) [self showLayer:home];
    else _layer = home;
    [self stateChanged];
    [self refillBar];
}

// ---- 发键 ----

- (void)post:(OSKKey *)k down:(BOOL)isDown autorepeat:(BOOL)autorepeat {
    const KeyDef *d = k.def;
    CGKeyCode code = d->code;
    CGEventFlags flags = 0;
    if (d->alt && _shift) {
        code = d->altCode;
        if (d->flags & F_ALTSH) flags |= kCGEventFlagMaskShift;
    } else if ((d->flags & F_SH) || _shift || (_caps && d->action == KA_LETTER)) {
        flags |= kCGEventFlagMaskShift;
    }
    uint8_t mods = _mods | (d->action == KA_COMBO ? d->arg : 0);
    if (mods & MOD_CTRL) flags |= kCGEventFlagMaskControl;
    if (mods & MOD_OPT) flags |= kCGEventFlagMaskAlternate;
    if (mods & MOD_CMD) flags |= kCGEventFlagMaskCommand;
    // 不预先建 CGEventSource：开机早期建的源在会话建好后失效，再用时 SkyLight 清理旧源死锁在自己的锁上（风火轮）
    CGEventRef e = CGEventCreateKeyboardEvent(NULL, code, isDown);
    if (!e) return;
    CGEventSetFlags(e, flags);
    if (autorepeat) CGEventSetIntegerValueField(e, kCGKeyboardEventAutorepeat, 1);
    CGEventPost(kCGHIDEventTap, e);
    CFRelease(e);
}

- (void)armRepeat:(double)after {
    dispatch_source_set_timer(_repeat, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(after * NSEC_PER_SEC)),
                              DISPATCH_TIME_FOREVER, NSEC_PER_MSEC);
}

- (void)disarmRepeat {
    _repeats = 0;
    dispatch_source_set_timer(_repeat, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
}

// 每次连发前确认手指还按着：松开事件可能丢（窗口被移走、事件被别的进程吃掉），这时按键会一直连发下去。
// 指针按键都没按着、或者已经连发了 REPEAT_MAX 秒，就当抬起处理（发 keyUp）。
// 这时要把整次触摸作废（cancelTouch 清掉 _tracking/_viaRight），不能只 endHeld：endHeld 不清 _tracking，
// 同一次按压后面迟到的 mouseDragged 会按手指位置重新选键，mouseUp 再把它发出去，凭空多一次删除或方向键。
// 作废后这次按压剩下的拖动、抬起事件都因 _tracking 为 NO 直接忽略，下一次按下照常开始
- (void)repeatTick {
    if (!_held) {
        [self disarmRepeat];
        return;
    }
    if (!(NSEvent.pressedMouseButtons & 3) || NSProcessInfo.processInfo.systemUptime - _heldSince > REPEAT_MAX) {
        [self cancelTouch];             // 内含 endHeld：停连发、补 keyUp、取消高亮
        return;
    }
    [self post:_held down:YES autorepeat:YES];
    _repeats++;
    [self armRepeat:MAX(0.035, 0.100 - 0.004 * _repeats)];     // 100 ms 起，每次快 4 ms，最快 35 ms
}

// 地球键：按系统已启用的键盘输入源轮换（ABC、拼音……），不依赖 ⌃空格 快捷键的设置
- (void)nextInputSource {
    NSDictionary *filter = @{
        (__bridge NSString *)kTISPropertyInputSourceCategory: (__bridge NSString *)kTISCategoryKeyboardInputSource,
        (__bridge NSString *)kTISPropertyInputSourceIsSelectCapable: @YES,
    };
    CFArrayRef list = TISCreateInputSourceList((__bridge CFDictionaryRef)filter, false);
    if (!list) return;
    CFIndex n = CFArrayGetCount(list), i = 0;
    TISInputSourceRef current = TISCopyCurrentKeyboardInputSource();
    NSString *currentID = current ? (__bridge NSString *)TISGetInputSourceProperty(current, kTISPropertyInputSourceID)
                                  : nil;
    for (; i < n; i++) {
        TISInputSourceRef s = (TISInputSourceRef)CFArrayGetValueAtIndex(list, i);
        if ([currentID isEqualToString:(__bridge NSString *)TISGetInputSourceProperty(s, kTISPropertyInputSourceID)])
            break;
    }
    if (n > 1 || (n == 1 && i == n)) {
        TISInputSourceRef next = (TISInputSourceRef)CFArrayGetValueAtIndex(list, i < n ? (i + 1) % n : 0);
        if (TISSelectInputSource(next) == noErr)
            [self showSpaceHint:(__bridge NSString *)TISGetInputSourceProperty(next, kTISPropertyLocalizedName)];
    }
    if (current) CFRelease(current);
    CFRelease(list);
}

- (void)showSpaceHint:(NSString *)name {
    _spaceHint = [name copy];
    [self stateChanged];
    [NSObject cancelPreviousPerformRequestsWithTarget:self selector:@selector(clearSpaceHint) object:nil];
    [self performSelector:@selector(clearSpaceHint) withObject:nil afterDelay:1.5];
}

- (void)clearSpaceHint {
    _spaceHint = nil;
    [self stateChanged];
}

// ---- 读屏 ----

- (NSString *)toggleStateForKey:(OSKKey *)k {
    switch (k.def->action) {
    case KA_SHIFT: return OSKLocalized(_caps ? @"Caps Lock" : _shift ? @"On" : @"Off");
    case KA_MOD: return OSKLocalized((_mods & k.def->arg) ? @"On" : @"Off");
    default: return nil;
    }
}

- (BOOL)isAccessibilityElement { return YES; }
- (NSAccessibilityRole)accessibilityRole { return NSAccessibilityGroupRole; }
- (NSString *)accessibilityLabel { return OSKLocalized(@"On-Screen Keyboard"); }
- (NSArray *)accessibilityChildren {
    if (!_axChildren) _axChildren = [(_bar ?: @[]) arrayByAddingObjectsFromArray:_keys[_layer] ?: @[]];
    return _axChildren;
}
@end
