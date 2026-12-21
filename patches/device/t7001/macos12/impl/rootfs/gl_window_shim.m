/* OpenGL 窗口（NSOpenGLContext 挂到 NSView：SDL、GLFW、Qt、NSOpenGLView…）在 A8X 的 GPU 上显示。
 *
 * 作为 AppleMetalOpenGLRenderer 的依赖加载（ipados.py 在其加载命令末尾追加），只在走 GPU 的 GL 程序里。
 *
 * macOS 上 CGLSetSurface → gldAttachDrawable 用 -[MTLIOAccelGLDrawable initWithDevice:] 建窗口 drawable：
 * IOAccelGLDrawableCreate → IOServiceOpen(加速器, 类型 9)。iPadOS 的内核驱动（AGXAcceleratorG4G）没有这个
 * user client（0xe00002c7），CGLSetSurface 返回 kCGLBadAddress，窗口全黑（CAOpenGLLayer 不经过这里，不受影响）。
 * 内核在这里做的只是给出两块 IOSurface（序号 0、1，窗口表面大小），渲染器在两块之间交替画。于是：
 *
 * 1. 内核拒绝时保留一个"模拟"的 MTLIOAccelGLDrawable：IOSurface 在这里建，大小取同一表面号的 NSCGLSurface
 *    （AppKit 的离屏视图表面，-size 是像素大小）；lookupIOSurfaceAtIndex: 返回 +1（渲染器会 release）。
 * 2. 渲染器随后调 gfxIODataBindSurface（libGFXShared，经 GLEngine 给的回调表）让窗口服务器把表面绑到 GPU，
 *    窗口服务器同样要内核 drawable，失败；对模拟 drawable 没有意义，忽略其失败。回调表按函数地址在渲染器
 *    数据段里找，不写死偏移。
 * 3. 显示：AppKit 的 -[NSCGLSurface flushRect:] 先向窗口服务器要表面的 GPU 绑定（SLSGetSurfaceBinding），
 *    没有就不出图。改为在 -[NSOpenGLContext flushBuffer] 之后把最新一帧的 IOSurface 设成视图 layer 上一个
 *    子 layer 的 contents（AppKit 最终也是交给 Core Animation）。渲染器第 1 帧画在 0 号，之后交替。
 */
#import <Foundation/Foundation.h>
#import <IOSurface/IOSurface.h>
#import <QuartzCore/QuartzCore.h>
#import <objc/runtime.h>
#import <objc/message.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#include <mach/mach.h>

typedef struct {                             /* MTLIOAccelGLDrawable 的 _surfaceConfig */
    uint64_t window_mode;
    int32_t width, height, sfc_width, sfc_height;
    uint32_t config_bits, status_bits;
    uint64_t texture_ram;
} SurfaceConfig;

static const void *kBuffers = &kBuffers;     /* 模拟 drawable 的 IOSurface 数组；只有模拟的才有 */
static const void *kFrames = &kFrames;       /* 已提交的帧数 */
static const void *kLayer = &kLayer;         /* 视图上用来显示的子 layer */
static ptrdiff_t g_config;
static NSMapTable *g_surfaces;               /* 表面号 → NSCGLSurface（弱） */
static NSMapTable *g_contexts;               /* CGLContextObj → 表面号 */
static NSMapTable *g_drawables;              /* 表面号 → 模拟 drawable（弱） */

static NSMutableArray *buffers(id drawable) { return objc_getAssociatedObject(drawable, kBuffers); }

/* --- 2. gfxIODataBindSurface --- */
typedef int (*bind_fn)(unsigned, unsigned, unsigned *, unsigned, unsigned);
static bind_fn g_bind;
static int bind_surface(unsigned cid, unsigned wid, unsigned *sid, unsigned flags, unsigned extra)
{
    g_bind(cid, wid, sid, flags, extra);
    return 0;                                /* 窗口服务器没有内核 drawable 可绑：模拟 drawable 不需要 */
}

static void patch_bind_callback(void)
{
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        for (uint32_t i = 0; i < _dyld_image_count(); i++) {
            if (!strstr(_dyld_get_image_name(i), "/AppleMetalOpenGLRenderer")) continue;
            const struct mach_header_64 *mh = (const void *)_dyld_get_image_header(i);
            unsigned long size;
            uint8_t *data = getsegmentdata(mh, "__DATA", &size);
            /* 回调表指针存在渲染器 __DATA 里（GLEngine 初始化时写入），表中某项就是 gfxIODataBindSurface（libGFXShared，不导出） */
            for (unsigned long off = 0; data && off + 8 <= size; off += 8) {
                void **table = *(void ***)(data + off);
                void *copy[16];
                vm_size_t got = 0;
                if (!table || ((uintptr_t)table & 7) ||       /* 安全读：不是可读地址就跳过 */
                    vm_read_overwrite(mach_task_self(), (vm_address_t)table, sizeof copy, (vm_address_t)copy, &got) || got != sizeof copy)
                    continue;
                for (int k = 0; k < 16; k++) {
                    Dl_info info;                     /* 不导出（dlsym 找不到），按符号名认 */
                    if (copy[k] && dladdr(copy[k], &info) && info.dli_saddr == copy[k] && info.dli_sname &&
                        !strcmp(info.dli_sname, "gfxIODataBindSurface")) {
                        g_bind = (bind_fn)copy[k];
                        table[k] = (void *)bind_surface;
                        return;
                    }
                }
            }
        }
    });
}

/* --- 1. 模拟 drawable --- */
static IMP o_init, o_set, o_lookup, o_clear, o_interval, o_rect, o_dealloc;

static id drawable_init(id self, SEL cmd, id device)
{
    Class cls = object_getClass(self);
    id r = ((id (*)(id, SEL, id))o_init)(self, cmd, device);
    if (r) return r;
    r = class_createInstance(cls, 0);        /* 原对象已在失败的 init 里释放 */
    objc_setAssociatedObject(r, kBuffers, [NSMutableArray array], OBJC_ASSOCIATION_RETAIN);
    patch_bind_callback();
    return r;
}

static int drawable_set(id self, SEL cmd, unsigned sid, unsigned long mode, unsigned depth, unsigned face, unsigned level,
                        unsigned vol, unsigned fixed, unsigned scale, unsigned sw, unsigned sh)
{
    NSMutableArray *bufs = buffers(self);
    if (!bufs)
        return ((int (*)(id, SEL, unsigned, unsigned long, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned))
                o_set)(self, cmd, sid, mode, depth, face, level, vol, fixed, scale, sw, sh);
    id surface;
    @synchronized(g_surfaces) { surface = [g_surfaces objectForKey:@(sid)]; }
    CGSize size = surface ? ((CGSize (*)(id, SEL))objc_msgSend)(surface, sel_registerName("size")) : CGSizeMake(sw, sh);
    int w = (int)size.width, h = (int)size.height;
    if (w <= 0 || h <= 0) return 0;
    SurfaceConfig *cfg = (SurfaceConfig *)((char *)self + g_config);
    if (cfg->width != w || cfg->height != h || !bufs.count) {
        [bufs removeAllObjects];
        NSDictionary *p = @{(id)kIOSurfaceWidth: @(w), (id)kIOSurfaceHeight: @(h), (id)kIOSurfaceBytesPerElement: @4,
                            (id)kIOSurfacePixelFormat: @((uint32_t)'BGRA')};
        for (int i = 0; i < 2; i++) {
            IOSurfaceRef s = IOSurfaceCreate((CFDictionaryRef)p);
            if (s) { [bufs addObject:(id)s]; CFRelease(s); }
        }
    }
    @synchronized(g_surfaces) { [g_drawables setObject:self forKey:@(sid)]; }
    cfg->window_mode = mode;
    cfg->width = cfg->sfc_width = w;
    cfg->height = cfg->sfc_height = h;
    cfg->texture_ram = (uint64_t)w * h * 4 * 2;
    return 0;
}

static id drawable_lookup(id self, SEL cmd, unsigned long i)
{
    NSMutableArray *bufs = buffers(self);
    if (!bufs) return ((id (*)(id, SEL, unsigned long))o_lookup)(self, cmd, i);
    return i < bufs.count ? [bufs[i] retain] : nil;          /* +1：和内核给的一样，渲染器会 release */
}

static int drawable_clear(id self, SEL cmd)
{
    NSMutableArray *bufs = buffers(self);
    if (!bufs) return ((int (*)(id, SEL))o_clear)(self, cmd);
    [bufs removeAllObjects];
    memset((char *)self + g_config, 0, sizeof(SurfaceConfig));
    return 0;
}

static int drawable_interval(id self, SEL cmd, int a, int b)
{ return buffers(self) ? 0 : ((int (*)(id, SEL, int, int))o_interval)(self, cmd, a, b); }

static int drawable_rect(id self, SEL cmd, unsigned x, unsigned y, unsigned w, unsigned h)
{ return buffers(self) ? 0 : ((int (*)(id, SEL, unsigned, unsigned, unsigned, unsigned))o_rect)(self, cmd, x, y, w, h); }

static void drawable_dealloc(id self, SEL cmd)
{
    if (!buffers(self)) { ((void (*)(id, SEL))o_dealloc)(self, cmd); return; }
    objc_removeAssociatedObjects(self);
    struct objc_super super = {self, [NSObject class]};
    ((void (*)(struct objc_super *, SEL))objc_msgSendSuper)(&super, cmd);   /* 没有内核引用，不调 IOAccelGLDrawableRelease */
}

/* --- 3. AppKit：表面号、上下文与显示 --- */
static IMP o_attach, o_flush;

static BOOL surface_attach(id self, SEL cmd, void *ctx)
{
    unsigned sid = ((unsigned (*)(id, SEL))objc_msgSend)(self, sel_registerName("surfaceID"));
    @synchronized(g_surfaces) {
        [g_surfaces setObject:self forKey:@(sid)];
        [g_contexts setObject:@(sid) forKey:[NSValue valueWithPointer:ctx]];
    }
    return ((BOOL (*)(id, SEL, void *))o_attach)(self, cmd, ctx);
}

static void context_flush(id self, SEL cmd)
{
    void *ctx = ((void *(*)(id, SEL))objc_msgSend)(self, sel_registerName("CGLContextObj"));
    id drawable = nil;
    @synchronized(g_surfaces) {
        NSNumber *sid = [g_contexts objectForKey:[NSValue valueWithPointer:ctx]];
        if (sid) drawable = [[g_drawables objectForKey:sid] retain];
    }
    unsigned long frames = 0;
    if (drawable) {
        frames = [objc_getAssociatedObject(drawable, kFrames) unsignedLongValue] + 1;
        objc_setAssociatedObject(drawable, kFrames, @(frames), OBJC_ASSOCIATION_RETAIN);
    }
    ((void (*)(id, SEL))o_flush)(self, cmd);
    NSMutableArray *bufs = drawable ? buffers(drawable) : nil;
    id view = bufs.count ? ((id (*)(id, SEL))objc_msgSend)(self, sel_registerName("view")) : nil;
    CALayer *host = view ? ((CALayer *(*)(id, SEL))objc_msgSend)(view, sel_registerName("layer")) : nil;
    if (host) {
        id frame = bufs[(frames - 1) % bufs.count];
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        CALayer *layer = objc_getAssociatedObject(view, kLayer);
        if (!layer) {
            layer = [CALayer layer];
            layer.contentsGravity = kCAGravityResize;
            [host addSublayer:layer];
            objc_setAssociatedObject(view, kLayer, layer, OBJC_ASSOCIATION_RETAIN);
        }
        layer.frame = host.bounds;
        layer.contents = frame;
        [CATransaction commit];
    }
    [drawable release];
}

#define HOOK(cls, name, fn, orig) do { Method m_ = class_getInstanceMethod(cls, sel_registerName(name)); \
    if (m_) { orig = method_getImplementation(m_); method_setImplementation(m_, (IMP)fn); } } while (0)

/* renderTargetArrayLength = 1（单层）与 0 等价；A8X 没有分层渲染，校验拒绝任何 > 0（渲染器给窗口 drawable 设 1） */
static IMP o_layers;
static void set_layers(id self, SEL cmd, NSUInteger n) { ((void (*)(id, SEL, NSUInteger))o_layers)(self, cmd, n <= 1 ? 0 : n); }

__attribute__((constructor)) static void init(void)
{
    Class drawable = objc_getClass("MTLIOAccelGLDrawable");
    Ivar cfg = drawable ? class_getInstanceVariable(drawable, "_surfaceConfig") : NULL;
    if (!cfg) return;
    g_config = ivar_getOffset(cfg);
    g_surfaces = [[NSMapTable strongToWeakObjectsMapTable] retain];
    g_contexts = [[NSMapTable strongToStrongObjectsMapTable] retain];
    g_drawables = [[NSMapTable strongToWeakObjectsMapTable] retain];
    HOOK(drawable, "initWithDevice:", drawable_init, o_init);
    HOOK(drawable, "setDrawableSurface:mode:colorDepthMode:face:level:volatile:fixedSource:scaleOptions:scaledWidth:scaledHeight:",
         drawable_set, o_set);
    HOOK(drawable, "lookupIOSurfaceAtIndex:", drawable_lookup, o_lookup);
    HOOK(drawable, "clearDrawable", drawable_clear, o_clear);
    HOOK(drawable, "setSwapInterval:limit:", drawable_interval, o_interval);
    HOOK(drawable, "setSwapRectX:y:w:h:", drawable_rect, o_rect);
    HOOK(drawable, "dealloc", drawable_dealloc, o_dealloc);
    HOOK(objc_getClass("MTLRenderPassDescriptorInternal"), "setRenderTargetArrayLength:", set_layers, o_layers);
    Class surface = objc_getClass("NSCGLSurface"), context = objc_getClass("NSOpenGLContext");   /* 没有 AppKit 就没有窗口 */
    if (surface && context) {
        HOOK(surface, "attachCGLContext:", surface_attach, o_attach);
        HOOK(context, "flushBuffer", context_flush, o_flush);
    }
}
