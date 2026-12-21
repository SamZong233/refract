/* A8X（iPadOS 驱动 AGXA8XDevice）补 macOS 才有的 MTLDevice 方法，并改写 A8X 上不安全的用法。
 *
 * 作为 AGXMetalA8X 的依赖加载（ipados.py 在其加载命令末尾追加），构造函数运行时驱动的类已登记，
 * 只给本类和父类都不响应的选择子加实现，不覆盖已有的。返回值按 A8X 的实际情况：内置、非低功耗、
 * 非外接、不支持 D24S8 与 BC 压缩。
 *
 * memoryless 纹理改成 private：CoreAnimation 会把 memoryless 纹理绑成片元输入（Apple Silicon 上走片上读取、
 * 不真正访问），A8X 驱动按普通纹理取它的地址（0），GPU 读到未映射地址，MMU 缺页卡死。
 *
 * isFramebufferReadSupported 改 YES：_MTLDevice 对 A8X 回 NO，QuartzCore 于是把函数常量 fc_framebuffer_fetch 置假、
 * 改走 fc_framebuffer_sample——同一 pass 里把正在渲染的附件当片元纹理读，A8X 上读到旧内存（实测 0，Mac 为 1），
 * 圆角/路径遮罩/离屏合成全错（圆角黑白、圆形按钮发黑）。A8X 实际支持 [[color(n)]] 帧缓冲读取（多附件+混合已实测与 Mac 一致），
 * 必须无条件替换（父类已有实现，不能走 METHODS 表的"没有才加"）。
 *
 * A8X 实测不支持、_MTLDevice 却因 featureProfile 伪装成 A12 而回 YES 的能力，统一改回 NO/真实上限（见 UNSUPPORTED、LIMITS）：
 * 片元写 buffer/texture、raster order group、tile/imageblock、quad/simd、非均匀线程组、baseInstance/indirect/ICB、
 * 分层渲染/多视口、BC 压缩——要么管线创建失败，要么 API 抛 APINotSupported，要么静默不画；回 NO 后调用方走通用路径。
 * supportsFamily: 不动（QuartzCore 按 Apple3 位挑像素格式）。supportsProgrammableBlending 保持 YES（帧缓冲读取靠它）。
 *
 * 子分配缓冲 private 改 shared：iOS 内核不给 private 资源映射 CPU 地址（virtualAddress 为 0），macOS 的
 * -[MTLIOAccelDevice allocBufferSubDataWithLength:...] 却会按 CPU 地址清零子块，写 0+偏移崩溃（毛玻璃背景）。
 *
 * 渲染编码器的 drawPrimitives:…baseInstance: 与 drawIndexedPrimitives:…baseVertex:baseInstance:：A8X（Apple2 级）没有
 * baseVertex/baseInstance，驱动一律抛 APINotSupported；macOS 的 OpenGL（AppleMetalOpenGLRenderer）不看
 * supportsBaseVertexInstanceDrawing，每次画都走这两个方法（参数为 0）。为 0 时改调不带这两个参数的同名方法，结果相同；
 * 非 0 仍交给原实现（照旧抛异常，不静默画错）。
 *
 * 计算编码器的 dispatchThreads:threadsPerThreadgroup:（非均匀线程组，Apple4 起才有）在 A8X 上同样抛 APINotSupported；
 * OpenGL 用它转换客户端顶点数组。改用 dispatchThreadgroups:threadsPerThreadgroup:，每一维的线程组大小取
 * "网格大小不超过原线程组大小的最大因数"，线程组正好铺满网格、不多不少（核函数不做越界判断也安全）；
 * 组内线程互相独立的核函数结果与原调用相同（局限见 dispatch_threads）。
 *
 * blit 编码器补 synchronizeResource:/synchronizeTexture:slice:level: 空实现：A8X 驱动照样建出 managed 纹理，
 * CoreImage 渲染完对 managed 纹理调 synchronizeResource:，iOS 驱动没覆盖它，落到 MTLIOAccelBlitCommandEncoder 的
 * "is not supported on this platform" 直接 abort（Setup Assistant 画单选按钮崩）。A8X 统一内存，CPU/GPU 本来一致，无需同步。
 */
#include <objc/message.h>
#include <objc/runtime.h>
#include <stdint.h>
#include <stdlib.h>

#define STORAGE_PRIVATE 2
#define STORAGE_MEMORYLESS 3

static IMP new_texture_orig;

static id new_texture(id self, SEL cmd, id desc)
{
    if (((uint64_t (*)(id, SEL))objc_msgSend)(desc, sel_registerName("storageMode")) != STORAGE_MEMORYLESS)
        return ((id (*)(id, SEL, id))new_texture_orig)(self, cmd, desc);
    id copy = ((id (*)(id, SEL))objc_msgSend)(desc, sel_registerName("copy"));
    ((void (*)(id, SEL, uint64_t))objc_msgSend)(copy, sel_registerName("setStorageMode:"), STORAGE_PRIVATE);
    id texture = ((id (*)(id, SEL, id))new_texture_orig)(self, cmd, copy);
    ((void (*)(id, SEL))objc_msgSend)(copy, sel_registerName("release"));
    return texture;
}

#define STORAGE_MASK 0xf0
#define STORAGE_SHIFT 4

static IMP sub_data_orig;

static id sub_data(id self, SEL cmd, uint64_t length, uint64_t options, uint64_t alignment,
                   int16_t *heap, int16_t *index, uint64_t *offset)
{
    if (((options & STORAGE_MASK) >> STORAGE_SHIFT) == STORAGE_PRIVATE)
        options &= ~(uint64_t)STORAGE_MASK;               /* MTLStorageModeShared */
    return ((id (*)(id, SEL, uint64_t, uint64_t, uint64_t, int16_t *, int16_t *, uint64_t *))sub_data_orig)
        (self, cmd, length, options, alignment, heap, index, offset);
}

/* baseInstance/baseVertex 为 0 时改走 A8X 支持的方法；非 0 交给"定义这个方法的类"自己的原实现。
 * 每个被换的类占一个槽，槽有自己的替换函数（draw_base_N），直接调本槽记下的原实现：若按 self 的运行时类去找，
 * 子类、父类都被换且子类原实现调 super 时，super 进来的仍会找到子类那份 → 无限递归。 */
#define MAX_DRAW_CLASSES 4
static struct { IMP draw, indexed; } draw_orig[MAX_DRAW_CLASSES];

static void draw_base(IMP orig, id self, SEL cmd, uint64_t type, uint64_t start, uint64_t count, uint64_t instances, uint64_t base)
{
    if (base == 0)
        ((void (*)(id, SEL, uint64_t, uint64_t, uint64_t, uint64_t))objc_msgSend)
            (self, sel_registerName("drawPrimitives:vertexStart:vertexCount:instanceCount:"), type, start, count, instances);
    else
        ((void (*)(id, SEL, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t))orig)(self, cmd, type, start, count, instances, base);
}

static void draw_indexed_base(IMP orig, id self, SEL cmd, uint64_t type, uint64_t count, uint64_t index_type, id buffer,
                              uint64_t offset, uint64_t instances, int64_t base_vertex, uint64_t base_instance)
{
    if (base_vertex == 0 && base_instance == 0)
        ((void (*)(id, SEL, uint64_t, uint64_t, uint64_t, id, uint64_t, uint64_t))objc_msgSend)
            (self, sel_registerName("drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:"),
             type, count, index_type, buffer, offset, instances);
    else
        ((void (*)(id, SEL, uint64_t, uint64_t, uint64_t, id, uint64_t, uint64_t, int64_t, uint64_t))orig)
            (self, cmd, type, count, index_type, buffer, offset, instances, base_vertex, base_instance);
}

#define DRAW_SLOT(i)                                                                                                     \
    static void draw_base_##i(id self, SEL cmd, uint64_t type, uint64_t start, uint64_t count, uint64_t instances,       \
                              uint64_t base)                                                                             \
    { draw_base(draw_orig[i].draw, self, cmd, type, start, count, instances, base); }                                    \
    static void draw_indexed_base_##i(id self, SEL cmd, uint64_t type, uint64_t count, uint64_t index_type, id buffer,   \
                                      uint64_t offset, uint64_t instances, int64_t base_vertex, uint64_t base_instance)  \
    { draw_indexed_base(draw_orig[i].indexed, self, cmd, type, count, index_type, buffer, offset, instances,            \
                        base_vertex, base_instance); }
DRAW_SLOT(0)
DRAW_SLOT(1)
DRAW_SLOT(2)
DRAW_SLOT(3)
static const IMP DRAW_HOOKS[MAX_DRAW_CLASSES][2] = {
    {(IMP)draw_base_0, (IMP)draw_indexed_base_0}, {(IMP)draw_base_1, (IMP)draw_indexed_base_1},
    {(IMP)draw_base_2, (IMP)draw_indexed_base_2}, {(IMP)draw_base_3, (IMP)draw_indexed_base_3},
};

typedef struct { uint64_t width, height, depth; } mtl_size;

static uint64_t divisor_at_most(uint64_t n, uint64_t limit)
{
    if (n == 0 || limit == 0)
        return 1;
    for (uint64_t d = limit < n ? limit : n; d > 1; d--)
        if (n % d == 0)
            return d;
    return 1;
}

/* 局限：网格某一维是质数（或没有不超过请求大小的较大因数）时，这一维的线程组退化到很小，最坏为 1
 * （例如 width 509、请求 64 → 509 组 × 1 线程）。结果对"每个线程独立"的核函数仍然正确，但依赖线程组形状的核函数
 * ——用 threadgroup 内存 / threadgroup_barrier 在组内协作，或按 threads_per_threadgroup 做归约——会算错（且变慢）。
 * 改成向上取整铺满要求核函数自己做越界判断，核函数是调用方的、这里改不了，所以保留"恰好铺满"。
 * OpenGL 用它转换客户端顶点数组（逐顶点、线程间不协作）；别的调用方遇到上述核函数可能出错。 */
static void dispatch_threads(id self, SEL cmd, mtl_size threads, mtl_size group)
{
    mtl_size g = {divisor_at_most(threads.width, group.width), divisor_at_most(threads.height, group.height),
                  divisor_at_most(threads.depth, group.depth)};
    mtl_size n = {threads.width / g.width, threads.height / g.height, threads.depth / g.depth};
    ((void (*)(id, SEL, mtl_size, mtl_size))objc_msgSend)(self, sel_registerName("dispatchThreadgroups:threadsPerThreadgroup:"), n, g);
}

static int defines(Class cls, SEL sel)
{
    unsigned n = 0, found = 0;
    Method *list = class_copyMethodList(cls, &n);
    for (unsigned i = 0; i < n && !found; i++)
        found = method_getName(list[i]) == sel;
    free(list);
    return found;
}

static void hook_draws(void)
{
    static const char *const CLASSES[] = {"AGXA8XRenderContext", "AGXA8XSampledRenderContext"};
    SEL draw = sel_registerName("drawPrimitives:vertexStart:vertexCount:instanceCount:baseInstance:");
    SEL indexed = sel_registerName("drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:baseVertex:baseInstance:");
    unsigned used = 0;
    for (unsigned i = 0; i < sizeof CLASSES / sizeof *CLASSES && used < MAX_DRAW_CLASSES; i++) {
        Class cls = objc_getClass(CLASSES[i]);
        if (!cls)
            continue;
        if (defines(cls, draw)) {                         /* 只换本类自己定义的，继承来的由父类那份处理 */
            Method m = class_getInstanceMethod(cls, draw);
            draw_orig[used].draw = method_getImplementation(m);
            method_setImplementation(m, DRAW_HOOKS[used][0]);
        }
        if (defines(cls, indexed)) {
            Method m = class_getInstanceMethod(cls, indexed);
            draw_orig[used].indexed = method_getImplementation(m);
            method_setImplementation(m, DRAW_HOOKS[used][1]);
        }
        used++;
    }
    /* 计算编码器：本类定义了 dispatchThreads 的都换掉（不需要原实现） */
    Class device = objc_getClass("AGXA8XDevice");
    const char *image = device ? class_getImageName(device) : 0;
    unsigned count = 0;
    const char **names = image ? objc_copyClassNamesForImage(image, &count) : 0;
    SEL threads = sel_registerName("dispatchThreads:threadsPerThreadgroup:");
    for (unsigned i = 0; i < count; i++) {
        Class cls = objc_getClass(names[i]);
        if (cls && defines(cls, threads))
            method_setImplementation(class_getInstanceMethod(cls, threads), (IMP)dispatch_threads);
    }
    free(names);
}

static void sync_nop(id self, SEL _cmd) {}
static BOOL no(id self, SEL _cmd) { return NO; }
static BOOL yes(id self, SEL _cmd) { return YES; }
static uint64_t zero(id self, SEL _cmd) { return 0; }
static uint32_t one(id self, SEL _cmd) { return 1; }
static uint64_t compute_threads(id self, SEL _cmd) { return 512; }
static uint64_t compute_tg_memory(id self, SEL _cmd) { return 16384; }

/* 逐项实测不支持（管线创建失败/API 抛异常/结果错），或 A8X（Apple2 级）硬件本来没有 */
static const char *const UNSUPPORTED[] = {
    "supportsFragmentBufferWrites", "supportsRenderTextureWrites",
    "areRasterOrderGroupsSupported", "supportsRasterOrderGroups", "supportsRasterOrderGroupsColorAttachment",
    "supportsTileShaders", "supportsNonSquareTileShaders", "supportsImageBlocks", "supportsImageBlockSampleCoverageControl",
    "supportsQuadGroup", "isQuadDataSharingSupported", "supportsQuadShufflesAndBroadcast",
    "supportsNonUniformThreadgroupSize", "supportsBaseVertexInstanceDrawing", "supportsIndirectDrawAndDispatch",
    "supportsGFXIndirectCommandBuffers", "supportsCMPIndirectCommandBuffers",
    "supportsLayeredRendering", "supportsViewportAndScissorArray",
    "isBCTextureCompressionSupported", "supports3DBCTextures",
    "supportsPlacementHeaps", "isPlacementHeapSupported",  /* Metal 校验照样拒绝 MTLHeapTypePlacement（"not supported"），MoltenVK 却按家族去建 */
    "supportsMemorylessRenderTargets",                    /* 有帧缓冲读取后不需要；A8X 驱动按普通纹理取 memoryless 地址（0）会缺页卡死 */
};
static const struct { const char *sel; IMP imp; } LIMITS[] = {
    {"maxTotalComputeThreadsPerThreadgroup", (IMP)compute_threads},   /* 管线实际上限 512 */
    {"maxComputeThreadgroupMemory", (IMP)compute_tg_memory},          /* 实际 16384 */
};

static const struct { const char *sel; IMP imp; const char *types; } METHODS[] = {
    {"isDepth24Stencil8PixelFormatSupported", (IMP)no, "B16@0:8"},
    {"supportsBCTextureCompression", (IMP)no, "B16@0:8"},
    {"isLowPower", (IMP)no, "B16@0:8"},
    {"isHeadless", (IMP)no, "B16@0:8"},
    {"isRemovable", (IMP)no, "B16@0:8"},
    {"location", (IMP)zero, "Q16@0:8"},            /* MTLDeviceLocationBuiltIn */
    {"locationNumber", (IMP)zero, "Q16@0:8"},
    {"maxTransferRate", (IMP)zero, "Q16@0:8"},
    {"peerGroupID", (IMP)zero, "Q16@0:8"},
    {"peerIndex", (IMP)zero, "I16@0:8"},
    {"peerCount", (IMP)one, "I16@0:8"},
};

__attribute__((constructor)) static void refract_agx_shim(void)
{
    Class blit = objc_getClass("AGXA8XBlitContext");
    if (blit) {                                           /* 父类有报错实现，本类没有：addMethod 只加到本类 */
        class_addMethod(blit, sel_registerName("synchronizeResource:"), (IMP)sync_nop, "v24@0:8@16");
        class_addMethod(blit, sel_registerName("synchronizeTexture:slice:level:"), (IMP)sync_nop, "v40@0:8@16Q24Q32");
    }
    hook_draws();
    Class cls = objc_getClass("AGXA8XDevice");
    if (!cls)
        return;
    for (unsigned i = 0; i < sizeof METHODS / sizeof *METHODS; i++) {
        SEL sel = sel_registerName(METHODS[i].sel);
        if (!class_respondsToSelector(cls, sel))
            class_addMethod(cls, sel, METHODS[i].imp, METHODS[i].types);
    }
    class_replaceMethod(cls, sel_registerName("isFramebufferReadSupported"), (IMP)yes, "B16@0:8");
    for (unsigned i = 0; i < sizeof UNSUPPORTED / sizeof *UNSUPPORTED; i++) {
        Method m = class_getInstanceMethod(cls, sel_registerName(UNSUPPORTED[i]));
        if (m)                                            /* 沿用原方法的类型编码；没有这个选择子的不凭空添加 */
            class_replaceMethod(cls, method_getName(m), (IMP)no, method_getTypeEncoding(m));
    }
    for (unsigned i = 0; i < sizeof LIMITS / sizeof *LIMITS; i++) {
        Method m = class_getInstanceMethod(cls, sel_registerName(LIMITS[i].sel));
        if (m)
            class_replaceMethod(cls, method_getName(m), LIMITS[i].imp, method_getTypeEncoding(m));
    }
    static const struct { const char *sel; IMP imp; IMP *orig; } HOOKS[] = {
        {"newTextureWithDescriptor:", (IMP)new_texture, &new_texture_orig},
        {"allocBufferSubDataWithLength:options:alignment:heapIndex:bufferIndex:bufferOffset:", (IMP)sub_data, &sub_data_orig},
    };
    for (unsigned i = 0; i < sizeof HOOKS / sizeof *HOOKS; i++) {
        SEL sel = sel_registerName(HOOKS[i].sel);
        Method m = class_getInstanceMethod(cls, sel);
        if (m) {
            *HOOKS[i].orig = method_getImplementation(m);
            class_replaceMethod(cls, sel, HOOKS[i].imp, method_getTypeEncoding(m));
        }
    }
}
