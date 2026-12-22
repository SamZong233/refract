// refract-osk 各部分共用的声明：绘图（osk_art.m）、键盘视图（osk_keyboard.m）、启动按钮（osk_launcher.m），
// 主程序（refract-osk.m）负责模式、显示状态、锁屏和 TCC 授权。
// 编译：-fobjc-arc，arm64 -mcpu=apple-a8 -mmacosx-version-min=12.0（见 patches/system/macos12/impl/rootfs/oobe_keyboard.py）
#import <Cocoa/Cocoa.h>
#import <QuartzCore/QuartzCore.h>

// ---- 通用 ----
#define OSK_SLOP 8.0                // 指针移动超过这个距离（点）才算拖动，否则算点按
NSUserDefaults *OSKDefaults(void);  // 偏好域 com.refract.osk（defaults write com.refract.osk …）
NSPanel *OSKMakePanel(BOOL opaque); // 不抢焦点、所有空间可见、不进调度中心的置顶面板
CAMediaTimingFunction *OSKEase(void);   // 全程序唯一的缓动曲线
BOOL OSKAnimationsEnabled(void);    // 系统"减弱动态效果"或偏好 Animations = NO 时关掉位移动画
NSPoint OSKEventScreenLocation(NSEvent *e);  // 事件发生那一刻的指针位置（AppKit 全局坐标），不受窗口移动、处理延迟影响

// 读屏文字：key 是英文原文；系统首选语言是中文时查程序内的简体中文表（Bundle 里有 .lproj 时以它为准）
NSString *OSKLocalized(NSString *key);

// 面板层级：桌面上用状态栏层（在普通窗口、浮动面板、程序坞之上，菜单、弹出菜单之下）；登录窗口、设置助理和
// 锁屏时用屏蔽层（盖过 loginwindow 自己的窗口）。OSKSetShielded 只改以后的默认值，已有面板由调用方重设 level
NSWindowLevel OSKPanelLevel(void);
void OSKSetShielded(BOOL shielded);

// ---- 屏幕键盘区域（发给触摸插件 touch_plugin.c）----
// 落在这些区域里的触摸由插件按下即按左键（键盘才能按住连发、高亮），区域外仍是"抬手才点、长按右键"。
// frame 是 AppKit 全局坐标（左下角原点、点），NSZeroRect 表示不显示；只在值真的变了时才发通知
typedef NS_ENUM(int, OSKRegion) { OSKRegionKeyboard, OSKRegionButton, OSKRegionCount };
void OSKSetRegion(OSKRegion region, NSRect frame);
void OSKRegionsStart(void);         // 主程序启动时调一次：跟踪转屏状态、会话切换
void OSKRegionsRefresh(BOOL force); // 屏幕参数变了：按当前屏幕重算；force 时不管缓存，重写一遍通知状态
void OSKRegionsClear(void);         // 退出：把仍是本进程写的区域清成 0
BOOL OSKRotationSettling(void);     // 正在转屏（com.refract.display-rotation 位 17），或刚转完不到 1 秒：屏幕与各窗口还在变，
                                    // 遮挡、可见区这类判断先别下结论

// ---- 绘图 ----
typedef NS_ENUM(int, OSKIcon) {
    OSKIconShift, OSKIconShiftOn, OSKIconCapsLock, OSKIconDelete, OSKIconGlobe, OSKIconDismiss,
    OSKIconKeyboard, OSKIconKeyboardFill, OSKIconLeft, OSKIconRight, OSKIconUp, OSKIconDown,
};

// 一套外观的颜色（sRGB，常驻不释放）
typedef struct {
    CGColorRef bg, hairline, charKey, funcKey, shadow, text, text2;
} OSKPalette;

const OSKPalette *OSKPaletteFor(NSAppearance *appearance);
NSSize OSKIconSize(OSKIcon icon, CGFloat height);           // 各图标按自己的宽高比
void OSKDrawIcon(OSKIcon icon, NSRect box, NSColor *color);  // 画进当前 NSGraphicsContext
NSImage *OSKTemplateImage(OSKIcon icon, CGFloat height);     // 菜单栏用的模板图（系统按菜单栏配色着色）

// 预渲染好的字形位图：直接当 layer.contents，同一张图可被多个图层共享（显存里只有一份）
@interface OSKGlyph : NSObject
@property (readonly) CGImageRef image;
@property (readonly) CGSize size;       // 点
@property (readonly) CGFloat center;    // 视觉中心离图底多高（点）：按它把字放在键的正中
@end
OSKGlyph *OSKTextGlyph(NSString *text, NSString *alt, CGFloat fontSize, CGColorRef color, CGColorRef altColor,
                       CGFloat scale);
OSKGlyph *OSKIconGlyph(OSKIcon icon, CGFloat height, CGColorRef color, CGFloat scale);

// ---- 键盘视图 ----
@protocol OSKKeyboardDelegate <NSObject>
- (void)keyboardDismiss;                // 点了收起键
- (void)keyboardExpand;                 // 数字键盘上点了"全键盘"
- (void)keyboardDragBegan;              // 按住收起键拖动：整块键盘上下移动（iPad 的"取消停靠"手势）
- (void)keyboardDraggedBy:(CGFloat)dy;  // 相对拖动起点，向上为正
- (void)keyboardDragEnded;
@end

@interface OSKKeyboardView : NSView
@property (weak) id<OSKKeyboardDelegate> delegate;
+ (CGFloat)heightForScreen:(NSRect)screen;
+ (NSSize)padSize;  // 数字键盘面板的尺寸（点），与屏幕无关
// 数字键盘模式（锁屏、登录窗口输密码）：0–9、删除、换行、收起、"全键盘"。切换时清掉上档等状态、图层树作废，
// 调用方随后把面板改成对应尺寸（padSize 或整屏宽 × heightForScreen）
@property (nonatomic) BOOL pad;
- (void)prepare;    // 显示前调用：尺寸变过就重建图层树（隐藏时不建，省内存和开机时间）
- (void)reset;      // 收起时：抬起按住的键，清掉上档、大写锁定、修饰键，回到字母层（数字键盘模式不变）
- (void)releaseKeys;    // 退出前：已经发了 keyDown 的键补发 keyUp（不改上档等状态）
@end

// ---- 启动按钮：菜单栏按钮 + 浮动圆按钮（桌面上默认两个都在，见 osk_launcher.m 的 LauncherMode）----
@interface OSKLauncher : NSObject
- (instancetype)initWithMenuBar:(BOOL)menuBar action:(void (^)(void))action;
@property (nonatomic) BOOL keyboardShown;
@property (nonatomic) NSRect keyboardFrame;     // 键盘停靠的位置（AppKit 全局坐标，收起时 NSZeroRect）：浮动按钮避开它
@property (nonatomic) BOOL locked;      // 锁屏时菜单栏不可用，只能用浮动按钮
@property (copy) void (^onShowWhileLocked)(NSWindow *window);   // 锁屏时浮动按钮显示出来后调（抬到锁屏空间）
- (void)screenChanged;
- (void)raise;
- (void)applyLevel;     // 层级默认值（OSKPanelLevel）变了：浮动按钮面板跟着改
@end
