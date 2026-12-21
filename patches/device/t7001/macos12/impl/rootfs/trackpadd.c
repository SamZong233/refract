// 第三方触控板 → 虚拟妙控板 2（USB 版，VID 0x5AC PID 0x265），走苹果自己的触控板栈。
// iOS 内核 AppleTopCaseHIDEventDriver 的 "Magic Trackpad 2 (USB) - AppleMultitouchTrackpadHIDEventDriver"
// 匹配 IOHIDInterface（VID 1452、PID 613、GD/Mouse 集合），建 AppleMultitouchDevice；macOS 的 MultitouchHID
// 插件读它出指针、滚动、手势，"触控板"偏好设置靠它的 ApplePreferenceIdentifier 认设备。personality 的
// parser-type 等在 kc/trackpad_personality.py 里改成 macOS 的值。
// 报告与特性应答照抄 VoodooInput（acidanthera/VoodooInput VoodooInputSimulatorDevice）：
//   输入报告 0x02：8 字节鼠标头（[1] 物理键、[7] TouchActive），[8]=0x31 多点触控包，[9..11] 标志+毫秒时间戳，
//   之后每指 9 字节（X/Y 各 13 位有符号、手指类型、状态、长短轴、大小、压力、ID、角度）。
//   AMD 启动时 GET_FEATURE：先 0xDB 批量（[u16 长度含 id][id][数据]...），再逐个 D1/D3/D0/A1/D9/7F。
// 源设备：描述符为 Digitizer/Touch Pad（0x0D/0x05）的触控板，每帧一个输入报告；字节布局不硬编码，
// 收到报告后按元素读值（内核先更新元素值再投递报告）。这块板的 Y 原点在下边。
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/hid/IOHIDDevice.h>
#include <IOKit/hid/IOHIDManager.h>
#include <dispatch/dispatch.h>
#include <mach/mach_time.h>
#include <os/log.h>
#include <stdlib.h>
#include <string.h>

// IOHIDUserDevice（macOS 10.15 起在 IOKit 里导出，这个 SDK 没带头文件）
typedef struct __IOHIDUserDevice *IOHIDUserDeviceRef;
typedef IOReturn (^IOHIDUserDeviceGetReportBlock)(IOHIDReportType, uint32_t, uint8_t *, CFIndex *);
typedef IOReturn (^IOHIDUserDeviceSetReportBlock)(IOHIDReportType, uint32_t, const uint8_t *, CFIndex);
extern IOHIDUserDeviceRef IOHIDUserDeviceCreateWithProperties(CFAllocatorRef, CFDictionaryRef, IOOptionBits);
extern void IOHIDUserDeviceRegisterGetReportBlock(IOHIDUserDeviceRef, IOHIDUserDeviceGetReportBlock);
extern void IOHIDUserDeviceRegisterSetReportBlock(IOHIDUserDeviceRef, IOHIDUserDeviceSetReportBlock);
extern void IOHIDUserDeviceSetDispatchQueue(IOHIDUserDeviceRef, dispatch_queue_t);
extern void IOHIDUserDeviceActivate(IOHIDUserDeviceRef);
extern void IOHIDUserDeviceCancel(IOHIDUserDeviceRef);
extern IOReturn IOHIDUserDeviceHandleReportWithTimeStamp(IOHIDUserDeviceRef, uint64_t, const uint8_t *, CFIndex);

#define MAX_X 8134
#define MAX_Y 5206
#define SLOTS 5
enum { STATE_INACTIVE = 0, STATE_START = 3, STATE_ACTIVE = 4, STATE_STOP = 7 };   // 位：1 过渡、2 接近、4 接触
enum { FINGER_UNDEFINED = 0, FINGER_INDEX = 2, FINGER_PALM = 6 };

typedef struct __attribute__((packed)) {
    int16_t x : 13;
    int16_t y : 13;
    uint8_t finger : 3;
    uint8_t state : 3;
    uint8_t major, minor, size, pressure;
    uint8_t id : 4;
    uint8_t : 1;
    uint8_t angle : 3;
} Finger;

typedef struct __attribute__((packed)) {
    uint8_t report_id, button, unused[5], touch_active, mt_id, timestamp[3];
    Finger fingers[SLOTS];
} Report;
_Static_assert(sizeof(Finger) == 9, "finger");
_Static_assert(sizeof(Report) == 12 + 9 * SLOTS, "report");

static const uint8_t DESCRIPTOR[] = {
    0x05, 0x01, 0x09, 0x02, 0xa1, 0x01, 0x09, 0x01, 0xa1, 0x00, 0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00,
    0x25, 0x01, 0x85, 0x02, 0x95, 0x03, 0x75, 0x01, 0x81, 0x02, 0x95, 0x01, 0x75, 0x05, 0x81, 0x01, 0x05, 0x01,
    0x09, 0x30, 0x09, 0x31, 0x15, 0x81, 0x25, 0x7f, 0x75, 0x08, 0x95, 0x02, 0x81, 0x06, 0x95, 0x04, 0x75, 0x08,
    0x81, 0x01, 0xc0, 0xc0, 0x05, 0x0d, 0x09, 0x05, 0xa1, 0x01, 0x06, 0x00, 0xff, 0x09, 0x0c, 0x15, 0x00, 0x26,
    0xff, 0x00, 0x75, 0x08, 0x95, 0x10, 0x85, 0x3f, 0x81, 0x22, 0xc0, 0x06, 0x00, 0xff, 0x09, 0x0c, 0xa1, 0x01,
    0x06, 0x00, 0xff, 0x09, 0x0c, 0x15, 0x00, 0x26, 0xff, 0x00, 0x85, 0x44, 0x75, 0x08, 0x96, 0x6b, 0x05, 0x81,
    0x00, 0xc0,
};
static const uint8_t D1[] = {0xD1, 0x81};                                       // Family ID 129
static const uint8_t D3[] = {0xD3, 0x01, 0x16, 0x1E, 0x03, 0x95, 0x00, 0x14, 0x1E, 0x62, 0x05, 0x00, 0x00};
static const uint8_t D0[] = {0xD0, 0x02, 0x01, 0x00, 0x14, 0x01, 0x00, 0x1E, 0x00, 0x02, 0x14, 0x02, 0x01, 0x0E, 0x02, 0x00};
static const uint8_t A1[] = {0xA1, 0x00, 0x00, 0x05, 0x00, 0xFC, 0x01};
static const uint8_t F7[] = {0x7F, 0x00, 0x00, 0x00, 0x00};
static uint8_t D9[] = {0xD9, 0, 0, 0, 0, 0, 0, 0, 0, 0x44, 0xE3, 0x52, 0xFF, 0xBD, 0x1E, 0xE4, 0x26};   // 宽高（0.01mm）

typedef struct { IOHIDElementRef tip, confidence, index, x, y; } Contact;

static os_log_t logger;
static IOHIDUserDeviceRef virtual_device;
static IOHIDDeviceRef source;
static Contact contacts[SLOTS];
static int ncontacts;
static IOHIDElementRef buttons[2];
static uint32_t report_id;
static double x_min, x_span, y_min, y_span;
static uint64_t start;
static CFArrayRef source_elements;                              // contacts 里的元素引用靠它保活
static int active[16];                                          // 按 ID：上一帧是否在接触
static int16_t last_x[16], last_y[16];                          // 按 ID：最后位置（STOP 帧沿用）

// 元素值走队列、按 cookie 缓存。IOHIDDeviceGetValue 在 IOHIDLib 里对设备全部元素做 -[NSArray indexOfObject:]，
// 每比较一个元素就 retain/release 一次；这台机器上原子指令是内核陷入模拟的（约 1µs/条），一帧十来次调用把主线程吃到 65%。
static IOHIDQueueRef queue;
static int32_t *cache;
static uint32_t cache_n;

static int value(IOHIDElementRef element) {
    if (!element) return 0;
    uint32_t cookie = (uint32_t)IOHIDElementGetCookie(element);
    return cookie < cache_n ? cache[cookie] : 0;
}

// 0x31 包第 1 字节低 3 位是标志：bit0 物理键、bit2 触摸活跃，高 5 位起是毫秒时间戳。
// iOS 内核驱动把 0x02 报告的 8 字节头切掉、只把 0x31 包交给 AMD，按键只认这里的 bit0（头里 [1] 不算）。
static void stamp(Report *r, uint64_t ms) {
    r->timestamp[0] = (uint8_t)(ms << 3) | 4 | (r->button & 1);
    r->timestamp[1] = (ms >> 5) & 0xff;
    r->timestamp[2] = (ms >> 13) & 0xff;
}

static void send(Report *r, int count) {
    IOHIDUserDeviceHandleReportWithTimeStamp(virtual_device, mach_absolute_time(), (const uint8_t *)r,
                                             12 + 9 * count);
}

static uint64_t millis(void) {
    static mach_timebase_info_data_t tb;
    if (!tb.denom) mach_timebase_info(&tb);
    return (mach_absolute_time() - start) * tb.numer / tb.denom / 1000000;
}

// 一帧：在接触的手指照常发（新落下的为 START），上一帧在、这一帧没了的发 STOP；
// 全部离开后照 VoodooInput 补三帧（STOP 归零、手指类型清空、只剩报告头），手势识别靠它收尾。
static void frame(void) {
    Report r = {.report_id = 0x02, .mt_id = 0x31};
    int click = value(buttons[0]) || value(buttons[1]);
    r.button = click;
    int now[16] = {0}, n = 0;
    for (int i = 0; i < ncontacts && n < SLOTS; i++) {
        if (!value(contacts[i].tip)) continue;
        // 接触 ID 来自外接设备，不可信：负值丢掉这个接触（否则 active/now/last_* 下标越界），其余按 15 取模
        int raw = value(contacts[i].index);
        if (raw < 0) continue;
        unsigned id = (unsigned)raw % 15;
        double nx = (value(contacts[i].x) - x_min) / x_span;
        double ny = 1 - (value(contacts[i].y) - y_min) / y_span;    // 转成上边为原点
        Finger *f = &r.fingers[n++];
        f->x = (int16_t)(nx * MAX_X - MAX_X / 2);
        f->y = (int16_t)-(ny * MAX_Y - MAX_Y / 2);
        int palm = contacts[i].confidence && !value(contacts[i].confidence);
        f->finger = palm ? FINGER_PALM : FINGER_INDEX + (n - 1) % 4;
        f->state = active[id] ? STATE_ACTIVE : STATE_START;
        f->major = f->minor = 20;
        f->size = 10;
        f->pressure = click ? 120 : 5;
        f->angle = 4;
        f->id = id + 1;
        now[id] = 1, last_x[id] = f->x, last_y[id] = f->y;
    }
    for (int id = 0; id < 15 && n < SLOTS; id++) {
        if (!active[id] || now[id]) continue;
        Finger *f = &r.fingers[n++];
        f->finger = FINGER_INDEX;
        f->state = STATE_STOP;
        f->x = last_x[id], f->y = last_y[id];
        f->angle = 4;
        f->id = id + 1;
    }
    memcpy(active, now, sizeof active);
    int touching = click;
    for (int id = 0; id < 15; id++) touching |= now[id];
    r.touch_active = touching ? 3 : 2;
    uint64_t ms = millis();
    stamp(&r, ms);
    send(&r, n);
    if (touching || !n) return;
    stamp(&r, ms += 10);
    send(&r, n);
    r.fingers[0].finger = FINGER_UNDEFINED;
    r.fingers[0].state = STATE_INACTIVE;
    send(&r, n);
    stamp(&r, ms += 10);
    send(&r, 0);
}

// 队列里一份报告的全部元素值（EnqueueAll）：取空、写进缓存，再出一帧。
static void queue_ready(void *ctx, IOReturn result, void *sender) {
    int got = 0;
    for (IOHIDValueRef v; (v = IOHIDQueueCopyNextValue(queue)); CFRelease(v)) {
        uint32_t cookie = (uint32_t)IOHIDElementGetCookie(IOHIDValueGetElement(v));
        if (cookie < cache_n) cache[cookie] = (int32_t)IOHIDValueGetIntegerValue(v), got++;
    }
    if (got && virtual_device) frame();
}

static void watch_elements(CFArrayRef elements, IOHIDDeviceRef device) {
    uint32_t top = 0;
    for (CFIndex i = 0, c = CFArrayGetCount(elements); i < c; i++) {
        uint32_t cookie = (uint32_t)IOHIDElementGetCookie((IOHIDElementRef)CFArrayGetValueAtIndex(elements, i));
        if (cookie > top) top = cookie;
    }
    cache_n = top + 1;
    cache = calloc(cache_n, sizeof *cache);
    queue = IOHIDQueueCreate(NULL, device, 256, kIOHIDQueueOptionsTypeEnqueueAll);
    IOHIDElementRef used[2 + 5 * SLOTS] = {buttons[0], buttons[1]};
    int n = 2;
    for (int i = 0; i < ncontacts; i++) {
        IOHIDElementRef *fields = (IOHIDElementRef *)&contacts[i];
        for (int k = 0; k < 5; k++) used[n++] = fields[k];
    }
    for (int i = 0; i < n; i++)
        if (used[i]) IOHIDQueueAddElement(queue, used[i]);
    IOHIDQueueRegisterValueAvailableCallback(queue, queue_ready, NULL);
    IOHIDQueueScheduleWithRunLoop(queue, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
    IOHIDQueueStart(queue);
}

// iOS 15 的 AMD 读/写任一特性报告前先走"报告信息"：SET 0x01 {01, id}，再 GET 0x01 取 {01, id, 状态, 长度 u16}
// （长度不含 id 字节，状态 0 有效）。查询失败就放弃该 id、不发真正的 GET；返回 NotFound 则按兼容模式直接透传。
static uint8_t info_id;

static IOReturn feature(uint32_t id, uint8_t *buf, CFIndex *size);

static IOReturn report_info(uint8_t *out, CFIndex *length) {
    uint8_t buf[128];
    CFIndex n = sizeof buf;
    if (info_id == 0x01 || feature(info_id, buf, &n) != kIOReturnSuccess) return kIOReturnNotFound;
    if (*length < 5) return kIOReturnNoSpace;
    out[0] = 0x01, out[1] = info_id, out[2] = 0, out[3] = (n - 1) & 0xff, out[4] = (n - 1) >> 8;
    *length = 5;
    return kIOReturnSuccess;
}

static IOReturn get_report(IOHIDReportType type, uint32_t id, uint8_t *out, CFIndex *length) {
    if (id == 0x01) return report_info(out, length);
    uint8_t buf[128];
    CFIndex n = sizeof buf;
    IOReturn r = feature(id, buf, &n);
    if (r != kIOReturnSuccess) {
        os_log(logger, "GET_REPORT 未知 %#x", id);
        return r;
    }
    if (n > *length) return kIOReturnNoSpace;
    memcpy(out, buf, n);
    *length = n;
    return kIOReturnSuccess;
}

static IOReturn feature(uint32_t id, uint8_t *buf, CFIndex *size) {
    CFIndex n = 0;
#define PUT(a) (memcpy(buf + n, a, sizeof a), n += sizeof a)
#define SUB(a) (buf[n++] = sizeof a, buf[n++] = 0, PUT(a))
    switch (id) {
    case 0xDB: buf[n++] = 0xDB, buf[n++] = 0x01, SUB(D1), SUB(D3), SUB(D0), SUB(A1), SUB(D9), SUB(F7); break;
    case 0xD1: PUT(D1); break;
    case 0xD3: PUT(D3); break;
    case 0xD0: PUT(D0); break;
    case 0xA1: PUT(A1); break;
    case 0xD9: PUT(D9); break;
    case 0x7F: PUT(F7); break;
    case 0xC8: buf[n++] = 0xC8, buf[n++] = 0x08; break;
    case 0x02: buf[n++] = 0x02, buf[n++] = 0x01; break;
    case 0x00: buf[n++] = 0x00, buf[n++] = 0x01; break;
    default: return kIOReturnNotFound;
    }
    *size = n;
    return kIOReturnSuccess;
}

static void put32(uint8_t *at, uint32_t v) { at[0] = v, at[1] = v >> 8, at[2] = v >> 16, at[3] = v >> 24; }

// 物理尺寸（0.01mm）：单位 0x11 是厘米，指数是 4 位补码
static uint32_t extent(IOHIDElementRef e, uint32_t fallback) {
    double range = (double)IOHIDElementGetPhysicalMax(e) - IOHIDElementGetPhysicalMin(e);
    int exp = (int)IOHIDElementGetUnitExponent(e) & 0xf;
    if (exp > 7) exp -= 16;
    double cm = range;
    for (; exp > 0; exp--) cm *= 10;
    for (; exp < 0; exp++) cm /= 10;
    return IOHIDElementGetUnit(e) == 0x11 && cm > 1 && cm < 50 ? (uint32_t)(cm * 1000) : fallback;
}

static void set_number(CFMutableDictionaryRef d, CFStringRef key, int v) {
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberIntType, &v);
    CFDictionarySetValue(d, key, n);
    CFRelease(n);
}

// 执行器（Force Touch 震动）：iOS 的 "Magic Trackpad 2 (USB) - AppleActuatorHIDEventDriver" 匹配同 VID/PID、
// FF00/0x0D 的接口。妙控板 2 的点按是主机按压力判定（FirstClickThreshold），MultitouchHID 要 ForceSupported
// 且有执行器才出点击；照 VoodooInput 的 VoodooInputActuatorDevice 建一个，输出报告 0x53 一律应答成功。
static const uint8_t ACTUATOR_DESCRIPTOR[] = {
    0x06, 0x00, 0xff, 0x09, 0x0d, 0xa1, 0x01, 0x06, 0x00, 0xff, 0x09, 0x0d, 0x15, 0x00, 0x26, 0xff, 0x00, 0x75,
    0x08, 0x85, 0x3f, 0x96, 0x0f, 0x00, 0x81, 0x02, 0x09, 0x0d, 0x85, 0x53, 0x96, 0x3f, 0x00, 0x91, 0x02, 0xc0,
};
static IOHIDUserDeviceRef actuator;

static IOHIDUserDeviceRef new_device(const uint8_t *descriptor, CFIndex size, int page, int usage,
                                     CFStringRef serial) {
    CFMutableDictionaryRef p = CFDictionaryCreateMutable(NULL, 0, &kCFTypeDictionaryKeyCallBacks,
                                                         &kCFTypeDictionaryValueCallBacks);
    CFDataRef d = CFDataCreate(NULL, descriptor, size);
    CFDictionarySetValue(p, CFSTR(kIOHIDReportDescriptorKey), d);
    CFRelease(d);
    set_number(p, CFSTR(kIOHIDVendorIDKey), 0x5AC);
    set_number(p, CFSTR(kIOHIDProductIDKey), 0x265);
    set_number(p, CFSTR(kIOHIDVersionNumberKey), 0x804);
    set_number(p, CFSTR(kIOHIDLocationIDKey), 0x14400000);
    set_number(p, CFSTR(kIOHIDPrimaryUsagePageKey), page);
    set_number(p, CFSTR(kIOHIDPrimaryUsageKey), usage);
    CFDictionarySetValue(p, CFSTR(kIOHIDTransportKey), CFSTR("USB"));
    CFDictionarySetValue(p, CFSTR(kIOHIDManufacturerKey), CFSTR("Apple Inc."));
    CFDictionarySetValue(p, CFSTR(kIOHIDProductKey), CFSTR("Magic Trackpad 2"));
    CFDictionarySetValue(p, CFSTR(kIOHIDSerialNumberKey), serial);
    IOHIDUserDeviceRef device = IOHIDUserDeviceCreateWithProperties(NULL, p, 0);
    CFRelease(p);
    if (device) IOHIDUserDeviceSetDispatchQueue(device, dispatch_get_main_queue());
    return device;
}

static void create_virtual(void) {
    virtual_device = new_device(DESCRIPTOR, sizeof DESCRIPTOR, 1, 2, CFSTR("refract-trackpad"));
    if (!virtual_device) {
        os_log_error(logger, "建虚拟妙控板失败");
        return;
    }
    IOHIDUserDeviceRegisterGetReportBlock(virtual_device, ^IOReturn(IOHIDReportType type, uint32_t id,
                                                                     uint8_t *report, CFIndex *length) {
        return get_report(type, id, report, length);
    });
    IOHIDUserDeviceRegisterSetReportBlock(virtual_device, ^IOReturn(IOHIDReportType type, uint32_t id,
                                                                     const uint8_t *report, CFIndex length) {
        if (id == 0x01 && length >= 2) info_id = report[1];
        return kIOReturnSuccess;
    });
    IOHIDUserDeviceActivate(virtual_device);
    start = mach_absolute_time();
    if (!actuator) {
        actuator = new_device(ACTUATOR_DESCRIPTOR, sizeof ACTUATOR_DESCRIPTOR, 0xFF00, 0x0D,
                              CFSTR("refract-trackpad-actuator"));
        if (actuator) {
            IOHIDUserDeviceRegisterSetReportBlock(actuator, ^IOReturn(IOHIDReportType type, uint32_t id,
                                                                       const uint8_t *report, CFIndex length) {
                return kIOReturnSuccess;
            });
            IOHIDUserDeviceActivate(actuator);
        }
    }
    os_log(logger, "虚拟妙控板已建，执行器 %{public}s", actuator ? "已建" : "失败");
}

// 开机头二十来分钟负载很高时，内核发给虚拟妙控板的特性报告（SET/GET）会超时（主队列来不及应答），
// 苹果的手势栈握手失败后不再重试：数据照发、指针不动。内核在设备的调试状态里计超时数，
// 超时数非零就把虚拟设备拆了重建，重新握手，直到不再超时。
// 计数挂在 IOHIDUserDevice 的父项 IOHIDResourceDeviceUserClient 上（设备项本身没有），超时发生后才出现该键。
static int report_timeouts(void) {
    io_iterator_t it;
    if (IOServiceGetMatchingServices(0, IOServiceMatching("IOHIDUserDevice"), &it)) return 0;
    int n = 0;
    for (io_service_t s; (s = IOIteratorNext(it)); IOObjectRelease(s)) {
        CFTypeRef serial = IORegistryEntryCreateCFProperty(s, CFSTR(kIOHIDSerialNumberKey), NULL, 0);
        int mine = serial && CFEqual(serial, CFSTR("refract-trackpad"));
        if (serial) CFRelease(serial);
        io_registry_entry_t parent;
        if (!mine || IORegistryEntryGetParentEntry(s, kIOServicePlane, &parent)) continue;
        CFTypeRef state = IORegistryEntryCreateCFProperty(parent, CFSTR("IOHIDUserDeviceDebugState"), NULL, 0);
        IOObjectRelease(parent);
        if (!state) continue;
        if (CFGetTypeID(state) == CFDictionaryGetTypeID()) {
            int v = 0;
            CFNumberRef c = CFDictionaryGetValue(state, CFSTR("SetReportTimeoutCount"));
            if (c && CFGetTypeID(c) == CFNumberGetTypeID() && CFNumberGetValue(c, kCFNumberIntType, &v)) n += v;
        }
        CFRelease(state);
    }
    IOObjectRelease(it);
    return n;
}

static void watchdog(void) {
    static int rebuilding;
    if (!virtual_device || rebuilding || !report_timeouts()) return;
    os_log(logger, "虚拟妙控板有特性报告超时，重建");
    rebuilding = 1;
    IOHIDUserDeviceCancel(virtual_device);
    CFRelease(virtual_device);
    virtual_device = NULL;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
        rebuilding = 0;
        if (source && !virtual_device) create_virtual();
    });
}

// 换源设备（或附着失败）时清掉上一个设备的元素引用：它们靠 source_elements 保活，设备移除后已释放，
// 新设备缺某个字段（如 confidence）时不能沿用旧指针。
static void forget_elements(void) {
    memset(contacts, 0, sizeof contacts);
    ncontacts = 0;
    buttons[0] = buttons[1] = NULL;
    x_min = x_span = y_min = y_span = 0;
}

static int usage_is(IOHIDElementRef e, uint32_t page, uint32_t usage) {
    return IOHIDElementGetUsagePage(e) == page && IOHIDElementGetUsage(e) == usage;
}

static void attached(void *ctx, IOReturn result, void *sender, IOHIDDeviceRef device) {
    if (source) return;
    CFArrayRef elements = IOHIDDeviceCopyMatchingElements(device, NULL, 0);
    if (!elements) return;
    forget_elements();
    IOHIDElementRef parents[SLOTS] = {0};
    for (CFIndex i = 0, c = CFArrayGetCount(elements); i < c; i++) {
        IOHIDElementRef e = (IOHIDElementRef)CFArrayGetValueAtIndex(elements, i);
        if (IOHIDElementGetType(e) > kIOHIDElementTypeInput_ScanCodes) continue;
        if (usage_is(e, 9, 1) || usage_is(e, 9, 2)) buttons[IOHIDElementGetUsage(e) - 1] = e;
        int field = usage_is(e, 0x0D, 0x42) ? 0 : usage_is(e, 0x0D, 0x47) ? 1 : usage_is(e, 0x0D, 0x38) ? 2
                  : usage_is(e, 1, 0x30) ? 3 : usage_is(e, 1, 0x31) ? 4 : -1;
        if (field < 0) continue;
        IOHIDElementRef parent = IOHIDElementGetParent(e);
        int slot = 0;
        while (slot < ncontacts && parents[slot] != parent) slot++;
        if (slot == ncontacts) {
            if (ncontacts == SLOTS) continue;
            parents[ncontacts++] = parent;
        }
        ((IOHIDElementRef *)&contacts[slot])[field] = e;
        if (field == 3) {
            report_id = IOHIDElementGetReportID(e);
            x_min = IOHIDElementGetLogicalMin(e), x_span = IOHIDElementGetLogicalMax(e) - x_min;
            put32(D9 + 1, extent(e, 14400));
        } else if (field == 4) {
            y_min = IOHIDElementGetLogicalMin(e), y_span = IOHIDElementGetLogicalMax(e) - y_min;
            put32(D9 + 5, extent(e, 9000));
        }
    }
    if (!ncontacts || x_span <= 0 || y_span <= 0) {
        os_log_error(logger, "触控板元素不全 contacts=%d", ncontacts);
        forget_elements();
        CFRelease(elements);
        return;
    }
    source_elements = elements;
    source = device;
    CFRetain(source);
    memset(active, 0, sizeof active);
    watch_elements(elements, device);
    os_log(logger, "源触控板：%d 指 报告 %u X 跨度 %.0f Y 跨度 %.0f 尺寸 %ux%u", ncontacts, report_id, x_span,
           y_span, D9[1] | D9[2] << 8, D9[5] | D9[6] << 8);
    if (!virtual_device) create_virtual();
}

static void removed(void *ctx, IOReturn result, void *sender, IOHIDDeviceRef device) {
    if (device != source) return;
    if (queue) {
        IOHIDQueueStop(queue);
        IOHIDQueueUnscheduleFromRunLoop(queue, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
        CFRelease(queue);
        queue = NULL;
    }
    free(cache);
    cache = NULL, cache_n = 0;
    forget_elements();
    memset(active, 0, sizeof active);
    CFRelease(source);
    CFRelease(source_elements);
    source = NULL, source_elements = NULL;
    if (virtual_device) {
        IOHIDUserDeviceCancel(virtual_device);
        CFRelease(virtual_device);
        virtual_device = NULL;
    }
    os_log(logger, "源触控板移除");
}

int main(void) {
    logger = os_log_create("com.refract.trackpadd", "default");
    IOHIDManagerRef manager = IOHIDManagerCreate(NULL, 0);
    CFMutableDictionaryRef match = CFDictionaryCreateMutable(NULL, 0, &kCFTypeDictionaryKeyCallBacks,
                                                             &kCFTypeDictionaryValueCallBacks);
    set_number(match, CFSTR(kIOHIDDeviceUsagePageKey), 0x0D);
    set_number(match, CFSTR(kIOHIDDeviceUsageKey), 0x05);
    IOHIDManagerSetDeviceMatching(manager, match);
    CFRelease(match);
    IOHIDManagerRegisterDeviceMatchingCallback(manager, attached, NULL);
    IOHIDManagerRegisterDeviceRemovalCallback(manager, removed, NULL);
    IOHIDManagerScheduleWithRunLoop(manager, CFRunLoopGetMain(), kCFRunLoopDefaultMode);
    IOReturn r = IOHIDManagerOpen(manager, 0);
    os_log(logger, "启动 open=%#x", r);
    dispatch_source_t timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(timer, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC), 5 * NSEC_PER_SEC, NSEC_PER_SEC);
    dispatch_source_set_event_handler(timer, ^{ watchdog(); });
    dispatch_resume(timer);
    CFRunLoopRun();
    return 0;
}
