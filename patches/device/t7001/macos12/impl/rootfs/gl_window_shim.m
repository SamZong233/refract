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
 *    initWithDevice: 自己不报错误码，所以失败后用同一设备再试一次 IOServiceOpen(类型 9)：只有确实是
 *    0xe00002c7 才模拟，其他失败照旧返回 nil（探测不了时按原来的做法模拟）。
 * 2. 渲染器随后调 gfxIODataBindSurface（libGFXShared，经 GLEngine 给的回调表）让窗口服务器把表面绑到 GPU，
 *    窗口服务器同样要内核 drawable，失败；对模拟 drawable 没有意义，忽略其失败。回调表按函数地址在渲染器
 *    数据段里找，不写死偏移；表所在内存不可写就不改（窗口照旧黑，不崩），没找到下次建 drawable 时再找（有上限）。
 * 3. 显示：AppKit 的 -[NSCGLSurface flushRect:] 先向窗口服务器要表面的 GPU 绑定（SLSGetSurfaceBinding），
 *    没有就不出图。改为在 -[NSOpenGLContext flushBuffer] 之后把最新一帧的 IOSurface 设成视图 layer 上一个
 *    子 layer 的 contents（AppKit 最终也是交给 Core Animation）；layer 操作都在主线程做。
 *    哪一块是最新一帧：drawable 没有交换/呈现方法，也没有记当前缓冲的 ivar（只有 _drawableRef、_surfaceConfig），
 *    只能按约定推算——渲染器拿到一组新 IOSurface 后第 1 帧画在 0 号，之后每次 flush 交替。所以缓冲重建
 *    （尺寸变化）或 clearDrawable 时帧计数清零。flushBuffer 返回前渲染器已提交这一帧的命令缓冲；是否等到 GPU
 *    完成未在设备上核实——没等完时第一次合成可能显示半帧，下一次合成会补上（IOSurface 被 Core Animation 直接引用）。
 */
#import <Foundation/Foundation.h>
#import <IOSurface/IOSurface.h>
#import <QuartzCore/QuartzCore.h>
#import <objc/runtime.h>
#import <objc/message.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <os/lock.h>

typedef struct {                             /* MTLIOAccelGLDrawable 的 _surfaceConfig */
    uint64_t window_mode;
    int32_t width, height, sfc_width, sfc_height;
    uint32_t config_bits, status_bits;
    uint64_t texture_ram;
} SurfaceConfig;

static const void *kBuffers = &kBuffers;     /* 模拟 drawable 的 IOSurface 数组；只有模拟的才有 */
static const void *kFrames = &kFrames;       /* 这组缓冲建好后已提交的帧数 */
static const void *kLayer = &kLayer;         /* 视图上用来显示的子 layer（只在主线程读写） */
static ptrdiff_t g_config;
static NSMapTable *g_surfaces;               /* 表面号 → NSCGLSurface（弱） */
static NSMapTable *g_contexts;               /* CGLContextObj → 表面号；上下文 clearDrawable / 释放时删 */
static NSMapTable *g_drawables;              /* 表面号 → 模拟 drawable（弱） */
static int g_emulated;                       /* 本进程建过模拟 drawable；没建过时 NSOpenGLContext 的新钩子不碰 layer */

static NSMutableArray *buffers(id drawable) { return objc_getAssociatedObject(drawable, kBuffers); }

/* --- 2. gfxIODataBindSurface --- */
typedef int (*bind_fn)(unsigned, unsigned, unsigned *, unsigned, unsigned);
static bind_fn g_bind;
static int bind_surface(unsigned cid, unsigned wid, unsigned *sid, unsigned flags, unsigned extra)
{
    __atomic_load_n(&g_bind, __ATOMIC_ACQUIRE)(cid, wid, sid, flags, extra);
    return 0;                                /* 窗口服务器没有内核 drawable 可绑：模拟 drawable 不需要 */
}

static int writable(const void *p, size_t len)
{
    mach_vm_address_t addr = (mach_vm_address_t)p;
    mach_vm_size_t size = 0;
    vm_region_basic_info_data_64_t info;
    mach_msg_type_number_t count = VM_REGION_BASIC_INFO_COUNT_64;
    mach_port_t object = MACH_PORT_NULL;
    if (mach_vm_region(mach_task_self(), &addr, &size, VM_REGION_BASIC_INFO_64, (vm_region_info_t)&info, &count, &object))
        return 0;
    if (object != MACH_PORT_NULL)
        mach_port_deallocate(mach_task_self(), object);
    return addr <= (mach_vm_address_t)p && (mach_vm_address_t)p + len <= addr + size && (info.protection & VM_PROT_WRITE);
}

static int find_bind_callback(void)
{
    for (uint32_t i = 0; i < _dyld_image_count(); i++) {
        const char *name = _dyld_get_image_name(i);
        if (!name || !strstr(name, "/AppleMetalOpenGLRenderer")) continue;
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
                    !strcmp(info.dli_sname, "gfxIODataBindSurface") &&
                    writable(&table[k], sizeof table[k])) {   /* 只读（如 __DATA_CONST）就不写，找下一处 */
                    __atomic_store_n(&g_bind, (bind_fn)copy[k], __ATOMIC_RELEASE);
                    __atomic_store_n(&table[k], (void *)bind_surface, __ATOMIC_RELEASE);
                    return 1;
                }
            }
        }
    }
    return 0;
}

/* 只在建模拟 drawable 时调（不在每帧路径上）；没找到（回调表可能还没写入）下次再找，最多 BIND_TRIES 次 */
#define BIND_TRIES 8
static void patch_bind_callback(void)
{
    static os_unfair_lock lock = OS_UNFAIR_LOCK_INIT;
    static unsigned tries;
    os_unfair_lock_lock(&lock);
    if (!g_bind && tries < BIND_TRIES) {
        tries++;
        find_bind_callback();
    }
    os_unfair_lock_unlock(&lock);
}

/* --- 1. 模拟 drawable --- */
static IMP o_init, o_set, o_lookup, o_clear, o_interval, o_rect, o_dealloc;

/* initWithDevice: 失败是不是因为内核没有类型 9 的 user client：用同一加速器再开一次看错误码。
 * 结果是内核的固定属性，确定后记下。返回 1 是、0 不是、-1 探测不了。 */
#define USER_CLIENT_UNSUPPORTED ((kern_return_t)0xe00002c7)   /* kIOReturnUnsupported */
static int kernel_lacks_gl_drawable(id device)
{
    static int known;                                         /* 0 未知，1 缺，2 不缺 */
    int k = __atomic_load_n(&known, __ATOMIC_RELAXED);
    if (k) return k == 1;
    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_LAZY);
    CFMutableDictionaryRef (*id_matching)(uint64_t) = iokit ? dlsym(iokit, "IORegistryEntryIDMatching") : NULL;
    CFMutableDictionaryRef (*class_matching)(const char *) = iokit ? dlsym(iokit, "IOServiceMatching") : NULL;
    mach_port_t (*get_service)(mach_port_t, CFDictionaryRef) = iokit ? dlsym(iokit, "IOServiceGetMatchingService") : NULL;
    kern_return_t (*svc_open)(mach_port_t, task_port_t, uint32_t, mach_port_t *) = iokit ? dlsym(iokit, "IOServiceOpen") : NULL;
    kern_return_t (*svc_close)(mach_port_t) = iokit ? dlsym(iokit, "IOServiceClose") : NULL;
    kern_return_t (*obj_release)(mach_port_t) = iokit ? dlsym(iokit, "IOObjectRelease") : NULL;
    if (!id_matching || !class_matching || !get_service || !svc_open || !svc_close || !obj_release)
        return -1;
    uint64_t rid = 0;
    if (device && [device respondsToSelector:sel_registerName("registryID")])
        rid = ((uint64_t (*)(id, SEL))objc_msgSend)(device, sel_registerName("registryID"));
    /* IOServiceGetMatchingService 消耗 matching 字典的引用；MACH_PORT_NULL = 默认主端口 */
    mach_port_t service = rid ? get_service(MACH_PORT_NULL, id_matching(rid)) : MACH_PORT_NULL;
    if (!service) service = get_service(MACH_PORT_NULL, class_matching("IOAccelerator"));
    if (!service) return -1;
    mach_port_t conn = MACH_PORT_NULL;
    kern_return_t kr = svc_open(service, mach_task_self(), 9, &conn);
    if (kr == KERN_SUCCESS) svc_close(conn);
    obj_release(service);
    k = kr == USER_CLIENT_UNSUPPORTED ? 1 : 2;
    __atomic_store_n(&known, k, __ATOMIC_RELAXED);
    return k == 1;
}

static id drawable_init(id self, SEL cmd, id device)
{
    Class cls = object_getClass(self);
    id r = ((id (*)(id, SEL, id))o_init)(self, cmd, device);
    if (r) return r;
    if (!kernel_lacks_gl_drawable(device)) return nil;      /* 别的原因失败：照旧失败（-1 探测不了时按原做法模拟） */
    r = class_createInstance(cls, 0);        /* 原对象已在失败的 init 里释放 */
    objc_setAssociatedObject(r, kBuffers, [NSMutableArray array], OBJC_ASSOCIATION_RETAIN);
    __atomic_store_n(&g_emulated, 1, __ATOMIC_RELAXED);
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
    @synchronized(g_surfaces) { surface = [[g_surfaces objectForKey:@(sid)] retain]; }
    CGSize size = surface ? ((CGSize (*)(id, SEL))objc_msgSend)(surface, sel_registerName("size")) : CGSizeMake(sw, sh);
    [surface release];
    int w = (int)size.width, h = (int)size.height;
    if (w <= 0 || h <= 0) return 0;
    SurfaceConfig *cfg = (SurfaceConfig *)((char *)self + g_config);
    if (cfg->width != w || cfg->height != h || !bufs.count) {
        [bufs removeAllObjects];
        objc_setAssociatedObject(self, kFrames, nil, OBJC_ASSOCIATION_RETAIN);   /* 新缓冲：渲染器从 0 号重新开始 */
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
    objc_setAssociatedObject(self, kFrames, nil, OBJC_ASSOCIATION_RETAIN);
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
static IMP o_attach, o_flush, o_ctx_clear, o_set_view, o_ctx_dealloc;

static BOOL surface_attach(id self, SEL cmd, void *ctx)
{
    unsigned sid = ((unsigned (*)(id, SEL))objc_msgSend)(self, sel_registerName("surfaceID"));
    @synchronized(g_surfaces) {
        [g_surfaces setObject:self forKey:@(sid)];
        [g_contexts setObject:@(sid) forKey:[NSValue valueWithPointer:ctx]];
    }
    return ((BOOL (*)(id, SEL, void *))o_attach)(self, cmd, ctx);
}

static const void *kPending = &kPending;      /* 上下文上等主线程显示的最新一帧 */
static os_unfair_lock g_pending_lock = OS_UNFAIR_LOCK_INIT;

static void run_on_main(dispatch_block_t block)    /* 在主线程就直接做（不会 dispatch_sync 到自己）；否则异步排队，保持先后 */
{
    if ([NSThread isMainThread]) block();
    else dispatch_async(dispatch_get_main_queue(), block);
}

static void show_frame(id context, id frame)       /* 主线程 */
{
    id view = ((id (*)(id, SEL))objc_msgSend)(context, sel_registerName("view"));
    CALayer *host = view ? ((CALayer *(*)(id, SEL))objc_msgSend)(view, sel_registerName("layer")) : nil;
    if (!host) return;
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

static void hide_frame(id view)                    /* 主线程：视图不再挂这个上下文时拿掉子 layer（下次 flush 再建） */
{
    CALayer *layer = objc_getAssociatedObject(view, kLayer);
    if (!layer) return;
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    [layer removeFromSuperlayer];
    [CATransaction commit];
    objc_setAssociatedObject(view, kLayer, nil, OBJC_ASSOCIATION_RETAIN);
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
    if (bufs.count) {
        id frame = bufs[(frames - 1) % bufs.count];   /* 见文件头：按 flush 次数推算渲染器刚画完的那块 */
        if ([NSThread isMainThread]) {
            show_frame(self, frame);
        } else {                                       /* 主线程忙时不堆积：只排一个块，块里取最新的一帧 */
            os_unfair_lock_lock(&g_pending_lock);
            BOOL schedule = !objc_getAssociatedObject(self, kPending);
            objc_setAssociatedObject(self, kPending, frame, OBJC_ASSOCIATION_RETAIN);
            os_unfair_lock_unlock(&g_pending_lock);
            if (schedule)
                dispatch_async(dispatch_get_main_queue(), ^{      /* MRC 下块拷贝时 retain 捕获的 self */
                    os_unfair_lock_lock(&g_pending_lock);
                    id latest = [objc_getAssociatedObject(self, kPending) retain];
                    objc_setAssociatedObject(self, kPending, nil, OBJC_ASSOCIATION_RETAIN);
                    os_unfair_lock_unlock(&g_pending_lock);
                    if (latest) show_frame(self, latest);
                    [latest release];
                });
        }
    }
    [drawable release];
}

static void forget_context(id self)
{
    void *ctx = ((void *(*)(id, SEL))objc_msgSend)(self, sel_registerName("CGLContextObj"));
    if (!ctx) return;
    @synchronized(g_surfaces) { [g_contexts removeObjectForKey:[NSValue valueWithPointer:ctx]]; }
}

static void hide_frame_of(id view)
{
    if (view && __atomic_load_n(&g_emulated, __ATOMIC_RELAXED))
        run_on_main(^{ hide_frame(view); });
}

static void context_clear(id self, SEL cmd)
{
    id view = [((id (*)(id, SEL))objc_msgSend)(self, sel_registerName("view")) retain];
    forget_context(self);                         /* 重新挂视图时 attachCGLContext: 会再登记 */
    ((void (*)(id, SEL))o_ctx_clear)(self, cmd);
    hide_frame_of(view);
    [view release];
}

static void context_set_view(id self, SEL cmd, id view)
{
    id old = [((id (*)(id, SEL))objc_msgSend)(self, sel_registerName("view")) retain];
    ((void (*)(id, SEL, id))o_set_view)(self, cmd, view);
    if (old != view) hide_frame_of(old);
    [old release];
}

static void context_dealloc(id self, SEL cmd)
{
    id view = [((id (*)(id, SEL))objc_msgSend)(self, sel_registerName("view")) retain];
    forget_context(self);                         /* CGLContextObj 释放后地址会被复用 */
    ((void (*)(id, SEL))o_ctx_dealloc)(self, cmd);
    hide_frame_of(view);                          /* 块只捕获 view，不捕获正在释放的 self */
    [view release];
}

#define HOOK(cls, name, fn, orig) do { Method m_ = class_getInstanceMethod(cls, sel_registerName(name)); \
    if (m_) { orig = method_getImplementation(m_); method_setImplementation(m_, (IMP)fn); } } while (0)

static int defines(Class cls, SEL sel)
{
    unsigned n = 0, found = 0;
    Method *list = class_copyMethodList(cls, &n);
    for (unsigned i = 0; i < n && !found; i++)
        found = method_getName(list[i]) == sel;
    free(list);
    return found;
}

/* 只换本类自己定义的（不能把继承来的 NSObject -dealloc 换掉） */
#define HOOK_OWN(cls, name, fn, orig) do { if (defines(cls, sel_registerName(name))) HOOK(cls, name, fn, orig); } while (0)

/* 类型编码是否与这里假设的签名一致（去掉偏移数字与限定符；有无符号、long/long long 在 arm64 上 ABI 相同，视为一致）。
   arm64 Darwin：寄存器里的参数由调用方扩展到 32 位，所以前 8 个（self、_cmd 和其后 6 个）里的 BOOL/char/short 与 int 等价；
   第 9 个起走栈，按实际大小紧凑排列，窄类型与 int 不等价，必须严格一致。返回值也严格比较。 */
#define REG_ARGS 8

static char norm_type(char c, int narrow_ok)
{
    switch (c) {
    case 'I': return 'i';
    case 'c': case 'C': case 's': case 'S': case 'B': return narrow_ok ? 'i' : c;
    case 'Q': case 'L': case 'l': return 'q';
    default: return c;
    }
}

static int signature_is(Class cls, const char *name, const char *want)
{
    Method m = class_getInstanceMethod(cls, sel_registerName(name));
    const char *t = m ? method_getTypeEncoding(m) : NULL;
    const char *full = t, *spec = want;
    int index = 0;                                     /* 0 = 返回值，1 = self，2 = _cmd，3… = 参数 */
    if (!t) {
        NSLog(@"refract gl_window_shim: -[MTLIOAccelGLDrawable %s] 不存在，不模拟 GL 窗口", name);
        return 0;
    }
    for (; *t; t++) {
        if ((*t >= '0' && *t <= '9') || strchr("rnNoORV", *t)) continue;
        int narrow_ok = index >= 1 && index <= REG_ARGS;
        if (!*want || norm_type(*t, narrow_ok) != norm_type(*want, narrow_ok)) goto mismatch;
        want++;
        index++;
    }
    if (!*want) return 1;
mismatch:
    NSLog(@"refract gl_window_shim: -[MTLIOAccelGLDrawable %s] 类型编码 %s 与假设的 %s 不符，不模拟 GL 窗口", name, full, spec);
    return 0;
}

/* renderTargetArrayLength = 1（单层）与 0 等价；A8X 没有分层渲染，校验拒绝任何 > 0（渲染器给窗口 drawable 设 1） */
static IMP o_layers;
static void set_layers(id self, SEL cmd, NSUInteger n) { ((void (*)(id, SEL, NSUInteger))o_layers)(self, cmd, n <= 1 ? 0 : n); }

__attribute__((constructor)) static void init(void)
{
    Class drawable = objc_getClass("MTLIOAccelGLDrawable");
    Ivar cfg = drawable ? class_getInstanceVariable(drawable, "_surfaceConfig") : NULL;
    if (!cfg) return;
    g_config = ivar_getOffset(cfg);
    HOOK(objc_getClass("MTLRenderPassDescriptorInternal"), "setRenderTargetArrayLength:", set_layers, o_layers);
    /* 下面按固定签名调原实现；运行时类型编码对不上就整个不模拟（只剩上面的 renderTargetArrayLength） */
    if (!signature_is(drawable, "initWithDevice:", "@@:@") ||
        !signature_is(drawable, "setDrawableSurface:mode:colorDepthMode:face:level:volatile:fixedSource:scaleOptions:scaledWidth:scaledHeight:",
                      "i@:IQIIIIIIII") ||
        !signature_is(drawable, "lookupIOSurfaceAtIndex:", "@@:Q") ||
        !signature_is(drawable, "clearDrawable", "i@:") ||
        !signature_is(drawable, "setSwapInterval:limit:", "i@:ii") ||
        !signature_is(drawable, "setSwapRectX:y:w:h:", "i@:IIII"))
        return;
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
    Class surface = objc_getClass("NSCGLSurface"), context = objc_getClass("NSOpenGLContext");   /* 没有 AppKit 就没有窗口 */
    if (surface && context) {
        HOOK(surface, "attachCGLContext:", surface_attach, o_attach);
        HOOK(context, "flushBuffer", context_flush, o_flush);
        HOOK_OWN(context, "clearDrawable", context_clear, o_ctx_clear);
        HOOK_OWN(context, "setView:", context_set_view, o_set_view);
        HOOK_OWN(context, "dealloc", context_dealloc, o_ctx_dealloc);
    }
}
