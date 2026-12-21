// appleh6camerad：H6 摄像头守护进程。后端为 iOS 15 的 H6ISP.mediacapture，经 XPC 把帧（IOSurface）发给 DAL 插件
// 协议（字典）：op=list -> {devices:[{uid,name,formats:[{w,h,minfps,maxfps}]}]}；
//              op=start{dev,fmt,max,min} / rate{dev,max,min} / stop{dev} -> {err}
//              守护进程推送 op=frame{dev,surf,host(mach 时基)}
// 服务名借用 com.apple.appleh13camerad：App 沙盒只放行这个摄像头服务名。
// A8X 的 ISP 不能同时开两个传感器（第二个 start 回 kIOReturnNotPermitted），开一个就停另一个。
// 后置传感器装反（与前置差 180°），这里用 vImage 转正。
#import <Foundation/Foundation.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <IOSurface/IOSurface.h>
#include <xpc/xpc.h>
#include <mach/mach_time.h>
#include <dlfcn.h>
#include <Accelerate/Accelerate.h>
#include <Security/Security.h>
#include <bsm/libbsm.h>
#include <sys/stat.h>

#define SERVICE "com.apple.appleh13camerad"

typedef struct {
    uintptr_t version, size;
    void *equal, *invalidate, *finalize, *desc;
    OSStatus (*copyProperty)(CFTypeRef, CFStringRef, CFAllocatorRef, void *);
    OSStatus (*setProperty)(CFTypeRef, CFStringRef, CFTypeRef);
} BaseClass;
typedef struct { uintptr_t reserved; const BaseClass *base; const uintptr_t *derived; } VTable;
extern const VTable *CMBaseObjectGetVTable(CFTypeRef);

static void *cmc;
static CFTypeRef (*streamBase)(CFTypeRef);
static CFStringRef K(const char *n) { return *(CFStringRef *)dlsym(cmc, n); }
static CFTypeRef copyp(CFTypeRef o, const char *n)
{
    CFTypeRef v = 0;
    CMBaseObjectGetVTable(o)->base->copyProperty(o, K(n), kCFAllocatorDefault, &v);
    return v;
}
static OSStatus setp(CFTypeRef o, const char *n, CFTypeRef v)
{
    return CMBaseObjectGetVTable(o)->base->setProperty(o, K(n), v);
}

// 格式取自 ISP 上报的 SupportedFormatsArray（420v，按 宽/高/最高帧率 去重）
typedef struct { int isp, w, h; double minfps, maxfps; } Fmt;
#define MAXFMT 32

typedef struct {
    char uid[64];
    const char *name;
    Fmt fmts[MAXFMT];
    int nfmts, ispStream;
    CFTypeRef fig;
    CMBufferQueueRef queue;
    int flip;                   // 传感器装反：出帧前转 180°
    int active;                 // 当前 ISP 格式号，-1 = 未开流
    CVPixelBufferPoolRef pool;  // 旋转后的帧
    CFTypeRef keep[2];          // 留住最近两帧，避免缓冲池过早复用客户端正在读的 IOSurface
    uint64_t lastHost;
} Dev;

static Dev devs[] = {
    {.name = "FaceTime HD Camera", .ispStream = 1, .active = -1},
    {.name = "iSight Camera", .ispStream = 0, .flip = 1, .active = -1},
};
#define NDEV 2

// 来访者校验。DAL 插件跑在 App 自己的进程里，所以不能按可执行文件路径白名单（会挡掉所有 App），
// 改为按 OS 对摄像头本来的规则逐条核对（连接建立时一次，不通过就取消连接）：
//   1. euid 必须是 root 或当前控制台用户（/dev/console 属主）：别的登录用户、后台服务账号拿不到画面；
//   2. 在沙盒里的进程必须被允许 device-camera 操作（App 沙盒只有带 com.apple.security.device.camera 才放行）。
//      服务名借的是 appleh13camerad，App 沙盒能 look up 它，所以这一条在这里补上；
//   3. 开了 hardened runtime 的非平台二进制必须带 com.apple.security.device.camera 授权（与系统对
//      hardened runtime 的要求一致）；平台二进制（FaceTime、Photo Booth、WebKit 的 GPU 进程等）放行。
// 沙盒检查按审计令牌（sandbox_check_by_audit_token，运行时 dlsym 取，SDK 没有公开声明），不受 pid 复用影响；
// 取不到时才退回按 pid 的 sandbox_check（连接建立时立即检查，复用窗口很小）。
// 先用 SANDBOX_FILTER_NONE + 空操作名问"在不在沙盒里"：不在沙盒里的进程（终端里跑的程序、平台守护进程）
// 不再查 device-camera，照常放行；在沙盒里、或连这一问都出错的进程，device-camera 检查出错（-1）按拒绝处理（C-05）。
// TCC 的"允许访问摄像头"用户授权仍由 App 侧 CoreMediaIO/AVFoundation 走 tccd，这里不重复查
// （要以审计令牌替别的进程查 TCC 需要守护进程带 tcc 私有授权，未验证，故不做；列入下一轮 P4）。
extern void xpc_connection_get_audit_token(xpc_connection_t, audit_token_t *);
extern int sandbox_check(pid_t, const char *, int, ...);
typedef int (*SandboxCheckByToken)(audit_token_t, const char *, int, ...);
#define SB_FILTER_NONE 0            // enum sandbox_filter_type 的 SANDBOX_FILTER_NONE（私有头文件）

// 返回值同 sandbox_check：0 = 允许（问"在不在沙盒"时 = 不在），1 = 拒绝（= 在沙盒里），-1 = 出错
static int sandboxCheck(audit_token_t tok, pid_t pid, const char *op)
{
    static SandboxCheckByToken byToken;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ byToken = (SandboxCheckByToken)dlsym(RTLD_DEFAULT, "sandbox_check_by_audit_token"); });
    if (byToken) return byToken(tok, op, SB_FILTER_NONE);
    return sandbox_check(pid, op, SB_FILTER_NONE);
}
// SDK 把 SecTaskGetCodeSignStatus 标成 macOS 不可用；改用 libsystem 的 csops_audittoken（CS_OPS_STATUS = 0），按审计令牌查，不受 pid 复用影响。
extern int csops_audittoken(pid_t, unsigned int, void *, size_t, audit_token_t *);
#define CS_RUNTIME_FLAG         0x00010000
#define CS_PLATFORM_BINARY_FLAG 0x04000000

static BOOL peerAllowed(xpc_connection_t c)
{
    audit_token_t tok;
    xpc_connection_get_audit_token(c, &tok);
    uid_t euid = audit_token_to_euid(tok);
    pid_t pid = audit_token_to_pid(tok);
    struct stat st;
    if (stat("/dev/console", &st) == 0) {
        if (euid != 0 && euid != st.st_uid) {
            NSLog(@"拒绝 pid %d：euid %u 不是 root 也不是控制台用户 %u", pid, euid, st.st_uid);
            return NO;
        }
    } else if (euid != 0 && euid < 501) {    // 读不到控制台属主（如守护进程沙盒不放行）：至少挡掉系统服务账号
        NSLog(@"拒绝 pid %d：euid %u 是系统账号（/dev/console 不可读）", pid, euid);
        return NO;
    }
    // 不在沙盒里（0）就不查 device-camera；在沙盒里（1）或查不清（-1）时，device-camera 必须明确允许（0）
    int sandboxed = sandboxCheck(tok, pid, NULL);
    if (sandboxed != 0) {
        int sb = sandboxCheck(tok, pid, "device-camera");
        if (sb != 0) {
            NSLog(@"拒绝 pid %d：%@", pid, sb == 1 ? @"沙盒不允许 device-camera"
                                                 : @"沙盒检查出错（在沙盒里或无法确认，按拒绝处理）");
            return NO;
        }
    }
    SecTaskRef task = SecTaskCreateWithAuditToken(kCFAllocatorDefault, tok);
    if (!task) {
        NSLog(@"拒绝 pid %d：取不到代码签名信息", pid);
        return NO;
    }
    BOOL ok = YES;
    uint32_t cs = 0;
    if (csops_audittoken(pid, 0 /* CS_OPS_STATUS */, &cs, sizeof cs, &tok) != 0) {
        NSLog(@"拒绝 pid %d：读不到代码签名状态", pid);
        CFRelease(task);
        return NO;
    }
    if ((cs & CS_RUNTIME_FLAG) && !(cs & CS_PLATFORM_BINARY_FLAG)) {
        CFTypeRef v = SecTaskCopyValueForEntitlement(task, CFSTR("com.apple.security.device.camera"), NULL);
        ok = v && CFGetTypeID(v) == CFBooleanGetTypeID() && CFBooleanGetValue(v);
        if (v) CFRelease(v);
        if (!ok) NSLog(@"拒绝 pid %d：hardened runtime 但没有 com.apple.security.device.camera", pid);
    }
    CFRelease(task);
    return ok;
}

static dispatch_queue_t q;
static NSMutableArray *clients;             // 每项 @[conn, NSMutableIndexSet(已开流设备)]

static NSMutableIndexSet *startedOf(xpc_connection_t c)
{
    for (NSArray *e in clients)
        if (e[0] == (id)c) return e[1];
    return nil;
}

static CVPixelBufferRef rotate180(Dev *v, CVPixelBufferRef src)
{
    size_t w = CVPixelBufferGetWidth(src), h = CVPixelBufferGetHeight(src);
    if (!v->pool) {
        NSDictionary *a = @{(id)kCVPixelBufferPixelFormatTypeKey: @(CVPixelBufferGetPixelFormatType(src)),
                            (id)kCVPixelBufferWidthKey: @(w), (id)kCVPixelBufferHeightKey: @(h),
                            (id)kCVPixelBufferIOSurfacePropertiesKey: @{}};
        CVPixelBufferPoolCreate(0, 0, (__bridge CFDictionaryRef)a, &v->pool);
    }
    CVPixelBufferRef dst = 0;
    CVPixelBufferPoolCreatePixelBuffer(0, v->pool, &dst);
    if (!dst) return 0;
    CVPixelBufferLockBaseAddress(src, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferLockBaseAddress(dst, 0);
    for (size_t i = 0; i < 2; i++) {     // Y 平面按 8 位、CbCr 平面按 16 位（一对色度）整体转 180°
        vImage_Buffer a = {CVPixelBufferGetBaseAddressOfPlane(src, i), CVPixelBufferGetHeightOfPlane(src, i),
                           CVPixelBufferGetWidthOfPlane(src, i), CVPixelBufferGetBytesPerRowOfPlane(src, i)};
        vImage_Buffer b = {CVPixelBufferGetBaseAddressOfPlane(dst, i), a.height, a.width,
                           CVPixelBufferGetBytesPerRowOfPlane(dst, i)};
        if (i == 0) vImageRotate90_Planar8(&a, &b, kRotate180DegreesClockwise, 0, kvImageNoFlags);
        else vImageRotate90_Planar16U(&a, &b, kRotate180DegreesClockwise, 0, kvImageNoFlags);
    }
    CVPixelBufferUnlockBaseAddress(dst, 0);
    CVPixelBufferUnlockBaseAddress(src, kCVPixelBufferLock_ReadOnly);
    return dst;
}

static void frameArrived(void *ctx, CMBufferQueueTriggerToken token)
{
    int d = (int)(intptr_t)ctx;
    dispatch_async(q, ^{
        Dev *v = &devs[d];
        CMSampleBufferRef sb;
        while ((sb = (CMSampleBufferRef)CMBufferQueueDequeueAndRetain(v->queue))) {
            CFTypeRef hold = sb;
            CMTime pts = CMSampleBufferGetPresentationTimeStamp(sb);     // 转正分支会释放 sb，先取时间
            CVPixelBufferRef pb = CMSampleBufferGetImageBuffer(sb);
            if (pb && v->flip) {
                pb = rotate180(v, pb);
                CFRelease(sb);
                hold = pb;
            }
            IOSurfaceRef surf = pb ? CVPixelBufferGetIOSurface(pb) : 0;
            if (surf) {
                xpc_object_t m = xpc_dictionary_create(0, 0, 0);
                xpc_dictionary_set_string(m, "op", "frame");
                xpc_dictionary_set_int64(m, "dev", d);
                // 后置 ISP 的缓冲 PTS 常无效/为 0：消费端（QuickTime 的 CMIO 同步器）按 PTS 递增判帧，0 会整帧丢弃
                uint64_t host = CMTIME_IS_VALID(pts) ? CMClockConvertHostTimeToSystemUnits(pts) : 0;
                if (host == 0 || host <= v->lastHost) host = mach_absolute_time();
                v->lastHost = host;
                xpc_dictionary_set_uint64(m, "host", host);
                xpc_object_t so = IOSurfaceCreateXPCObject(surf);
                xpc_dictionary_set_value(m, "surf", so);
                for (NSArray *e in clients)
                    if ([e[1] containsIndex:d]) xpc_connection_send_message((xpc_connection_t)e[0], m);
            }
            if (v->keep[0]) CFRelease(v->keep[0]);
            v->keep[0] = v->keep[1];
            v->keep[1] = hold;
        }
    });
}

static void devHalt(int d)
{
    Dev *v = &devs[d];
    CFTypeRef s = streamBase(v->fig);
    OSStatus (*stop)(CFTypeRef) = (void *)CMBaseObjectGetVTable(s)->derived[2];
    NSLog(@"%s 停流 %d", v->name, (int)stop(v->fig));
    v->active = -1;
    for (int i = 0; i < 2; i++)
        if (v->keep[i]) { CFRelease(v->keep[i]); v->keep[i] = 0; }
    if (v->pool) { CVPixelBufferPoolRelease(v->pool); v->pool = 0; }
}

static void devRate(int d, double maxfps, double minfps)
{
    CFTypeRef s = streamBase(devs[d].fig);
    setp(s, "kFigCaptureStreamProperty_MaximumFrameRate", (__bridge CFNumberRef)@(maxfps));
    setp(s, "kFigCaptureStreamProperty_MinimumFrameRate", (__bridge CFNumberRef)@(minfps));
}

static int devStart(int d, int fi, double maxfps, double minfps)
{
    Dev *v = &devs[d];
    int isp = v->fmts[fi].isp;
    if (v->active == isp) { devRate(d, maxfps, minfps); return 0; }
    CFTypeRef s = streamBase(v->fig);
    OSStatus (*start)(CFTypeRef) = (void *)CMBaseObjectGetVTable(s)->derived[1];
    for (int o = 0; o < NDEV; o++)       // ISP 不能两颗传感器同时出流：开这颗就停掉另一颗
        if (o != d && devs[o].active >= 0) devHalt(o);
    if (v->active >= 0) devHalt(d);
    OSStatus st = setp(s, "kFigCaptureStreamProperty_FormatIndex", (__bridge CFNumberRef)@(isp));
    devRate(d, maxfps, minfps);
    if (!v->queue) {
        v->queue = (CMBufferQueueRef)copyp(s, "kFigCaptureStreamProperty_BufferQueue");
        CMBufferQueueTriggerToken t;
        CMBufferQueueInstallTriggerWithIntegerThreshold(v->queue, frameArrived, (void *)(intptr_t)d,
                                                        kCMBufferQueueTrigger_WhenBufferCountBecomesGreaterThan, 0, &t);
    }
    OSStatus r = start(v->fig);
    NSLog(@"%s 开流 ISP 格式 %d (%dx%d %g-%g fps): set=%d start=%d", v->name, isp, v->fmts[fi].w, v->fmts[fi].h,
          minfps, maxfps, (int)st, (int)r);
    v->active = r ? -1 : isp;
    return r ? r : st;
}

static void devStopIfIdle(int d)
{
    for (NSArray *e in clients)
        if ([e[1] containsIndex:d]) return;
    if (devs[d].active >= 0) devHalt(d);
}

static xpc_object_t listReply(void)
{
    xpc_object_t arr = xpc_array_create(0, 0);
    for (int d = 0; d < NDEV; d++) {
        xpc_object_t e = xpc_dictionary_create(0, 0, 0), fa = xpc_array_create(0, 0);
        xpc_dictionary_set_string(e, "uid", devs[d].uid);
        xpc_dictionary_set_string(e, "name", devs[d].name);
        for (int i = 0; i < devs[d].nfmts; i++) {
            xpc_object_t f = xpc_dictionary_create(0, 0, 0);
            xpc_dictionary_set_int64(f, "w", devs[d].fmts[i].w);
            xpc_dictionary_set_int64(f, "h", devs[d].fmts[i].h);
            xpc_dictionary_set_double(f, "minfps", devs[d].fmts[i].minfps);
            xpc_dictionary_set_double(f, "maxfps", devs[d].fmts[i].maxfps);
            xpc_array_append_value(fa, f);
        }
        xpc_dictionary_set_value(e, "formats", fa);
        xpc_array_append_value(arr, e);
    }
    return arr;
}

static void handle(xpc_connection_t c, xpc_object_t m)
{
    if (xpc_get_type(m) == XPC_TYPE_ERROR) {
        NSMutableIndexSet *set = startedOf(c);
        if (!set) return;
        [clients filterUsingPredicate:[NSPredicate predicateWithBlock:^BOOL(NSArray *e, id b) { return e[0] != (id)c; }]];
        [set enumerateIndexesUsingBlock:^(NSUInteger d, BOOL *stop) { devStopIfIdle((int)d); }];
        return;
    }
    const char *op = xpc_dictionary_get_string(m, "op");
    xpc_object_t r = xpc_dictionary_create_reply(m);
    int d = (int)xpc_dictionary_get_int64(m, "dev");
    if (!op || !r) return;
    if (!strcmp(op, "list"))
        xpc_dictionary_set_value(r, "devices", listReply());
    else if (d >= 0 && d < NDEV && !strcmp(op, "start")) {
        int fi = (int)xpc_dictionary_get_int64(m, "fmt");
        int err = fi >= 0 && fi < devs[d].nfmts
                ? devStart(d, fi, xpc_dictionary_get_double(m, "max"), xpc_dictionary_get_double(m, "min")) : -1;
        if (!err) [startedOf(c) addIndex:d];
        xpc_dictionary_set_int64(r, "err", err);
    } else if (d >= 0 && d < NDEV && !strcmp(op, "rate")) {
        if (devs[d].active >= 0) devRate(d, xpc_dictionary_get_double(m, "max"), xpc_dictionary_get_double(m, "min"));
        xpc_dictionary_set_int64(r, "err", 0);
    } else if (d >= 0 && d < NDEV && !strcmp(op, "stop")) {
        [startedOf(c) removeIndex:d];
        devStopIfIdle(d);
        xpc_dictionary_set_int64(r, "err", 0);
    }
    xpc_connection_send_message(c, r);
}

int main(int argc, char **argv)
{
    @autoreleasepool {
        cmc = dlopen("/System/Library/PrivateFrameworks/CMCapture.framework/Versions/A/CMCapture", RTLD_NOW);
        void *h = dlopen("/System/Library/MediaCapture/H6ISP.mediacapture", RTLD_NOW);
        if (!cmc || !h) { NSLog(@"dlopen: %s", dlerror()); return 1; }
        streamBase = dlsym(cmc, "FigCaptureStreamGetFigBaseObject");
        OSStatus (*create)(CFAllocatorRef, void *, CFTypeRef *) = dlsym(h, "H6ISPCaptureDeviceCreate");
        CFTypeRef dev = 0;
        OSStatus st = create(kCFAllocatorDefault, 0, &dev);
        CFArrayRef streams = dev ? copyp(dev, "kFigCaptureDeviceProperty_StreamArray") : 0;
        if (st || !streams || CFArrayGetCount(streams) < 2) { NSLog(@"H6ISP 设备创建失败 %d", (int)st); return 1; }
        for (int d = 0; d < NDEV; d++)
            devs[d].fig = CFRetain(CFArrayGetValueAtIndex(streams, devs[d].ispStream));
        for (int d = 0; d < NDEV; d++) {     // 唯一 ID 取摄像头模组序列号
            NSDictionary *mi = CFBridgingRelease(copyp(streamBase(devs[d].fig), "kFigCaptureStreamProperty_ModuleInfo"));
            NSString *sn = mi[@"ModuleSerialNumber"];
            strlcpy(devs[d].uid, sn.length ? sn.UTF8String : devs[d].name, sizeof(devs[d].uid));
            NSArray *all = CFBridgingRelease(copyp(streamBase(devs[d].fig), "kFigCaptureStreamProperty_SupportedFormatsArray"));
            for (NSUInteger i = 0; i < all.count && devs[d].nfmts < MAXFMT; i++) {
                CMVideoFormatDescriptionRef fd = (__bridge CMVideoFormatDescriptionRef)all[i][@"FormatDescription"];
                if (CMFormatDescriptionGetMediaSubType(fd) != kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange) continue;
                CMVideoDimensions dim = CMVideoFormatDescriptionGetDimensions(fd);
                Fmt f = {(int)i, dim.width, dim.height, [all[i][@"VideoMinFrameRate"] doubleValue],
                         [all[i][@"VideoMaxFrameRate"] doubleValue]};
                int dup = 0;
                for (int j = 0; j < devs[d].nfmts; j++)
                    dup |= devs[d].fmts[j].w == f.w && devs[d].fmts[j].h == f.h && devs[d].fmts[j].maxfps == f.maxfps;
                if (!dup) devs[d].fmts[devs[d].nfmts++] = f;
            }
        }

        q = dispatch_queue_create("appleh6camerad", 0);
        clients = [NSMutableArray array];
        xpc_connection_t l = xpc_connection_create_mach_service(SERVICE, q, XPC_CONNECTION_MACH_SERVICE_LISTENER);
        xpc_connection_set_event_handler(l, ^(xpc_object_t c) {
            if (xpc_get_type(c) != XPC_TYPE_CONNECTION) return;
            if (!peerAllowed(c)) {          // 收到的连接处于挂起状态：先给空处理器并恢复，再取消
                xpc_connection_set_event_handler(c, ^(xpc_object_t m) {});
                xpc_connection_resume(c);
                xpc_connection_cancel(c);
                return;
            }
            [clients addObject:@[c, [NSMutableIndexSet indexSet]]];
            xpc_connection_set_target_queue(c, q);
            xpc_connection_set_event_handler(c, ^(xpc_object_t m) { handle(c, m); });
            xpc_connection_resume(c);
        });
        xpc_connection_resume(l);
        NSLog(@"appleh6camerad 已启动");
        dispatch_main();
    }
    return 0;
}
