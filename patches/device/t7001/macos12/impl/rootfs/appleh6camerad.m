// appleh6camerad：H6 摄像头守护进程。后端为 iOS 15 的 H6ISP.mediacapture，经 XPC 把帧（IOSurface）发给 DAL 插件
// 协议（字典）：op=list -> {devices:[{uid,name,back,formats:[{w,h,minfps,maxfps}]}]}（back=后置，插件据此报 Location）；
//              op=start{dev,fmt,max,min} / rate{dev,max,min} / stop{dev} -> {err}
//              守护进程推送 op=frame{dev,surf,host(mach 时基)}，要求插件回执（空回复即可）：每个客户端最多
//              MAX_INFLIGHT 帧没回执，再多就对这个客户端丢帧，App 卡住时 XPC 队列不会无限堆积；
//              另推送 op=paused/resumed{dev}（被别的摄像头抢占 / 恢复，订阅保留）和 op=stopped{dev}（恢复失败，订阅已撤销），这三种不要回执。
// 服务名借用 com.apple.appleh13camerad：App 沙盒只放行这个摄像头服务名。
// A8X 的 ISP 不能同时开两个传感器（第二个 start 回 kIOReturnNotPermitted），开一个就停另一个：后开的优先，
// 被停的那颗的订阅者收到 paused；后开的这颗没人用了，就按被停那颗最后一次的请求重新开流并发 resumed。
// 同一颗摄像头已被别的客户端按另一种格式订阅时，新的 start 回 ERR_BUSY（不在别人用着时改格式，避免录像中途换分辨率）。
// 方向：后置传感器装反（与前置差 180°），开机默认的横屏 R=90（Home 键在左）下后置要转 180°、前置不用；
// R=270（Home 键在右）时整机相对 R=90 转了 180°，两颗都要再转一次。R 来自 refract-rotate 发布的
// com.refract.display-rotation（格式见 rotate.c），见 flipNow()。转正用 vImage；不做镜像（预览镜像由 App 自己做，录下来的文件不能镜像）。
// 隐私：任一摄像头开流/停流时发 Darwin 通知 com.refract.camera.on / com.refract.camera.off，
//       并把 com.refract.camera.inuse 的状态设为 1/0（再 post 一次 inuse），供以后的"摄像头使用中"指示用。
// 空闲退出：没有任何客户端连接、没有任何开流、也没有任何订阅，持续 IDLE_EXIT 秒才退出（launchd 按需再拉起）。
//   有连接开着就不退：插件的同步请求带超时，但退出那一刻正在进行的请求会失败，App 那边看到的是一次出错。
// 偏好（域 com.refract.camera，全局：sudo defaults write /Library/Preferences/com.refract.camera RotationInvert -bool YES）：
//   RotationInvert：两颗摄像头的 180° 判断整体取反（上机发现方向整体反了时现场纠正）。每次从停止状态开流时重读。
#import <Foundation/Foundation.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <IOSurface/IOSurface.h>
#include <xpc/xpc.h>
#include <mach/mach_time.h>
#include <dlfcn.h>
#include <math.h>
#include <notify.h>
#include <time.h>
#include <Accelerate/Accelerate.h>
#include <IOKit/IOKitLib.h>
#include <Security/Security.h>
#include <bsm/libbsm.h>
#include <sys/stat.h>

#define SERVICE "com.apple.appleh13camerad"
#define ROTATION_NOTE "com.refract.display-rotation"
#define ROTATION_VALID (1ULL << 16)         // 状态位 16 = 有效；低 16 位 = DT 风格角度 (360-R)%360（rotate.c）
#define INUSE_NOTE "com.refract.camera.inuse"
#define ON_NOTE "com.refract.camera.on"
#define OFF_NOTE "com.refract.camera.off"
#define PREF_DOMAIN CFSTR("com.refract.camera")
#define MAX_INFLIGHT 2                      // 每个客户端最多这么多帧没回执
#define IDLE_EXIT 30                        // 秒
#define FPS_CEILING 120.0                   // 客户端帧率的绝对上限（另受格式自身的范围约束）
#define DROP_LOG_NS (5ULL * NSEC_PER_SEC)   // 丢帧日志最少间隔
#define ERR_BUSY ((int)0x21686F67)          // '!hog' = kCMIODevicePermissionsError：别的 App 正按另一种格式用着
#define ERR_DENIED ((int)0xE00002E2)        // kIOReturnNotPermitted：开流时已不是控制台用户
#ifndef NOTIFY_TOKEN_INVALID
#define NOTIFY_TOKEN_INVALID (-1)
#endif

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
    int flip;                   // 传感器装反：R=90 时出帧前转 180°
    int back;                   // 后置（背对用户）：插件报 kCMIODevicePropertyLocationExternalDevice，不报装在屏幕上
    int active;                 // 当前 ISP 格式号，-1 = 未开流
    int req;                    // 订阅者共用的格式（fmts 下标），-1 = 从未成功开流；被抢占后按它恢复
    double reqMax, reqMin;      // 最近一次请求的帧率
    uint64_t wantedAt;          // 最近一次成功开流的序号：恢复时先恢复最近要的那颗
    CVPixelBufferPoolRef pool;  // 旋转后的帧
    size_t poolW, poolH;        // pool 按这个尺寸/像素格式建的，帧变了就重建
    OSType poolFmt;
    CFTypeRef keep[2];          // 留住最近两帧，避免缓冲池过早复用客户端正在读的 IOSurface
    uint64_t lastHost;
    uint64_t drops, lastDropLog;
} Dev;

static Dev devs[] = {
    {.name = "FaceTime HD Camera", .ispStream = 1, .active = -1, .req = -1},
    {.name = "iSight Camera", .ispStream = 0, .flip = 1, .back = 1, .active = -1, .req = -1},
};
#define NDEV 2

// 来访者校验。DAL 插件跑在 App 自己的进程里，所以不能按可执行文件路径白名单（会挡掉所有 App），
// 改为按 OS 对摄像头本来的规则逐条核对（连接建立时一次，不通过就取消连接；第 1 条在每次开流时再查一次）：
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

// 规则 1：root 或当前控制台用户。快速切换用户后，原用户的 App 再开流会被这里挡住
static BOOL euidAllowed(audit_token_t tok)
{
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
    return YES;
}

static BOOL peerAllowed(xpc_connection_t c)
{
    audit_token_t tok;
    xpc_connection_get_audit_token(c, &tok);
    pid_t pid = audit_token_to_pid(tok);
    if (!euidAllowed(tok)) return NO;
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

// 以下状态只在 q 上读写
static dispatch_queue_t q;

@interface Client : NSObject {
@public
    xpc_connection_t conn;
    NSMutableIndexSet *started;     // 已订阅（开流成功）的设备
    int inflight;                   // 已发出、插件还没回执的帧
}
@end
@implementation Client
@end

static NSMutableArray<Client *> *clients;
static int uiR = 90;                // 界面角度 R（rotate.c 的定义），只认两个横屏；竖屏沿用最近一次横屏
static BOOL rotationInvert;         // 偏好 RotationInvert
static uint64_t startSeq;
static int inuseToken = NOTIFY_TOKEN_INVALID, inuseNow = -1;
static dispatch_source_t idleTimer;

static Client *clientOf(xpc_connection_t c)
{
    for (Client *e in clients)
        if (e->conn == c) return e;
    return nil;
}

// 有没有（除 except 以外的）客户端订阅了设备 d
static BOOL subscribed(int d, Client *except)
{
    for (Client *e in clients)
        if (e != except && [e->started containsIndex:d]) return YES;
    return NO;
}

// 推送给订阅了设备 d 的客户端（不要回执）
static void tell(int d, const char *op)
{
    xpc_object_t m = xpc_dictionary_create(0, 0, 0);
    xpc_dictionary_set_string(m, "op", op);
    xpc_dictionary_set_int64(m, "dev", d);
    for (Client *e in clients)
        if ([e->started containsIndex:d]) xpc_connection_send_message(e->conn, m);
}

static void loadPrefs(void)
{
    CFPreferencesAppSynchronize(PREF_DOMAIN);
    Boolean valid = false, value = CFPreferencesGetAppBooleanValue(CFSTR("RotationInvert"), PREF_DOMAIN, &valid);
    BOOL invert = valid && value;
    if (invert != rotationInvert) NSLog(@"偏好 RotationInvert = %d", invert);
    rotationInvert = invert;
}

// 低 16 位是 DT 风格角度 a = (360-R)%360，R = (360-a)%360：R=90（Home 在左，开机默认）↔ a=270，R=270 ↔ a=90。
// 与触摸插件（touch_plugin.c 的 rotation_sync / read_dt_rotation）同一换算。
static int rFromAngle(uint32_t a)
{
    return a < 360 && a % 90 == 0 ? (int)((360 - a) % 360) : -1;
}

static void setR(int r, const char *from)
{
    if (r != 90 && r != 270) return;        // 竖屏（AllowPortrait）不做 90° 旋转，沿用最近一次横屏的判断
    if (r != uiR) NSLog(@"界面角度 R=%d（%s）", r, from);
    uiR = r;
}

static void readRotation(int token)
{
    uint64_t s = 0;
    if (notify_get_state(token, &s) != NOTIFY_STATUS_OK || !(s & ROTATION_VALID)) return;
    setR(rFromAngle((uint32_t)(s & 0xFFFF)), ROTATION_NOTE);
}

// refract-rotate 还没发布过时用 iBEC 写的 DT /chosen display-rotation（同一种 DT 风格角度）
static int dtRotation(void)
{
    io_registry_entry_t chosen = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/chosen");
    CFTypeRef data = chosen ? IORegistryEntryCreateCFProperty(chosen, CFSTR("display-rotation"), NULL, 0) : NULL;
    uint32_t a = 1;     // 读不到就是无效值
    if (data && CFGetTypeID(data) == CFDataGetTypeID() && CFDataGetLength(data) >= 4)
        CFDataGetBytes(data, CFRangeMake(0, 4), (UInt8 *)&a);
    if (data) CFRelease(data);
    if (chosen) IOObjectRelease(chosen);
    return rFromAngle(a);
}

// 本帧要不要转 180°
static int flipNow(const Dev *v)
{
    return v->flip ^ (uiR == 270) ^ (rotationInvert ? 1 : 0);
}

static void dropFrame(Dev *v, const char *why)
{
    v->drops++;
    uint64_t now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    if (v->lastDropLog && now - v->lastDropLog < DROP_LOG_NS) return;
    v->lastDropLog = now;
    NSLog(@"%s 丢帧：%s（累计 %llu）", v->name, why, v->drops);
}

static CVPixelBufferRef rotate180(Dev *v, CVPixelBufferRef src)
{
    size_t w = CVPixelBufferGetWidth(src), h = CVPixelBufferGetHeight(src);
    OSType pf = CVPixelBufferGetPixelFormatType(src);
    if (CVPixelBufferGetPlaneCount(src) != 2) { dropFrame(v, "源帧不是双平面"); return 0; }
    if (v->pool && (v->poolW != w || v->poolH != h || v->poolFmt != pf)) {    // 格式变了：按新帧重建
        CVPixelBufferPoolRelease(v->pool);
        v->pool = 0;
    }
    if (!v->pool) {
        NSDictionary *a = @{(id)kCVPixelBufferPixelFormatTypeKey: @(pf),
                            (id)kCVPixelBufferWidthKey: @(w), (id)kCVPixelBufferHeightKey: @(h),
                            (id)kCVPixelBufferIOSurfacePropertiesKey: @{}};
        if (CVPixelBufferPoolCreate(0, 0, (__bridge CFDictionaryRef)a, &v->pool) || !v->pool) {
            v->pool = 0;
            dropFrame(v, "建不了旋转缓冲池");
            return 0;
        }
        v->poolW = w, v->poolH = h, v->poolFmt = pf;
    }
    CVPixelBufferRef dst = 0;
    if (CVPixelBufferPoolCreatePixelBuffer(0, v->pool, &dst) || !dst) { dropFrame(v, "缓冲池取不到缓冲"); return 0; }
    if (CVPixelBufferGetPlaneCount(dst) != 2) {
        CFRelease(dst);
        dropFrame(v, "目标缓冲不是双平面");
        return 0;
    }
    if (CVPixelBufferLockBaseAddress(src, kCVPixelBufferLock_ReadOnly)) {
        CFRelease(dst);
        dropFrame(v, "锁不住源帧");
        return 0;
    }
    if (CVPixelBufferLockBaseAddress(dst, 0)) {
        CVPixelBufferUnlockBaseAddress(src, kCVPixelBufferLock_ReadOnly);
        CFRelease(dst);
        dropFrame(v, "锁不住目标缓冲");
        return 0;
    }
    const char *bad = 0;
    for (size_t i = 0; i < 2 && !bad; i++) {     // Y 平面按 8 位、CbCr 平面按 16 位（一对色度）整体转 180°
        vImage_Buffer a = {CVPixelBufferGetBaseAddressOfPlane(src, i), CVPixelBufferGetHeightOfPlane(src, i),
                           CVPixelBufferGetWidthOfPlane(src, i), CVPixelBufferGetBytesPerRowOfPlane(src, i)};
        // 目标的宽高、行跨度都取目标自己的；与源不一致就不写（防止越界）
        vImage_Buffer b = {CVPixelBufferGetBaseAddressOfPlane(dst, i), CVPixelBufferGetHeightOfPlane(dst, i),
                           CVPixelBufferGetWidthOfPlane(dst, i), CVPixelBufferGetBytesPerRowOfPlane(dst, i)};
        if (!a.data || !b.data || a.width != b.width || a.height != b.height) { bad = "源与目标平面尺寸不一致"; break; }
        vImage_Error e = i == 0 ? vImageRotate90_Planar8(&a, &b, kRotate180DegreesClockwise, 0, kvImageNoFlags)
                                : vImageRotate90_Planar16U(&a, &b, kRotate180DegreesClockwise, 0, kvImageNoFlags);
        if (e != kvImageNoError) bad = "vImage 旋转失败";
    }
    CVPixelBufferUnlockBaseAddress(dst, 0);
    CVPixelBufferUnlockBaseAddress(src, kCVPixelBufferLock_ReadOnly);
    if (bad) {
        CFRelease(dst);
        dropFrame(v, bad);
        return 0;
    }
    CVBufferPropagateAttachments(src, dst);     // 色彩矩阵等附件随帧带过去
    return dst;
}

// 有没有订阅了设备 d、而且还能再收一帧的客户端（都满了就整帧不处理，省掉旋转）
static BOOL anyReady(int d)
{
    for (Client *e in clients)
        if ([e->started containsIndex:d] && e->inflight < MAX_INFLIGHT) return YES;
    return NO;
}

static void sendFrame(int d, IOSurfaceRef surf, uint64_t host)
{
    xpc_object_t m = xpc_dictionary_create(0, 0, 0);
    xpc_dictionary_set_string(m, "op", "frame");
    xpc_dictionary_set_int64(m, "dev", d);
    xpc_dictionary_set_uint64(m, "host", host);
    xpc_object_t so = IOSurfaceCreateXPCObject(surf);
    xpc_dictionary_set_value(m, "surf", so);
    for (Client *e in clients) {
        if (![e->started containsIndex:d] || e->inflight >= MAX_INFLIGHT) continue;
        e->inflight++;
        Client *cl = e;
        // 回执（含连接断开时的错误回复）在 q 上到达，计数减一
        xpc_connection_send_message_with_reply(e->conn, m, q, ^(xpc_object_t r) { cl->inflight--; });
    }
}

static void frameArrived(void *ctx, CMBufferQueueTriggerToken token)
{
    int d = (int)(intptr_t)ctx;
    dispatch_async(q, ^{
        Dev *v = &devs[d];
        CMSampleBufferRef sb;
        while (v->queue && (sb = (CMSampleBufferRef)CMBufferQueueDequeueAndRetain(v->queue))) {
            if (v->active < 0 || !anyReady(d)) {      // 已停流，或客户端都还没收完：丢掉，不做旋转
                CFRelease(sb);
                continue;
            }
            CFTypeRef hold = sb;
            CMTime pts = CMSampleBufferGetPresentationTimeStamp(sb);     // 转正分支会释放 sb，先取时间
            CVPixelBufferRef pb = CMSampleBufferGetImageBuffer(sb);
            if (pb && flipNow(v)) {
                CVPixelBufferRef out = rotate180(v, pb);
                CFRelease(sb);
                if (!out) continue;                 // 转不了就丢这一帧（rotate180 已限频记日志）
                pb = out;
                hold = out;
            }
            IOSurfaceRef surf = pb ? CVPixelBufferGetIOSurface(pb) : 0;
            if (!surf) {
                CFRelease(hold);
                dropFrame(v, "帧没有 IOSurface");
                continue;
            }
            // 后置 ISP 的缓冲 PTS 常无效/为 0：消费端（QuickTime 的 CMIO 同步器）按 PTS 递增判帧，0 会整帧丢弃
            uint64_t host = CMTIME_IS_VALID(pts) ? CMClockConvertHostTimeToSystemUnits(pts) : 0;
            if (host == 0 || host <= v->lastHost) host = mach_absolute_time();
            v->lastHost = host;
            sendFrame(d, surf, host);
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

// 客户端给的帧率：非有限值/非正数换成默认，夹到格式自身的范围（和 FPS_CEILING）里，min ≤ max
static void sanitizeRate(const Fmt *f, double *maxfps, double *minfps)
{
    double hi = f->maxfps > 0 && f->maxfps < FPS_CEILING ? f->maxfps : FPS_CEILING;
    double lo = f->minfps > 0 && f->minfps <= hi ? f->minfps : 1;
    if (lo > hi) lo = hi;
    double mx = *maxfps, mn = *minfps;
    if (!isfinite(mx) || mx <= 0) mx = hi < 30 ? hi : 30;
    mx = mx < lo ? lo : mx > hi ? hi : mx;
    if (!isfinite(mn) || mn <= 0) mn = lo;
    mn = mn < lo ? lo : mn > mx ? mx : mn;
    *maxfps = mx, *minfps = mn;
}

static void devRate(int d, double maxfps, double minfps)
{
    CFTypeRef s = streamBase(devs[d].fig);
    setp(s, "kFigCaptureStreamProperty_MaximumFrameRate", (__bridge CFNumberRef)@(maxfps));
    setp(s, "kFigCaptureStreamProperty_MinimumFrameRate", (__bridge CFNumberRef)@(minfps));
}

// 记下成功生效的请求：被抢占后按它恢复
static void remember(int d, int fi, double maxfps, double minfps)
{
    devs[d].req = fi;
    devs[d].reqMax = maxfps, devs[d].reqMin = minfps;
}

// 帧率已由调用方 sanitizeRate。失败时 ISP 一定处于停流状态（不会无主出流）
static int devStart(int d, int fi, double maxfps, double minfps)
{
    Dev *v = &devs[d];
    int isp = v->fmts[fi].isp;
    if (v->active == isp) {
        devRate(d, maxfps, minfps);
        remember(d, fi, maxfps, minfps);
        return 0;
    }
    CFTypeRef s = streamBase(v->fig);
    OSStatus (*start)(CFTypeRef) = (void *)CMBaseObjectGetVTable(s)->derived[1];
    for (int o = 0; o < NDEV; o++)       // ISP 不能两颗传感器同时出流：开这颗就停掉另一颗，订阅保留，等这颗没人用了再恢复
        if (o != d && devs[o].active >= 0) {
            devHalt(o);
            tell(o, "paused");
        }
    if (v->active >= 0) devHalt(d);
    loadPrefs();
    OSStatus st = setp(s, "kFigCaptureStreamProperty_FormatIndex", (__bridge CFNumberRef)@(isp));
    if (st) {
        NSLog(@"%s 设 ISP 格式 %d 失败 %d，不开流", v->name, isp, (int)st);
        return st;
    }
    devRate(d, maxfps, minfps);
    if (!v->queue) {
        v->queue = (CMBufferQueueRef)copyp(s, "kFigCaptureStreamProperty_BufferQueue");
        if (!v->queue) {
            NSLog(@"%s 取不到缓冲队列，不开流", v->name);
            return -1;
        }
        CMBufferQueueTriggerToken t;
        OSStatus tr = CMBufferQueueInstallTriggerWithIntegerThreshold(v->queue, frameArrived, (void *)(intptr_t)d,
                                                        kCMBufferQueueTrigger_WhenBufferCountBecomesGreaterThan, 0, &t);
        if (tr) {
            NSLog(@"%s 装不上帧触发器 %d，不开流", v->name, (int)tr);
            CFRelease(v->queue);
            v->queue = 0;
            return tr;
        }
    }
    OSStatus r = start(v->fig);
    NSLog(@"%s 开流 ISP 格式 %d (%dx%d %g-%g fps): start=%d", v->name, isp, v->fmts[fi].w, v->fmts[fi].h,
          minfps, maxfps, (int)r);
    if (r) {
        devHalt(d);                     // 起流失败也补一次停流，保证不会有没人认领的流
        return r;
    }
    v->active = isp;
    remember(d, fi, maxfps, minfps);
    v->wantedAt = ++startSeq;
    return 0;
}

static void devStopIfIdle(int d)
{
    if (!subscribed(d, nil) && devs[d].active >= 0) devHalt(d);
}

// 没有任何摄像头在出流时，恢复被抢占、仍有订阅者的那颗（最近要过的优先）；恢复不了就撤销它的订阅并通知 stopped
static void reconcile(void)
{
    for (int d = 0; d < NDEV; d++)
        if (devs[d].active >= 0) return;
    for (int tries = 0; tries < NDEV; tries++) {
        int best = -1;
        for (int d = 0; d < NDEV; d++)
            if (devs[d].req >= 0 && subscribed(d, nil) && (best < 0 || devs[d].wantedAt > devs[best].wantedAt)) best = d;
        if (best < 0) return;
        Dev *v = &devs[best];
        int err = devStart(best, v->req, v->reqMax, v->reqMin);
        if (!err) {
            tell(best, "resumed");
            return;
        }
        NSLog(@"%s 恢复开流失败 %d，撤销订阅", v->name, err);
        tell(best, "stopped");
        for (Client *e in clients) [e->started removeIndex:best];
    }
}

// 别的客户端是否按另一种格式订阅着设备 d
static BOOL otherFormat(int d, int fi, Client *cl)
{
    return devs[d].req >= 0 && devs[d].req != fi && subscribed(d, cl);
}

static BOOL busyNow(void)
{
    for (int d = 0; d < NDEV; d++)
        if (devs[d].active >= 0) return YES;
    for (Client *e in clients)
        if (e->started.count) return YES;
    return NO;
}

static void updateInUse(void)
{
    int on = 0;
    for (int d = 0; d < NDEV; d++) on |= devs[d].active >= 0;
    if (on == inuseNow) return;
    inuseNow = on;
    if (inuseToken != NOTIFY_TOKEN_INVALID) notify_set_state(inuseToken, (uint64_t)on);
    notify_post(INUSE_NOTE);
    notify_post(on ? ON_NOTE : OFF_NOTE);
    NSLog(@"摄像头%@", on ? @"开始使用" : @"停止使用");
}

// 可以空闲退出：没有开流、没有订阅，也没有任何客户端连接（连接断开时 handle() 收到错误会把它移出 clients）
static BOOL idleNow(void)
{
    return !busyNow() && clients.count == 0;
}

// 每次状态变化后调用：同步"使用中"通知，空闲时重新开始 IDLE_EXIT 倒计时（有活动就推迟），忙或有连接时停表
static void settle(void)
{
    updateInUse();
    dispatch_time_t at = idleNow() ? dispatch_time(DISPATCH_TIME_NOW, IDLE_EXIT * NSEC_PER_SEC) : DISPATCH_TIME_FOREVER;
    dispatch_source_set_timer(idleTimer, at, DISPATCH_TIME_FOREVER, NSEC_PER_SEC);
}

static void idleExit(void)
{
    if (!idleNow()) return;             // 定时器触发与新连接、新请求赛跑：再确认一次
    NSLog(@"空闲 %d 秒，退出（launchd 按需再拉起）", IDLE_EXIT);
    for (int d = 0; d < NDEV; d++)
        if (devs[d].active >= 0) devHalt(d);
    updateInUse();
    exit(0);                            // ISP 的 user client 随进程关闭
}

static xpc_object_t listReply(void)
{
    xpc_object_t arr = xpc_array_create(0, 0);
    for (int d = 0; d < NDEV; d++) {
        xpc_object_t e = xpc_dictionary_create(0, 0, 0), fa = xpc_array_create(0, 0);
        xpc_dictionary_set_string(e, "uid", devs[d].uid);
        xpc_dictionary_set_string(e, "name", devs[d].name);
        xpc_dictionary_set_bool(e, "back", devs[d].back != 0);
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

static int opStart(xpc_connection_t c, Client *cl, int d, xpc_object_t m)
{
    int fi = (int)xpc_dictionary_get_int64(m, "fmt");
    if (fi < 0 || fi >= devs[d].nfmts) return -1;
    audit_token_t tok;
    xpc_connection_get_audit_token(c, &tok);
    if (!euidAllowed(tok)) return ERR_DENIED;
    if (otherFormat(d, fi, cl)) {
        NSLog(@"%s 正被别的客户端按格式 %d 使用，拒绝改成 %d", devs[d].name, devs[d].req, fi);
        return ERR_BUSY;
    }
    double mx = xpc_dictionary_get_double(m, "max"), mn = xpc_dictionary_get_double(m, "min");
    sanitizeRate(&devs[d].fmts[fi], &mx, &mn);
    int err = devStart(d, fi, mx, mn);
    if (!err) [cl->started addIndex:d];
    else reconcile();                   // 起流失败前可能已停掉别的摄像头（或这颗的旧格式）：恢复它们
    return err;
}

static void handle(xpc_connection_t c, xpc_object_t m)
{
    Client *cl = clientOf(c);
    if (xpc_get_type(m) == XPC_TYPE_ERROR) {
        if (cl) {
            [clients removeObjectIdenticalTo:cl];
            [cl->started enumerateIndexesUsingBlock:^(NSUInteger d, BOOL *stop) { devStopIfIdle((int)d); }];
            reconcile();
        }
        settle();
        return;
    }
    if (!cl || xpc_get_type(m) != XPC_TYPE_DICTIONARY) return;
    const char *op = xpc_dictionary_get_string(m, "op");
    xpc_object_t r = xpc_dictionary_create_reply(m);
    int d = (int)xpc_dictionary_get_int64(m, "dev");
    BOOL dev = d >= 0 && d < NDEV;
    if (!op || !r) return;
    if (!strcmp(op, "list"))
        xpc_dictionary_set_value(r, "devices", listReply());
    else if (dev && !strcmp(op, "start"))
        xpc_dictionary_set_int64(r, "err", opStart(c, cl, d, m));
    else if (dev && !strcmp(op, "rate")) {
        // 只有订阅者能改帧率（帧率是整颗摄像头共用的，最后一次请求生效）
        if ([cl->started containsIndex:d] && devs[d].active >= 0 && devs[d].req >= 0) {
            double mx = xpc_dictionary_get_double(m, "max"), mn = xpc_dictionary_get_double(m, "min");
            sanitizeRate(&devs[d].fmts[devs[d].req], &mx, &mn);
            devRate(d, mx, mn);
            remember(d, devs[d].req, mx, mn);
        }
        xpc_dictionary_set_int64(r, "err", 0);
    } else if (dev && !strcmp(op, "stop")) {
        [cl->started removeIndex:d];
        devStopIfIdle(d);
        reconcile();
        xpc_dictionary_set_int64(r, "err", 0);
    }
    xpc_connection_send_message(c, r);
    settle();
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
        loadPrefs();
        setR(dtRotation(), "DT /chosen display-rotation");
        int rotationToken = NOTIFY_TOKEN_INVALID;
        if (notify_register_dispatch(ROTATION_NOTE, &rotationToken, q, ^(int t) { readRotation(t); }) == NOTIFY_STATUS_OK)
            dispatch_async(q, ^{ readRotation(rotationToken); });    // 代理已发布过的角度
        else
            NSLog(@"注册 %s 失败，方向固定为 R=%d", ROTATION_NOTE, uiR);
        if (notify_register_check(INUSE_NOTE, &inuseToken) != NOTIFY_STATUS_OK) inuseToken = NOTIFY_TOKEN_INVALID;
        idleTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, q);
        dispatch_source_set_event_handler(idleTimer, ^{ idleExit(); });
        dispatch_source_set_timer(idleTimer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, NSEC_PER_SEC);
        dispatch_resume(idleTimer);
        dispatch_async(q, ^{ settle(); });  // 清掉上次异常退出可能留下的"使用中"状态，开始空闲倒计时

        xpc_connection_t l = xpc_connection_create_mach_service(SERVICE, q, XPC_CONNECTION_MACH_SERVICE_LISTENER);
        xpc_connection_set_event_handler(l, ^(xpc_object_t c) {
            if (xpc_get_type(c) != XPC_TYPE_CONNECTION) return;
            if (!peerAllowed(c)) {          // 收到的连接处于挂起状态：先给空处理器并恢复，再取消
                xpc_connection_set_event_handler(c, ^(xpc_object_t m) {});
                xpc_connection_resume(c);
                xpc_connection_cancel(c);
                return;
            }
            Client *cl = [Client new];
            cl->conn = c;
            cl->started = [NSMutableIndexSet indexSet];
            [clients addObject:cl];
            xpc_connection_set_target_queue(c, q);
            xpc_connection_set_event_handler(c, ^(xpc_object_t m) { handle(c, m); });
            xpc_connection_resume(c);
            settle();                       // 有新连接：停掉空闲倒计时，直到所有连接都断开
        });
        xpc_connection_resume(l);
        NSLog(@"appleh6camerad 已启动（R=%d）", uiR);
        dispatch_main();
    }
    return 0;
}
