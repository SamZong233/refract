// AppleH6CameraInterface.plugin：DAL 插件，设备与帧来自 appleh6camerad（XPC，帧为 IOSurface；协议见 appleh6camerad.m）
// 线程：XPC 事件在 q 上（frame/paused/resumed/stopped）；同步 XPC 调用不能在 q 上发，重连后的重新开流、
// 初始化时守护进程不可达的延迟加载、向 CMIO 报"停止运行"都在 ctl 上做（CMIO 的属性通知可能回调本插件，
// 不能占着 q）。CMIO 自己的调用在它的线程上。
// 守护进程只在没有任何连接、开流、订阅满 30 秒后才空闲退出（本插件连着就不退），崩溃会被 launchd 重启：
// 连接收到 XPC_ERROR_CONNECTION_INTERRUPTED 后，下一条消息自动拉起新实例；这里把正在运行的流重新开起来。
// 同步调用都带超时（CALL_TIMEOUT），守护进程卡住时 App 等到超时就当失败处理，不会永远卡在 CMIO 调用里。
// 每一帧都要回执（空回复），守护进程据此限流。
#include <CoreMediaIO/CMIOHardwarePlugIn.h>
#include <CoreMediaIO/CMIOSampleBuffer.h>
#include <CoreMedia/CoreMedia.h>
#include <CoreVideo/CoreVideo.h>
#include <IOSurface/IOSurface.h>
#include <mach/mach_time.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <os/lock.h>
#include <os/log.h>
#include <xpc/xpc.h>

#define SERVICE "com.apple.appleh13camerad"
#define MAXDEV 4
#define MAXFMT 32
#define DEFAULT_MAX_PIXELS (1920 * 1080)    // 默认格式不超过 1080p：ISP 的第一个格式可能是 800 万像素，转 180° 太费 CPU
#define LOAD_RETRIES 8                      // 初始化时守护进程不可达：1、2、4…秒后重试，最多这么多次
#define RELOAD_ROUNDS 3                     // 重试放弃后，守护进程换实例时最多再来这么多轮
#define CALL_TIMEOUT 10                     // 秒：同步调用等回复的上限。冷启动时第一条消息要等 launchd 拉起守护进程、
                                            // 建 H6ISP 设备，开流还要给 ISP 上电，留得比 5 秒宽

typedef struct {
    char uid[64], name[64];
    int remote;                 // 守护进程那边的设备号（跳过无效设备后与本地下标不一定相同）
    int back;                   // 后置（守护进程 list 回复的 back）：Location 报外接设备而不是屏幕上的摄像头
    int nfmts, active, running;
    double minfps[MAXFMT], maxfps[MAXFMT];
    double rate, minRate;       // 当前帧率与允许的最低帧率（暗光降帧下限）
    CMVideoFormatDescriptionRef fmts[MAXFMT];
    CMIOObjectID devID, streamID;
    CMSimpleQueueRef queue;
    CMIODeviceStreamQueueAlteredProc altered;
    void *alteredRef;
    CFTypeRef clock;
    UInt64 seq;
    int discontinuity;
} Dev;

static CMIOHardwarePlugInInterface vt;
static CMIOHardwarePlugInInterface *vtp = &vt;
static ULONG refs;
static CMIOObjectID pluginID;
static CMIOHardwarePlugInRef plugIn;        // 本插件（CMIOObjectPropertiesChanged、延迟发布设备用）
static Dev devs[MAXDEV];
static int ndev;                            // 只在设备完全填好后增加（__atomic 发布）
static xpc_connection_t conn;               // 由 lk 保护；连接失效（INVALID）后置空，下次调用重建
static os_unfair_lock lk = OS_UNFAIR_LOCK_INIT;
static dispatch_queue_t q, ctl;
static int loadTries;
static os_log_t logger;
#define LOG(...) os_log(logger, __VA_ARGS__)

static int devCount(void) { return __atomic_load_n(&ndev, __ATOMIC_ACQUIRE); }

static Dev *devFor(CMIOObjectID obj, int *isStream)
{
    int n = devCount();
    for (int i = 0; i < n; i++) {
        if (devs[i].devID == obj) { *isStream = 0; return &devs[i]; }
        if (devs[i].streamID == obj) { *isStream = 1; return &devs[i]; }
    }
    return 0;
}

static Dev *devByRemote(xpc_object_t m)
{
    int64_t r = xpc_dictionary_get_int64(m, "dev");
    int n = devCount();
    for (int i = 0; i < n; i++)
        if (devs[i].remote == r) return &devs[i];
    return 0;
}

static void runningChanged(CMIOHardwarePlugInRef self, Dev *v)
{
    CMIOObjectPropertyAddress a[2] = {
        {kCMIODevicePropertyDeviceIsRunning, kCMIOObjectPropertyScopeGlobal, kCMIOObjectPropertyElementMaster},
        {kCMIODevicePropertyDeviceIsRunningSomewhere, kCMIOObjectPropertyScopeGlobal, kCMIOObjectPropertyElementMaster}};
    CMIOObjectPropertiesChanged(self, v->devID, 2, a);
}

// 守护进程那边这条流已经没了（恢复失败、重连后起不来）：标成停止并通知 CMIO。在 ctl 上调
static void markStopped(Dev *v)
{
    __block int was = 0;
    dispatch_sync(q, ^{ was = v->running; v->running = 0; });
    if (was) {
        LOG("%{public}s 守护进程端已停流", v->name);
        runningChanged(plugIn, v);
    }
}

static void frame(xpc_object_t m)
{
    Dev *v = devByRemote(m);
    xpc_object_t so = xpc_dictionary_get_value(m, "surf");
    if (!v || !so) return;
    if (!v->running || !v->queue || !(v->rate > 0)) return;
    IOSurfaceRef surf = IOSurfaceLookupFromXPCObject(so);
    if (!surf) return;
    CVPixelBufferRef pb = 0;
    CVPixelBufferCreateWithIOSurface(0, surf, 0, &pb);
    CFRelease(surf);
    if (!pb) return;
    UInt64 host = xpc_dictionary_get_uint64(m, "host");
    if (host == 0) host = mach_absolute_time();
    CMSampleTimingInfo t = {CMTimeMakeWithSeconds(1 / v->rate, 1000000), CMClockMakeHostTimeFromSystemUnits(host), kCMTimeInvalid};
    CMIOStreamClockPostTimingEvent(t.presentationTimeStamp, host, true, v->clock);
    CMVideoFormatDescriptionRef fd = 0;
    CMVideoFormatDescriptionCreateForImageBuffer(0, pb, &fd);
    CMSampleBufferRef sb = 0;
    v->seq = CMIOGetNextSequenceNumber(v->seq);
    CMIOSampleBufferCreateForImageBuffer(0, pb, fd, &t, v->seq,
                                         v->discontinuity ? kCMIOSampleBufferDiscontinuityFlag_UnknownDiscontinuity
                                                          : kCMIOSampleBufferNoDiscontinuities, &sb);
    v->discontinuity = 0;
    CFRelease(pb);
    if (fd) CFRelease(fd);
    if (!sb) return;
    if (CMSimpleQueueGetCount(v->queue) < CMSimpleQueueGetCapacity(v->queue) && !CMSimpleQueueEnqueue(v->queue, sb)) {
        if (v->altered) v->altered(v->streamID, sb, v->alteredRef);
    } else {
        CFRelease(sb);
    }
}

static void reconnected(int interrupted);

// q 上：守护进程推来的消息
static void message(xpc_connection_t c, xpc_object_t m)
{
    const char *op = xpc_dictionary_get_string(m, "op");
    if (op && !strcmp(op, "frame")) {
        frame(m);
    } else if (op && (!strcmp(op, "paused") || !strcmp(op, "resumed"))) {
        // 被另一颗摄像头抢占（订阅保留，帧暂停）/ 恢复：恢复后的第一帧标不连续
        Dev *v = devByRemote(m);
        if (v) {
            v->discontinuity = 1;
            LOG("%{public}s %{public}s", v->name, !strcmp(op, "paused") ? "被另一颗摄像头抢占，暂停" : "恢复");
        }
    } else if (op && !strcmp(op, "stopped")) {
        Dev *v = devByRemote(m);
        if (v) dispatch_async(ctl, ^{ markStopped(v); });
    }
    xpc_object_t r = xpc_dictionary_create_reply(m);   // 帧要回执（守护进程据此限流）；不要回执的推送这里是 NULL
    if (r) {
        xpc_connection_send_message(c, r);
        xpc_release(r);
    }
}

static xpc_connection_t makeConn(void)
{
    xpc_connection_t c = xpc_connection_create_mach_service(SERVICE, q, 0);
    xpc_connection_set_event_handler(c, ^(xpc_object_t m) {
        if (xpc_get_type(m) == XPC_TYPE_DICTIONARY) {
            message(c, m);
        } else if (m == XPC_ERROR_CONNECTION_INTERRUPTED) {
            // 守护进程退出了（空闲退出或崩溃）：连接仍可用，下一条消息会拉起新实例
            dispatch_async(ctl, ^{ reconnected(1); });
        } else if (m == XPC_ERROR_CONNECTION_INVALID) {
            // 连接作废（服务查不到、被对端拒绝等）：丢掉，下次调用重建
            os_unfair_lock_lock(&lk);
            int mine = conn == c;
            if (mine) conn = 0;
            os_unfair_lock_unlock(&lk);
            if (mine) xpc_release(c);
            dispatch_async(ctl, ^{ reconnected(0); });
        }
    });
    xpc_connection_resume(c);
    return c;
}

// 一次带超时的请求：调用方与回复处理器各持一份引用，后放手的那个释放（超时后回复才到也安全）
typedef struct {
    dispatch_semaphore_t done;
    xpc_object_t reply;         // 已 retain；交给调用方后置空
    int refs;
} Pending;

static void pendingRelease(Pending *p)
{
    if (__atomic_sub_fetch(&p->refs, 1, __ATOMIC_ACQ_REL)) return;
    if (p->reply) xpc_release(p->reply);
    dispatch_release(p->done);
    free(p);
}

// 发出请求，最多等 CALL_TIMEOUT 秒。返回回复（字典或 XPC 错误对象，调用方释放）；超时返回 NULL。
// 回复在全局队列上收，不占 q / ctl：调用方可能就在 ctl 上等
static xpc_object_t sendWithTimeout(xpc_connection_t c, xpc_object_t m)
{
    Pending *p = calloc(1, sizeof *p);
    if (!p) return 0;
    p->done = dispatch_semaphore_create(0);
    p->refs = 2;
    xpc_connection_send_message_with_reply(c, m, dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0),
                                           ^(xpc_object_t r) {
        p->reply = xpc_retain(r);
        dispatch_semaphore_signal(p->done);
        pendingRelease(p);
    });
    xpc_object_t r = 0;
    if (!dispatch_semaphore_wait(p->done, dispatch_time(DISPATCH_TIME_NOW, (int64_t)CALL_TIMEOUT * NSEC_PER_SEC))) {
        r = p->reply;
        p->reply = 0;
    } else {
        const char *op = xpc_dictionary_get_string(m, "op");
        LOG("appleh6camerad %d 秒没回复（op=%{public}s），按失败处理", CALL_TIMEOUT, op ? op : "?");
    }
    pendingRelease(p);
    return r;
}

// 同步调用（带超时）。不能在 q 上调。守护进程恰好在退出（INTERRUPTED）时重发一次；超时不重发
static xpc_object_t call(xpc_object_t m)
{
    for (int attempt = 0; attempt < 2; attempt++) {
        os_unfair_lock_lock(&lk);
        if (!conn) conn = makeConn();
        xpc_connection_t c = conn;
        xpc_retain(c);
        os_unfair_lock_unlock(&lk);
        xpc_object_t r = sendWithTimeout(c, m);
        xpc_release(c);
        if (r && xpc_get_type(r) == XPC_TYPE_DICTIONARY) return r;
        if (r) xpc_release(r);
        if (r != XPC_ERROR_CONNECTION_INTERRUPTED) break;
    }
    return 0;
}

static void selectFormat(Dev *v, int i)
{
    v->active = i;
    v->rate = v->maxfps[i] < 30 ? v->maxfps[i] : 30;
    v->minRate = v->rate / 2 > v->minfps[i] ? v->rate / 2 : v->minfps[i];
    if (v->minRate > v->rate) v->minRate = v->rate;
}

// 默认格式：不超过 1080p 的里面像素最多的；同像素数取最高帧率不低于 30 的里最低的（避开高速档）；都超过 1080p 时取第一个
static int defaultFormat(Dev *v)
{
    int best = -1;
    for (int i = 0; i < v->nfmts; i++) {
        CMVideoDimensions d = CMVideoFormatDescriptionGetDimensions(v->fmts[i]);
        long px = (long)d.width * d.height;
        if (px > DEFAULT_MAX_PIXELS) continue;
        if (best < 0) { best = i; continue; }
        CMVideoDimensions b = CMVideoFormatDescriptionGetDimensions(v->fmts[best]);
        long bpx = (long)b.width * b.height;
        int ok = v->maxfps[i] >= 30, bok = v->maxfps[best] >= 30;
        if (px > bpx || (px == bpx && (ok > bok || (ok == bok && ok && v->maxfps[i] < v->maxfps[best]))))
            best = i;
    }
    return best < 0 ? 0 : best;
}

static int fmtIndex(Dev *v, CFTypeRef fd)
{
    if (!fd) return -1;
    for (int i = 0; i < v->nfmts; i++)
        if (fd == v->fmts[i]) return i;
    for (int i = 0; i < v->nfmts; i++)
        if (CFEqual(fd, v->fmts[i])) return i;
    return -1;
}

// 帧率属性可带格式描述作 qualifier，查询指定格式；否则为当前格式
static int fmtFor(Dev *v, UInt32 qsize, const void *qdata)
{
    int i = qsize >= sizeof(CFTypeRef) && qdata && *(CFTypeRef *)qdata ? fmtIndex(v, *(CFTypeRef *)qdata) : v->active;
    return i < 0 ? v->active : i;
}

static const double RATES[] = {120, 60, 50, 30, 25, 24, 20, 15, 10, 5};

static int ratesOf(Dev *v, int i, Float64 *out)
{
    int n = 0;
    for (size_t k = 0; k < sizeof(RATES) / sizeof(*RATES); k++)
        if (RATES[k] <= v->maxfps[i] && RATES[k] >= v->minfps[i]) {
            if (out) out[n] = RATES[k];
            n++;
        }
    return n;
}

// 从守护进程取设备，填进 devs[ndev..]（不发布）。无效的格式（尺寸/帧率不对、建不了格式描述）跳过，
// 一个格式都没有的设备整个跳过。返回填好的设备数
static int loadDevices(void)
{
    int n = devCount();
    xpc_object_t m = xpc_dictionary_create(0, 0, 0);
    xpc_dictionary_set_string(m, "op", "list");
    xpc_object_t r = call(m);
    xpc_release(m);
    xpc_object_t arr = r ? xpc_dictionary_get_value(r, "devices") : 0;
    if (arr && xpc_get_type(arr) != XPC_TYPE_ARRAY) arr = 0;
    for (size_t i = 0; arr && i < xpc_array_get_count(arr) && n < MAXDEV; i++) {
        xpc_object_t e = xpc_array_get_value(arr, i);
        if (xpc_get_type(e) != XPC_TYPE_DICTIONARY) continue;
        xpc_object_t fa = xpc_dictionary_get_value(e, "formats");
        const char *uid = xpc_dictionary_get_string(e, "uid"), *name = xpc_dictionary_get_string(e, "name");
        if (!uid || !name || !fa || xpc_get_type(fa) != XPC_TYPE_ARRAY) continue;
        Dev *v = &devs[n];
        memset(v, 0, sizeof *v);
        v->remote = (int)i;
        v->back = xpc_dictionary_get_bool(e, "back");     // 旧守护进程没有这个键：false，按前置报
        strlcpy(v->uid, uid, sizeof(v->uid));
        strlcpy(v->name, name, sizeof(v->name));
        for (size_t j = 0; j < xpc_array_get_count(fa) && v->nfmts < MAXFMT; j++) {
            xpc_object_t f = xpc_array_get_value(fa, j);
            if (xpc_get_type(f) != XPC_TYPE_DICTIONARY) continue;
            int64_t w = xpc_dictionary_get_int64(f, "w"), h = xpc_dictionary_get_int64(f, "h");
            double mn = xpc_dictionary_get_double(f, "minfps"), mx = xpc_dictionary_get_double(f, "maxfps");
            if (w <= 0 || h <= 0 || w > 16384 || h > 16384 || !isfinite(mx) || mx <= 0) continue;
            if (!isfinite(mn) || mn <= 0 || mn > mx) mn = mx;
            // 同分辨率可能有不同帧率档（如 720p 30/120），带上最高帧率让格式描述互不相等
            CFNumberRef num = CFNumberCreate(0, kCFNumberDoubleType, &mx);
            CFDictionaryRef ext = CFDictionaryCreate(0, (const void **)&(CFStringRef){CFSTR("AppleH6MaxFrameRate")},
                                                     (const void **)&num, 1, &kCFTypeDictionaryKeyCallBacks,
                                                     &kCFTypeDictionaryValueCallBacks);
            CMVideoFormatDescriptionRef fd = 0;
            OSStatus st = CMVideoFormatDescriptionCreate(0, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
                                                         (int32_t)w, (int32_t)h, ext, &fd);
            if (ext) CFRelease(ext);
            CFRelease(num);
            if (st || !fd) {
                if (fd) CFRelease(fd);
                continue;
            }
            int k = v->nfmts++;
            v->fmts[k] = fd;
            v->minfps[k] = mn;
            v->maxfps[k] = mx;
        }
        if (!v->nfmts) {
            LOG("%{public}s 没有可用格式，跳过", name);
            continue;
        }
        selectFormat(v, defaultFormat(v));
        n++;
    }
    if (r) xpc_release(r);
    return n;
}

// 加载设备并发布给 CMIO。InitializeWithObjectID 里先同步试一次；守护进程不可达时在 ctl 上按退避重试
static void loadAndPublish(void)
{
    int first = devCount();
    if (first) return;
    int n = loadDevices();
    if (n == first) {
        if (++loadTries <= LOAD_RETRIES)
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1 << (loadTries - 1)) * NSEC_PER_SEC), ctl,
                           ^{ loadAndPublish(); });
        else
            LOG("守护进程一直不可达，放弃加载摄像头（下次重连时再试）");
        return;
    }
    for (int i = first; i < n; i++) {
        Dev *v = &devs[i];
        CMIOObjectCreate(plugIn, kCMIOObjectSystemObject, kCMIODeviceClassID, &v->devID);
        CMIOObjectCreate(plugIn, v->devID, kCMIOStreamClassID, &v->streamID);
        CMIOStreamClockCreate(0, CFSTR("AppleH6CameraClock"), v, CMTimeMake(1, 10), 100, 10, &v->clock);
    }
    __atomic_store_n(&ndev, n, __ATOMIC_RELEASE);
    for (int i = first; i < n; i++) {
        CMIOObjectsPublishedAndDied(plugIn, kCMIOObjectSystemObject, 1, &devs[i].devID, 0, 0);
        CMIOObjectsPublishedAndDied(plugIn, devs[i].devID, 1, &devs[i].streamID, 0, 0);
    }
    LOG("发布 %d 个摄像头", n - first);
}

static OSStatus devCall(Dev *v, const char *op)
{
    xpc_object_t m = xpc_dictionary_create(0, 0, 0);
    xpc_dictionary_set_string(m, "op", op);
    xpc_dictionary_set_int64(m, "dev", v->remote);
    xpc_dictionary_set_int64(m, "fmt", v->active);
    xpc_dictionary_set_double(m, "max", v->rate);
    xpc_dictionary_set_double(m, "min", v->minRate);
    xpc_object_t r = call(m);
    xpc_release(m);
    OSStatus err = r ? (OSStatus)xpc_dictionary_get_int64(r, "err") : kCMIOHardwareNotRunningError;
    if (r) xpc_release(r);
    return err;
}

// ctl 上：守护进程换了实例（interrupted）或连接作废。正在运行的流重新开流，开不起来就报停止。
// 还没加载到设备、且上一轮重试已放弃时，守护进程换了实例就再来一轮（最多 RELOAD_ROUNDS 轮，
// 守护进程一启动就崩时不会无休止地拉起它）；重试进行中、或只是连接作废时不动
static void reconnected(int interrupted)
{
    static int rounds;
    if (!devCount()) {
        if (interrupted && loadTries > LOAD_RETRIES && ++rounds <= RELOAD_ROUNDS) {
            loadTries = 0;
            loadAndPublish();
        }
        return;
    }
    int n = devCount();
    for (int i = 0; i < n; i++) {
        Dev *v = &devs[i];
        if (!v->running) continue;
        OSStatus err = devCall(v, "start");
        LOG("%{public}s 守护进程重连后重新开流：%d", v->name, (int)err);
        if (err) markStopped(v);
        else dispatch_sync(q, ^{ v->discontinuity = 1; });
    }
}

// ---- IUnknown ----
static HRESULT QueryInterface(void *self, REFIID iid, LPVOID *out)
{
    CFUUIDRef u = CFUUIDCreateFromUUIDBytes(0, iid);
    int ok = CFEqual(u, kCMIOHardwarePlugInInterfaceID) || CFEqual(u, IUnknownUUID);
    CFRelease(u);
    if (!ok) { *out = 0; return E_NOINTERFACE; }
    refs++;
    *out = &vtp;
    return S_OK;
}
static ULONG AddRef(void *self) { return ++refs; }
static ULONG Release(void *self) { return refs ? --refs : 0; }

// ---- 初始化 ----
static OSStatus Initialize(CMIOHardwarePlugInRef self) { return kCMIOHardwareIllegalOperationError; }

static OSStatus InitializeWithObjectID(CMIOHardwarePlugInRef self, CMIOObjectID obj)
{
    pluginID = obj;
    plugIn = self;
    logger = os_log_create("com.apple.cmio.DAL.AppleH6CameraInterface", "plugin");
    q = dispatch_queue_create("AppleH6CameraInterface", 0);
    ctl = dispatch_queue_create("AppleH6CameraInterface.ctl", 0);
    // 在调用线程上加载并发布（同原来，CMIO 的对象在初始化调用里建好）；守护进程不可达时 ctl 上按退避重试。
    // 这时 ctl 上还没有任何任务，reconnected 只在重试放弃后才调 loadAndPublish，不会与这里并发
    loadAndPublish();
    return 0;
}

static OSStatus Teardown(CMIOHardwarePlugInRef self) { return 0; }
static void ObjectShow(CMIOHardwarePlugInRef self, CMIOObjectID obj) {}

// ---- 属性 ----
typedef enum { T_NONE, T_U32, T_F64, T_STR, T_CF, T_ID, T_PID, T_IDS, T_F64S, T_RANGES } PT;

static PT propType(CMIOObjectID obj, const CMIOObjectPropertyAddress *a, Dev **out, int *isStream)
{
    *out = 0;
    if (obj == pluginID) return a->mSelector == kCMIOObjectPropertyManufacturer ? T_STR : T_NONE;
    Dev *v = devFor(obj, isStream);
    *out = v;
    if (!v) return T_NONE;
    if (!*isStream) switch (a->mSelector) {
        case kCMIOObjectPropertyName: case kCMIOObjectPropertyManufacturer:
        case kCMIODevicePropertyDeviceUID: case kCMIODevicePropertyModelUID: return T_STR;
        case kCMIODevicePropertyPlugIn: return T_ID;
        case kCMIODevicePropertyTransportType: case kCMIODevicePropertyDeviceIsAlive:
        case kCMIODevicePropertyDeviceHasChanged: case kCMIODevicePropertyDeviceIsRunning:
        case kCMIODevicePropertyDeviceIsRunningSomewhere: case kCMIODevicePropertyDeviceCanBeDefaultDevice:
        case kCMIODevicePropertyLatency: case kCMIODevicePropertyExcludeNonDALAccess:
        case kCMIODevicePropertyLocation: return T_U32;
        case kCMIODevicePropertyHogMode: case kCMIODevicePropertyDeviceMaster: return T_PID;
        case kCMIODevicePropertyStreams: case kCMIOObjectPropertyOwnedObjects: return T_IDS;
        default: return T_NONE;
    }
    switch (a->mSelector) {
        case kCMIOObjectPropertyName: return T_STR;
        case kCMIOStreamPropertyDirection: case kCMIOStreamPropertyTerminalType:
        case kCMIOStreamPropertyStartingChannel: case kCMIOStreamPropertyLatency:
        case kCMIOStreamPropertyNoDataTimeoutInMSec: case kCMIOStreamPropertyDeviceSyncTimeoutInMSec:
        case kCMIOStreamPropertyNoDataEventCount: case kCMIOStreamPropertyEndOfData: return T_U32;
        case kCMIOStreamPropertyFormatDescriptions: case kCMIOStreamPropertyFormatDescription:
        case kCMIOStreamPropertyClock: return T_CF;
        case kCMIOStreamPropertyFrameRate: case kCMIOStreamPropertyMinimumFrameRate: return T_F64;
        case kCMIOStreamPropertyFrameRates: return T_F64S;
        case kCMIOStreamPropertyFrameRateRanges: return T_RANGES;
        default: return T_NONE;
    }
}

static UInt32 typeSize(PT t, CMIOObjectID obj, const CMIOObjectPropertyAddress *a, Dev *v, UInt32 qsize, const void *qdata)
{
    switch (t) {
        case T_U32: case T_ID: return 4;
        case T_PID: return sizeof(pid_t);
        case T_F64: return 8;
        case T_F64S: return 8 * ratesOf(v, fmtFor(v, qsize, qdata), 0);
        case T_STR: case T_CF: return sizeof(CFTypeRef);
        case T_RANGES: return sizeof(AudioValueRange);
        case T_IDS: return a->mSelector == kCMIODevicePropertyStreams && a->mScope == kCMIODevicePropertyScopeOutput ? 0 : 4;
        default: return 0;
    }
}

static Boolean ObjectHasProperty(CMIOHardwarePlugInRef self, CMIOObjectID obj, const CMIOObjectPropertyAddress *a)
{
    Dev *v; int s;
    return propType(obj, a, &v, &s) != T_NONE;
}

static OSStatus ObjectIsPropertySettable(CMIOHardwarePlugInRef self, CMIOObjectID obj,
                                         const CMIOObjectPropertyAddress *a, Boolean *settable)
{
    Dev *v; int s;
    if (propType(obj, a, &v, &s) == T_NONE) return kCMIOHardwareUnknownPropertyError;
    *settable = a->mSelector == kCMIOStreamPropertyFormatDescription || a->mSelector == kCMIOStreamPropertyFrameRate
             || a->mSelector == kCMIOStreamPropertyMinimumFrameRate
             || a->mSelector == kCMIODevicePropertyExcludeNonDALAccess || a->mSelector == kCMIODevicePropertyDeviceMaster;
    return 0;
}

static OSStatus ObjectGetPropertyDataSize(CMIOHardwarePlugInRef self, CMIOObjectID obj, const CMIOObjectPropertyAddress *a,
                                          UInt32 qsize, const void *qdata, UInt32 *size)
{
    Dev *v = 0; int s;
    PT t = propType(obj, a, &v, &s);
    if (t == T_NONE) return kCMIOHardwareUnknownPropertyError;
    *size = typeSize(t, obj, a, v, qsize, qdata);
    return 0;
}

static OSStatus ObjectGetPropertyData(CMIOHardwarePlugInRef self, CMIOObjectID obj, const CMIOObjectPropertyAddress *a,
                                      UInt32 qsize, const void *qdata, UInt32 dsize, UInt32 *used, void *out)
{
    Dev *v = 0; int s;
    PT t = propType(obj, a, &v, &s);
    if (t == T_NONE) return kCMIOHardwareUnknownPropertyError;
    UInt32 need = typeSize(t, obj, a, v, qsize, qdata);
    if (dsize < need) return kCMIOHardwareBadPropertySizeError;
    *used = need;
    UInt32 u = 0;
    switch (a->mSelector) {
        case kCMIOObjectPropertyManufacturer:
            *(CFStringRef *)out = CFSTR("Apple Inc.");
            return 0;
        case kCMIOObjectPropertyName:
            *(CFStringRef *)out = CFStringCreateWithCString(0, v->name, kCFStringEncodingUTF8);
            return 0;
        case kCMIODevicePropertyDeviceUID:
            *(CFStringRef *)out = CFStringCreateWithCString(0, v->uid, kCFStringEncodingUTF8);
            return 0;
        case kCMIODevicePropertyModelUID:
            *(CFStringRef *)out = CFStringCreateWithCString(0, v->name, kCFStringEncodingUTF8);
            return 0;
        case kCMIODevicePropertyPlugIn: *(CMIOObjectID *)out = pluginID; return 0;
        case kCMIODevicePropertyHogMode: case kCMIODevicePropertyDeviceMaster: *(pid_t *)out = -1; return 0;
        case kCMIODevicePropertyStreams: case kCMIOObjectPropertyOwnedObjects:
            if (need) *(CMIOObjectID *)out = v->streamID;
            return 0;
        case kCMIOStreamPropertyFormatDescriptions: {
            CFArrayRef arr = CFArrayCreate(0, (const void **)v->fmts, v->nfmts, &kCFTypeArrayCallBacks);
            *(CFArrayRef *)out = arr;
            return 0;
        }
        case kCMIOStreamPropertyFormatDescription:
            *(CFTypeRef *)out = CFRetain(v->fmts[v->active]);
            return 0;
        case kCMIOStreamPropertyClock:
            *(CFTypeRef *)out = CFRetain(v->clock);
            return 0;
        case kCMIOStreamPropertyFrameRate: *(Float64 *)out = v->rate; return 0;
        case kCMIOStreamPropertyMinimumFrameRate: *(Float64 *)out = v->minRate; return 0;
        case kCMIOStreamPropertyFrameRates: ratesOf(v, fmtFor(v, qsize, qdata), out); return 0;
        case kCMIOStreamPropertyFrameRateRanges: {
            int i = fmtFor(v, qsize, qdata);
            AudioValueRange r = {v->minfps[i], v->maxfps[i]};
            *(AudioValueRange *)out = r;
            return 0;
        }
        case kCMIODevicePropertyTransportType: u = 'bltn'; break;
        case kCMIODevicePropertyDeviceIsAlive: case kCMIODevicePropertyDeviceCanBeDefaultDevice: u = 1; break;
        case kCMIODevicePropertyDeviceIsRunning: case kCMIODevicePropertyDeviceIsRunningSomewhere: u = v->running; break;
        // 前置装在屏幕边框上：BuiltInDisplay（Mac 内建 FaceTime 摄像头也报这个）。后置不在屏幕上，报 ExternalDevice。
        // 公开的 CMIO 属性里没有"后置"，AVCaptureDevice.position 最多从 Front 变成 Unspecified，不会是 Back；
        // 预览镜像仍由 App 决定（Photo Booth 总是镜像预览），这里只保证不把后置谎报成屏幕上的摄像头
        case kCMIODevicePropertyLocation:
            u = v->back ? kCMIODevicePropertyLocationExternalDevice : kCMIODevicePropertyLocationBuiltInDisplay;
            break;
        case kCMIOStreamPropertyDirection: u = 1; break;
        case kCMIOStreamPropertyStartingChannel: u = 1; break;
        default: break;
    }
    *(UInt32 *)out = u;
    return 0;
}

static OSStatus ObjectSetPropertyData(CMIOHardwarePlugInRef self, CMIOObjectID obj, const CMIOObjectPropertyAddress *a,
                                      UInt32 qsize, const void *qdata, UInt32 dsize, const void *data)
{
    Dev *v = 0; int s;
    if (propType(obj, a, &v, &s) == T_NONE) return kCMIOHardwareUnknownPropertyError;
    if (!v) return kCMIOHardwareIllegalOperationError;      // 插件对象本身没有可设的属性
    CMIOObjectPropertyAddress c[3] = {
        {kCMIOStreamPropertyFormatDescription, kCMIOObjectPropertyScopeGlobal, kCMIOObjectPropertyElementMaster},
        {kCMIOStreamPropertyFrameRate, kCMIOObjectPropertyScopeGlobal, kCMIOObjectPropertyElementMaster},
        {kCMIOStreamPropertyMinimumFrameRate, kCMIOObjectPropertyScopeGlobal, kCMIOObjectPropertyElementMaster}};
    int f = v->active;
    if (a->mSelector == kCMIOStreamPropertyFormatDescription) {
        if (!data || dsize < sizeof(CFTypeRef)) return kCMIOHardwareBadPropertySizeError;
        int i = fmtIndex(v, *(const CFTypeRef *)data);
        if (i < 0) return kCMIOHardwareIllegalOperationError;
        if (i == v->active) return 0;
        int oldActive = v->active;
        double oldRate = v->rate, oldMin = v->minRate;
        selectFormat(v, i);
        if (v->running) {
            OSStatus err = devCall(v, "start");
            if (err) {                  // 守护进程不接受（如别的 App 正按另一种格式用着）：退回原格式
                v->active = oldActive, v->rate = oldRate, v->minRate = oldMin;
                return err;
            }
        }
        CMIOObjectPropertiesChanged(self, v->streamID, 3, c);
    } else if (a->mSelector == kCMIOStreamPropertyFrameRate) {
        if (!data || dsize < sizeof(Float64)) return kCMIOHardwareBadPropertySizeError;
        Float64 r = *(const Float64 *)data;
        if (!isfinite(r) || r <= 0) return kCMIOHardwareIllegalOperationError;
        v->rate = r > v->maxfps[f] ? v->maxfps[f] : r < v->minfps[f] ? v->minfps[f] : r;
        if (v->minRate > v->rate) v->minRate = v->rate;
        if (v->running) devCall(v, "rate");
        CMIOObjectPropertiesChanged(self, v->streamID, 2, c + 1);
    } else if (a->mSelector == kCMIOStreamPropertyMinimumFrameRate) {
        if (!data || dsize < sizeof(Float64)) return kCMIOHardwareBadPropertySizeError;
        Float64 r = *(const Float64 *)data;
        if (!isfinite(r) || r <= 0) return kCMIOHardwareIllegalOperationError;
        v->minRate = r > v->rate ? v->rate : r < v->minfps[f] ? v->minfps[f] : r;
        if (v->running) devCall(v, "rate");
        CMIOObjectPropertiesChanged(self, v->streamID, 1, c + 2);
    }
    return 0;
}

// ---- 流控制 ----
static OSStatus DeviceStartStream(CMIOHardwarePlugInRef self, CMIODeviceID dev, CMIOStreamID stream)
{
    int s;
    Dev *v = devFor(dev, &s);
    if (!v) return kCMIOHardwareBadObjectError;
    if (v->running) return 0;
    OSStatus err = devCall(v, "start");
    if (err) return err;
    dispatch_sync(q, ^{ v->running = 1; v->discontinuity = 1; });
    runningChanged(self, v);
    return 0;
}

static OSStatus DeviceStopStream(CMIOHardwarePlugInRef self, CMIODeviceID dev, CMIOStreamID stream)
{
    int s;
    Dev *v = devFor(dev, &s);
    if (!v) return kCMIOHardwareBadObjectError;
    if (!v->running) return 0;
    dispatch_sync(q, ^{ v->running = 0; });
    devCall(v, "stop");
    runningChanged(self, v);
    return 0;
}

static OSStatus StreamCopyBufferQueue(CMIOHardwarePlugInRef self, CMIOStreamID stream, CMIODeviceStreamQueueAlteredProc proc,
                                      void *ref, CMSimpleQueueRef *queue)
{
    int s;
    Dev *v = devFor(stream, &s);
    if (!v || !s) return kCMIOHardwareBadObjectError;
    dispatch_sync(q, ^{
        v->altered = proc;
        v->alteredRef = ref;
        if (!v->queue) CMSimpleQueueCreate(0, 30, &v->queue);
    });
    if (!v->queue) return kCMIOHardwareIllegalOperationError;
    *queue = (CMSimpleQueueRef)CFRetain(v->queue);
    return 0;
}

static OSStatus DeviceSuspend(CMIOHardwarePlugInRef self, CMIODeviceID d) { return 0; }
static OSStatus DeviceResume(CMIOHardwarePlugInRef self, CMIODeviceID d) { return 0; }
static OSStatus Unsupported() { return kCMIOHardwareIllegalOperationError; }

static CMIOHardwarePlugInInterface vt = {
    ._reserved = 0,
    .QueryInterface = QueryInterface,
    .AddRef = AddRef,
    .Release = Release,
    .Initialize = Initialize,
    .InitializeWithObjectID = InitializeWithObjectID,
    .Teardown = Teardown,
    .ObjectShow = ObjectShow,
    .ObjectHasProperty = ObjectHasProperty,
    .ObjectIsPropertySettable = ObjectIsPropertySettable,
    .ObjectGetPropertyDataSize = ObjectGetPropertyDataSize,
    .ObjectGetPropertyData = ObjectGetPropertyData,
    .ObjectSetPropertyData = ObjectSetPropertyData,
    .DeviceSuspend = DeviceSuspend,
    .DeviceResume = DeviceResume,
    .DeviceStartStream = DeviceStartStream,
    .DeviceStopStream = DeviceStopStream,
    .DeviceProcessAVCCommand = (void *)Unsupported,
    .DeviceProcessRS422Command = (void *)Unsupported,
    .StreamCopyBufferQueue = StreamCopyBufferQueue,
    .StreamDeckPlay = (void *)Unsupported,
    .StreamDeckStop = (void *)Unsupported,
    .StreamDeckJog = (void *)Unsupported,
    .StreamDeckCueTo = (void *)Unsupported,
};

__attribute__((visibility("default"))) void *AppleH6CameraInterfaceNewPlugIn(CFAllocatorRef alloc, CFUUIDRef type)
{
    if (!CFEqual(type, kCMIOHardwarePlugInTypeID)) return 0;
    refs = 1;
    return &vtp;
}
