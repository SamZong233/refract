// 绘图：配色、矢量图标、预渲染字形位图。
// 键上的字和图标只在布局、换外观、换上档时渲染一次，之后按键只改图层属性，不再画任何东西。
#import "osk.h"
#import <CoreText/CoreText.h>

static CGColorRef rgb(int r, int g, int b) {
    return CGColorCreateSRGB(r / 255.0, g / 255.0, b / 255.0, 1);
}

const OSKPalette *OSKPaletteFor(NSAppearance *appearance) {
    static OSKPalette light, dark;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        // 两套都取 iPadOS 15 键盘的灰阶：字符键最亮、功能键暗一档，键下沿 1 点实色阴影。全是不透明色，
        // 合成时不用混合
        light = (OSKPalette){.bg = rgb(209, 211, 217), .hairline = rgb(184, 187, 194), .charKey = rgb(255, 255, 255),
                             .funcKey = rgb(172, 177, 187), .shadow = rgb(136, 138, 142), .text = rgb(17, 17, 17),
                             .text2 = rgb(108, 108, 114)};
        dark = (OSKPalette){.bg = rgb(36, 36, 38), .hairline = rgb(20, 20, 22), .charKey = rgb(99, 99, 102),
                            .funcKey = rgb(66, 66, 69), .shadow = rgb(14, 14, 15), .text = rgb(237, 237, 237),
                            .text2 = rgb(161, 161, 166)};
    });
    NSAppearanceName name =
        [appearance bestMatchFromAppearancesWithNames:@[NSAppearanceNameAqua, NSAppearanceNameDarkAqua]];
    return [name isEqualToString:NSAppearanceNameDarkAqua] ? &dark : &light;
}

// ---- 矢量图标（照 SF Symbols 的 shift / capslock.fill / delete.left / globe / keyboard 的形状画） ----

NSSize OSKIconSize(OSKIcon icon, CGFloat h) {
    switch (icon) {
    case OSKIconDelete: return NSMakeSize(round(h * 1.32), h);
    case OSKIconKeyboard:
    case OSKIconKeyboardFill: return NSMakeSize(round(h * 1.45), h);
    case OSKIconDismiss: return NSMakeSize(round(h * 1.2), h);
    default: return NSMakeSize(h, h);
    }
}

static void keyboardIcon(NSRect r, CGFloat lw, BOOL fill, NSColor *color) {
    CGFloat W = r.size.width, H = r.size.height;
    NSRect body = NSMakeRect(r.origin.x, r.origin.y + H * 0.06, W, H * 0.88);
    NSBezierPath *outline = [NSBezierPath bezierPathWithRoundedRect:body xRadius:H * 0.16 yRadius:H * 0.16];
    outline.lineWidth = lw;
    [color set];
    if (fill) [outline fill];
    else [outline stroke];
    // 键：两排方点加一根空格条；实心版把它们挖空
    NSGraphicsContext *ctx = NSGraphicsContext.currentContext;
    [ctx saveGraphicsState];
    if (fill) ctx.compositingOperation = NSCompositingOperationDestinationOut;
    CGFloat d = MAX(1.0, round(H * 0.13 * 2) / 2);
    NSBezierPath *keys = [NSBezierPath bezierPath];
    for (int i = 0; i < 5; i++)
        [keys appendBezierPathWithRect:NSMakeRect(r.origin.x + W * (0.17 + i * 0.165) - d / 2,
                                                  r.origin.y + H * 0.66 - d / 2, d, d)];
    for (int i = 0; i < 4; i++)
        [keys appendBezierPathWithRect:NSMakeRect(r.origin.x + W * (0.25 + i * 0.167) - d / 2,
                                                  r.origin.y + H * 0.45 - d / 2, d, d)];
    [keys appendBezierPathWithRect:NSMakeRect(r.origin.x + W * 0.3, r.origin.y + H * 0.25 - d / 2, W * 0.4, d)];
    [keys fill];
    [ctx restoreGraphicsState];
}

void OSKDrawIcon(OSKIcon icon, NSRect box, NSColor *color) {
    CGFloat lw = MAX(1.0, round(box.size.height / 14 * 2) / 2);    // 线宽随图标大小，按半点取整
    NSRect r = NSInsetRect(box, lw / 2, lw / 2);                    // 描边不出界
    CGFloat X0 = r.origin.x, Y0 = r.origin.y, W = r.size.width, H = r.size.height;
#define P(x, y) NSMakePoint(X0 + (x) * W, Y0 + (y) * H)
    [color set];
    NSBezierPath *p = [NSBezierPath bezierPath];
    p.lineWidth = lw;
    p.lineJoinStyle = NSLineJoinStyleRound;
    p.lineCapStyle = NSLineCapStyleRound;
    switch (icon) {
    case OSKIconShift:
    case OSKIconShiftOn:
    case OSKIconCapsLock: {
        BOOL caps = icon == OSKIconCapsLock;
        CGFloat mid = caps ? 0.62 : 0.52, bot = caps ? 0.34 : 0.04;
        [p moveToPoint:P(0.5, 1)];
        [p lineToPoint:P(0.98, mid)];
        [p lineToPoint:P(0.70, mid)];
        [p lineToPoint:P(0.70, bot)];
        [p lineToPoint:P(0.30, bot)];
        [p lineToPoint:P(0.30, mid)];
        [p lineToPoint:P(0.02, mid)];
        [p closePath];
        if (icon != OSKIconShift) [p fill];
        [p stroke];
        if (caps) {
            NSRect bar = NSMakeRect(X0 + W * 0.30 - lw / 2, Y0, W * 0.40 + lw, MAX(lw * 1.5, H * 0.13));
            [[NSBezierPath bezierPathWithRoundedRect:bar xRadius:lw / 2 yRadius:lw / 2] fill];
        }
        break;
    }
    case OSKIconDelete: {
        [p moveToPoint:P(0, 0.5)];
        [p lineToPoint:P(0.3, 0.98)];
        [p lineToPoint:P(1, 0.98)];
        [p lineToPoint:P(1, 0.02)];
        [p lineToPoint:P(0.3, 0.02)];
        [p closePath];
        CGFloat cx = X0 + W * 0.64, cy = Y0 + H * 0.5, s = H * 0.17;
        [p moveToPoint:NSMakePoint(cx - s, cy - s)];
        [p lineToPoint:NSMakePoint(cx + s, cy + s)];
        [p moveToPoint:NSMakePoint(cx - s, cy + s)];
        [p lineToPoint:NSMakePoint(cx + s, cy - s)];
        [p stroke];
        break;
    }
    case OSKIconGlobe: {
        [p appendBezierPathWithOvalInRect:r];
        [p appendBezierPathWithOvalInRect:NSMakeRect(X0 + W * 0.28, Y0, W * 0.44, H)];
        [p moveToPoint:P(0, 0.5)];
        [p lineToPoint:P(1, 0.5)];
        [p moveToPoint:P(0.5, 0)];
        [p lineToPoint:P(0.5, 1)];
        [p moveToPoint:P(0.086, 0.22)];
        [p lineToPoint:P(0.914, 0.22)];
        [p moveToPoint:P(0.086, 0.78)];
        [p lineToPoint:P(0.914, 0.78)];
        [p stroke];
        break;
    }
    case OSKIconKeyboard:
    case OSKIconKeyboardFill:
        keyboardIcon(r, lw, icon == OSKIconKeyboardFill, color);
        break;
    case OSKIconDismiss: {      // keyboard.chevron.compact.down：上面键盘，下面一个向下的折角
        keyboardIcon(NSMakeRect(X0, Y0 + H * 0.34, W, H * 0.66), lw, NO, color);
        [p moveToPoint:P(0.38, 0.2)];
        [p lineToPoint:P(0.5, 0.04)];
        [p lineToPoint:P(0.62, 0.2)];
        [p stroke];
        break;
    }
    case OSKIconLeft:
    case OSKIconRight:
    case OSKIconUp:
    case OSKIconDown: {         // 画一支向左的箭头，再按方向转
        CGFloat deg = icon == OSKIconLeft ? 0 : icon == OSKIconUp ? -90 : icon == OSKIconRight ? 180 : 90;
        NSAffineTransform *t = [NSAffineTransform transform];
        [t translateXBy:NSMidX(r) yBy:NSMidY(r)];
        [t rotateByDegrees:deg];
        [t translateXBy:-NSMidX(r) yBy:-NSMidY(r)];
        [p moveToPoint:P(0.08, 0.5)];
        [p lineToPoint:P(0.92, 0.5)];
        [p moveToPoint:P(0.42, 0.16)];
        [p lineToPoint:P(0.08, 0.5)];
        [p lineToPoint:P(0.42, 0.84)];
        [p transformUsingAffineTransform:t];
        [p stroke];
        break;
    }
    }
#undef P
}

NSImage *OSKTemplateImage(OSKIcon icon, CGFloat height) {
    NSImage *image = [NSImage imageWithSize:OSKIconSize(icon, height) flipped:NO drawingHandler:^BOOL(NSRect r) {
        OSKDrawIcon(icon, r, NSColor.blackColor);
        return YES;
    }];
    image.template = YES;
    return image;
}

// ---- 字形位图 ----

@implementation OSKGlyph {
    CGImageRef _image;
}
- (instancetype)initWithImage:(CGImageRef)image size:(CGSize)size center:(CGFloat)center {
    if ((self = [super init])) {
        _image = image;     // 接管这一份引用
        _size = size;
        _center = center;
    }
    return self;
}
- (void)dealloc {
    CGImageRelease(_image);
}
- (CGImageRef)image {
    return _image;
}
@end

// 按像素建位图，交给 draw 画（坐标是点、原点左下），出来的图尺寸正好是整像素
static OSKGlyph *render(CGSize size, CGFloat center, CGFloat scale, void (^draw)(CGContextRef ctx)) {
    size_t w = (size_t)ceil(size.width * scale), h = (size_t)ceil(size.height * scale);
    if (!w || !h) return nil;
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(NULL, w, h, 8, 0, space,
                                             kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little);
    CGColorSpaceRelease(space);
    if (!ctx) return nil;
    CGContextScaleCTM(ctx, scale, scale);
    CGContextSetTextMatrix(ctx, CGAffineTransformIdentity);
    [NSGraphicsContext saveGraphicsState];
    NSGraphicsContext.currentContext = [NSGraphicsContext graphicsContextWithCGContext:ctx flipped:NO];
    draw(ctx);
    [NSGraphicsContext restoreGraphicsState];
    CGImageRef image = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    if (!image) return nil;
    return [[OSKGlyph alloc] initWithImage:image size:CGSizeMake(w / scale, h / scale) center:center];
}

static CTLineRef makeLine(NSString *s, NSFont *font, CGColorRef color) {
    NSDictionary *attrs = @{(__bridge NSString *)kCTFontAttributeName: font,
                            (__bridge NSString *)kCTForegroundColorAttributeName: (__bridge id)color};
    NSAttributedString *text = [[NSAttributedString alloc] initWithString:s attributes:attrs];
    return CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)text);
}

static BOOL lowercaseOnly(NSString *s) {
    if (!s.length) return NO;
    for (NSUInteger i = 0; i < s.length; i++) {
        unichar c = [s characterAtIndex:i];
        if (c < 'a' || c > 'z') return NO;
    }
    return YES;
}

OSKGlyph *OSKTextGlyph(NSString *text, NSString *alt, CGFloat fontSize, CGColorRef color, CGColorRef altColor,
                       CGFloat scale) {
    NSFont *font = [NSFont systemFontOfSize:fontSize];
    CGFloat asc = ceil(font.ascender), desc = ceil(-font.descender);
    CTLineRef main = makeLine(text, font, color);
    CGFloat width = ceil(CTLineGetTypographicBounds(main, NULL, NULL, NULL));
    OSKGlyph *glyph;
    if (!alt) {
        // 小写字母按 x 高居中（iPad 小写键帽的样子），其余按大写字母高居中
        CGFloat mid = (lowercaseOnly(text) ? font.xHeight : font.capHeight) / 2;
        glyph = render(CGSizeMake(width, asc + desc), desc + mid, scale, ^(CGContextRef ctx) {
            CGContextSetTextPosition(ctx, 0, desc);
            CTLineDraw(main, ctx);
        });
    } else {
        // 逗号、句号键和字母层的数字键：上面小字是上档字符（灰），下面是本字符
        NSFont *small = [NSFont systemFontOfSize:round(fontSize * 0.6)];
        CTLineRef top = makeLine(alt, small, altColor);
        CGFloat topWidth = ceil(CTLineGetTypographicBounds(top, NULL, NULL, NULL));
        CGFloat w = MAX(width, topWidth), topBase = desc + round(fontSize * 0.55);
        CGFloat h = topBase + ceil(small.ascender);
        CGFloat center = (desc - fontSize * 0.12 + topBase + small.capHeight) / 2;
        glyph = render(CGSizeMake(w, h), center, scale, ^(CGContextRef ctx) {
            CGContextSetTextPosition(ctx, round((w - width) / 2), desc);
            CTLineDraw(main, ctx);
            CGContextSetTextPosition(ctx, round((w - topWidth) / 2), topBase);
            CTLineDraw(top, ctx);
        });
        CFRelease(top);
    }
    CFRelease(main);
    return glyph;
}

OSKGlyph *OSKIconGlyph(OSKIcon icon, CGFloat height, CGColorRef color, CGFloat scale) {
    NSSize size = OSKIconSize(icon, height);
    NSColor *c = [NSColor colorWithCGColor:color];
    return render(size, size.height / 2, scale, ^(CGContextRef ctx) {
        OSKDrawIcon(icon, NSMakeRect(0, 0, size.width, size.height), c);
    });
}
