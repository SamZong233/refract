// kbtoken：给设备钥匙包（AKS handle 0，systembag）设一个随机口令，之后常驻看门狗，让 SEP 持续发 Touch ID 解锁令牌。
//
// 为什么要口令：A8X 的 iOS sepOS 只有在设备包有口令、并用口令解开过时才发解锁令牌（SKS 状态位 3）；
// 没有口令时匹配报 FingerOnTokenExpired，biometrickitd 如实上报"令牌过期"，loginwindow 只提示输入密码。
//
// 口令会不会落盘：没有上机证实。_aks_change_secret 只改 SEP 里的包；落不落盘取决于有没有原生代码在改动后
// 保存 systembag（refract 的 Data:/keybags/systembag.kb 是 iOS 位置，macOS 的 keybagd 不管它）。
// 所以两种情况都要能处理：开机时设备包可能无口令（3），也可能带着旧口令且已上锁（1）。
// 口令明文写在 /private/var/db/refract-kbtoken（0600，root）：拿到设备的人能读出 Data（审计 D4，设计如此）。
//
// 双系统风险（issue #34，审计 D2，未上机证实）：macOS 与 iPadOS 共用同一个 effaceable BAG1。
// 如果改口令后有原生代码以"EFFACEABLE ROLL"方式保存设备包，BAG1 会被换掉，另一个系统的 systembag.kb
// 从此解不开。所以只有安装器写了 /usr/libexec/refract-kbtoken.allow 时才设口令（单系统自动写，双系统要显式开启，
// 见 touchid_enroll.py）。
// 安装时的判断可能过时（之后又装了别的系统、iPadOS 的 Data 还在等），所以每次改口令之前都在运行时再查一次
// （C-04）：本系统所在的 APFS 容器里，除了自己的 System/Data，只要还有 System/Data/User 角色的卷、
// 没有角色的卷或读不出角色的卷，就当作双系统，拒绝改口令；检查本身出错也拒绝（fail closed）。
// allow 文件内容以 "dualboot" 开头表示安装时用 REFRACT_KBTOKEN_DUALBOOT=1 显式开启了双系统，此时只记录检查结果、照常改口令。
//
// 三种运行方式：
//   1. 开启（allow 文件在）：设口令 + 看门狗。
//      · 首次设口令：SEP 要至少录过一个指纹才发解锁令牌（上机实测：首次开机还在设置助理/刚登录、没录指纹时，
//        旧版闭环 60 轮"设口令→看令牌→清口令"全部落空，用掉 60 次预算后退出；录好指纹再重启任务立即成功）。
//        所以先用 bioutil -c -s 数已录入的指纹：一个都没有就常驻等待，不设口令、不扣预算，每分钟查一次；
//        有指纹（或数不出来）再试一批，最多 SETUP_ROUNDS 轮。一批落空后设备包已清回无口令，继续常驻等待：
//        录入数变化、解锁/登录通知时再试一批（两批之间至少隔 SETUP_GAP_MIN 秒，逐次翻倍），
//        首次设口令最多用到预算只剩 WATCHDOG_RESERVE 次，余下留给看门狗。
//      · 令牌丢了（位 3 空）且没有锁定位：重新发令牌。先"锁上设备包再用口令解开"（不改口令、不改包），
//        不行再"清口令重设"（改口令，计入每次开机的预算 MAX_SECRET_CHANGES_PER_BOOT）。失败指数退避，
//        连续失败 MAX_FAIL_STREAK 次后不再碰 SEP（口令错时每次解锁都会累加 AKS 的失败计数）。
//      · SEP 真的锁定（连续输错，0x02/0x04/0x10/0x40/0x100 任一位）：不自动复位，等解锁事件
//        （refract-osk 发 com.refract.unlocked）。通知谁都能发（审计 D5），只当提示：还要 IOConsoleUsers
//        没有明确显示"未登录/屏幕锁着"，并且两次锁定复位至少间隔 60 秒（逐次翻倍，上限 1 小时，久未复位则回落）。
//   2. 未开启（allow 文件不在，旧安装留下的 launchd 任务把它拉起来）：清理旧状态，绝不改口令。
//      · 设备包无口令：旧口令文件改名为 .stale（不删，以防磁盘上还有带口令的旧包），删掉旧 launchd 任务，退出。
//      · 设备包有旧口令：保留 launchd 任务，只在设备包上锁时用旧口令解开（不改口令），提示手动清除的命令。
//   3. 手动命令（root）：--status 只读查看；--clear-passcode [--confirm] 用旧口令把设备包口令清回无口令。
//      清口令本身也是一次口令变更，issue #34 的风险与设口令相同，所以只做成显式的手动命令。
//
// biometrickitd 把真实状态报给 loginwindow（biometrickit.py 只补位 9），令牌丢了/锁定时界面会如实提示"需要输入密码"。
// 必须等 biometrickitd 起来后再设口令：太早设，SEP 不发解锁令牌。
// launchd 任务用 KeepAlive{SuccessfulExit=false}：放弃/未开启时 exit 0 不会被反复拉起；
// 等指纹录入时进程一直在（每 SETUP_TICK 秒醒一次），不靠 launchd 重拉。
#include <IOKit/IOKitLib.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <notify.h>
#include <dispatch/dispatch.h>
#include <CoreFoundation/CoreFoundation.h>
#include <os/log.h>
#include <stdatomic.h>

#define EXPECTED_BUILD   "21G115"
#define MKB_PATH         "/System/Library/PrivateFrameworks/MobileKeyBag.framework/MobileKeyBag"
#define STATIC_LOCKSTATE 0x18a42e3c0ULL    // _MKBGetDeviceLockState（21G115 DSC）
#define STATIC_CHANGE    0x18a4407ecULL    // _aks_change_secret（MobileKeyBag 内部，未导出）
#define PASS_FILE   "/private/var/db/refract-kbtoken"
#define STALE_FILE  "/private/var/db/refract-kbtoken.stale"   // 不再使用的旧口令（设备包无口令时改名过来）
#define ALLOW_FILE  "/usr/libexec/refract-kbtoken.allow"      // 安装器按单/双系统决定写不写（系统卷，每次安装重写）
#define ALLOW_DUALBOOT "dualboot"                            // allow 文件以此开头：安装时显式开启了双系统
#define DATA_MOUNT  "/System/Volumes/Data"
#define BUDGET_FILE "/private/var/db/refract-kbtoken.budget"
#define PLIST_FILE  "/Library/LaunchDaemons/com.refract.kbtoken.plist"   // 在 Data 卷上，重装系统卷不会删
#define JOB_TARGET  "system/com.refract.kbtoken"
#define MAX_SECRET_CHANGES_PER_BOOT 64     // 每次开机最多改几轮口令（首次设口令的闭环也从这里扣）
#define WATCHDOG_RESERVE 16                // 首次设口令最多用到预算只剩这么多，余下留给看门狗
#define SETUP_ROUNDS   6                   // 首次设口令一批最多几轮"设口令→看令牌→清口令"
#define SETUP_TICK     5                   // 等待期间多久醒一次（看解锁/登录通知）
#define SETUP_POLL     60                  // 等待期间多久数一次已录入的指纹
#define SETUP_GAP_MIN  300                 // 两批首次设口令之间至少隔多久（逐次翻倍）
#define SETUP_GAP_MAX  3600
#define BIOUTIL_PATH   "/usr/bin/bioutil"
#define BIOUTIL_TIMEOUT 20                 // bioutil 超过这么久没跑完就杀掉，按"判断不了"算
#define MAX_FAIL_STREAK 8                  // 连续重设失败这么多次就不再碰 SEP
#define LEGACY_MAX_UNLOCK_FAILS 3          // 未开启模式下用旧口令解锁最多失败几次
#define BACKOFF_MIN   3
#define BACKOFF_MAX   600
#define LOCKOUT_GAP_MIN 60
#define LOCKOUT_GAP_MAX 3600
#define EVENT_WINDOW  30                   // 解锁事件之后多久内等 IOConsoleUsers 变成"未锁"
#define LOCK_BITS 0x156                    // 0x02 0x04 0x10 0x40 0x100：BKDevice 映射成"已锁定"的 SEP 状态位

typedef int (*change_t)(int, const void *, int, const void *, int, int, void *);
typedef int (*lockstate_t)(CFDictionaryRef);

static void *mkb;
static lockstate_t lock_state;             // MKBGetDeviceLockState：0 有口令已解锁，1 已锁，2 正在锁，3 无口令
static atomic_int unlocked_event;

#define LOG(fmt, ...) os_log(OS_LOG_DEFAULT, "refract-kbtoken: " fmt, ##__VA_ARGS__)

// 读 SEP 的 SKS 状态（Mesa 命令 39，输入 uid 501）；位 3（0x8）= 解锁令牌在。失败返回 -1
static int sks_state(void) {
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleBiometricServices"));
    if (!svc) return -1;
    io_connect_t c;
    kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 0, &c);
    IOObjectRelease(svc);
    if (kr) return -1;
    unsigned char in[12] = {0x42, 0x4d, 39, 0, 1, 0, 0, 0, 0xf5, 0x01, 0, 0}, out[0x40] = {0};
    size_t outn = sizeof out;
    kr = IOConnectCallStructMethod(c, 0, in, sizeof in, out, &outn);
    IOServiceClose(c);
    if (kr || outn < 4) return -1;
    return (int)((uint32_t)out[0] | (uint32_t)out[1] << 8 | (uint32_t)out[2] << 16 | (uint32_t)out[3] << 24);
}

extern char **environ;

// 所有用户已录入的指纹数：跑 bioutil -c -s（root 才能数所有用户）。bioutil 经 BiometricKit 的 identities:
// 问 biometrickitd，与触控 ID 面板看到的是同一份列表（21G115 的 bioutil：没有指纹时打印
// "There are no fingerprints in the system."，否则每个用户一段 "User <uid>:" + "<n> fingerprint(s)"）。
// 返回 >=0 指纹数；-1 = 判断不了（bioutil 起不来、超时、被信号杀掉、输出认不出）。
// stdin 接 /dev/null；守护进程没有控制终端，bioutil 若要读密码会直接失败，不会卡住
static int enrolled_count(void) {
    int fds[2];
    if (pipe(fds) != 0) return -1;
    posix_spawn_file_actions_t fa;
    if (posix_spawn_file_actions_init(&fa) != 0) {
        close(fds[0]);
        close(fds[1]);
        return -1;
    }
    posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, fds[1], 1);
    posix_spawn_file_actions_adddup2(&fa, fds[1], 2);
    posix_spawn_file_actions_addclose(&fa, fds[0]);
    posix_spawn_file_actions_addclose(&fa, fds[1]);
    char *argv[] = {"bioutil", "-c", "-s", NULL};
    pid_t pid;
    int rc = posix_spawn(&pid, BIOUTIL_PATH, &fa, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    close(fds[1]);
    if (rc != 0) {
        close(fds[0]);
        return -1;
    }
    char out[4096];
    size_t len = 0;
    int bad = 0;                                           // 超时、读错或输出过长：杀掉，按判断不了算
    time_t deadline = time(NULL) + BIOUTIL_TIMEOUT;
    for (;;) {
        time_t now = time(NULL);
        if (now >= deadline) { bad = 1; break; }
        struct pollfd p = {.fd = fds[0], .events = POLLIN};
        int pr = poll(&p, 1, (int)(deadline - now) * 1000);
        if (pr < 0 && errno == EINTR) continue;
        if (pr <= 0) { bad = 1; break; }
        ssize_t n = read(fds[0], out + len, sizeof out - 1 - len);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) { bad = 1; break; }
        if (n == 0) break;                                 // EOF：bioutil 写完了
        len += (size_t)n;
        if (len >= sizeof out - 1) { bad = 1; break; }
    }
    close(fds[0]);
    if (bad) kill(pid, SIGKILL);
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    if (bad || !WIFEXITED(status)) return -1;
    out[len] = 0;
    if (strstr(out, "There are no fingerprints")) return 0;
    int total = 0, found = 0;
    for (char *p = out; (p = strstr(p, " fingerprint(s)")) != NULL; p++) {
        char *q = p;
        while (q > out && q[-1] >= '0' && q[-1] <= '9') q--;
        if (q == p || p - q > 6) continue;                 // 前面不是数字（或长得离谱）就不算
        total += atoi(q);
        found = 1;
    }
    return found ? total : -1;
}

static int cf_bool(CFTypeRef v, int *out) {
    if (!v || CFGetTypeID(v) != CFBooleanGetTypeID()) return 0;
    *out = CFBooleanGetValue((CFBooleanRef)v);
    return 1;
}

// IOConsoleUsers（WindowServer 经内核发布，普通进程改不了）里控制台会话的状态：
//   1 = 有在控制台的会话，且没有明确显示"登录未完成"或"屏幕锁着"；0 = 明确显示锁着/未登录/没人在控制台；
//   -1 = 读不到（这套内核/WindowServer 没发布）。
// 21G115 实测会话字典里没有 CGSSessionScreenIsLocked（见 refract-osk.m），键缺失时不能当"锁着"，
// 否则锁定永远复位不了；所以这里只在键明确为真时才拦，防护较弱，主要靠限速。
static int console_unlocked(void) {
    io_registry_entry_t root = IORegistryGetRootEntry(kIOMainPortDefault);
    if (!root) return -1;
    CFTypeRef users = IORegistryEntryCreateCFProperty(root, CFSTR("IOConsoleUsers"), kCFAllocatorDefault, 0);
    IOObjectRelease(root);
    if (!users) return -1;
    int result = -1;
    if (CFGetTypeID(users) == CFArrayGetTypeID()) {
        result = 0;
        CFIndex n = CFArrayGetCount((CFArrayRef)users);
        for (CFIndex i = 0; i < n && result != 1; i++) {
            CFTypeRef u = CFArrayGetValueAtIndex((CFArrayRef)users, i);
            if (!u || CFGetTypeID(u) != CFDictionaryGetTypeID()) continue;
            CFDictionaryRef d = (CFDictionaryRef)u;
            int on = 0, done = 1, locked = 0;
            if (!cf_bool(CFDictionaryGetValue(d, CFSTR("kCGSSessionOnConsoleKey")), &on) || !on) continue;
            cf_bool(CFDictionaryGetValue(d, CFSTR("kCGSessionLoginDoneKey")), &done);
            cf_bool(CFDictionaryGetValue(d, CFSTR("CGSSessionScreenIsLocked")), &locked);
            if (done && !locked) result = 1;
        }
    }
    CFRelease(users);
    return result;
}

// 系统卷的 ProductBuildVersion 必须是 21G115：偏移只对这版 DSC 有效（审计 D9）
static int build_matches(void) {
    int fd = open("/System/Library/CoreServices/SystemVersion.plist", O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return 0;
    UInt8 buf[8192];
    ssize_t n = read(fd, buf, sizeof buf);
    close(fd);
    if (n <= 0 || n == (ssize_t)sizeof buf) return 0;      // 读满说明文件比预期大，不猜
    CFDataRef data = CFDataCreate(NULL, buf, n);
    if (!data) return 0;
    CFPropertyListRef plist = CFPropertyListCreateWithData(NULL, data, kCFPropertyListImmutable, NULL, NULL);
    CFRelease(data);
    if (!plist) return 0;
    int ok = 0;
    if (CFGetTypeID(plist) == CFDictionaryGetTypeID()) {
        CFTypeRef build = CFDictionaryGetValue((CFDictionaryRef)plist, CFSTR("ProductBuildVersion"));
        ok = build && CFGetTypeID(build) == CFStringGetTypeID() &&
             CFStringCompare((CFStringRef)build, CFSTR(EXPECTED_BUILD), 0) == kCFCompareEqualTo;
    }
    CFRelease(plist);
    return ok;
}

// 算出来的地址必须和导出的 MKBGetDeviceLockState 落在同一个镜像（MobileKeyBag）里，
// 换了 DSC/镜像就不调，防止跳进随便什么函数
static int same_image(const void *exported, const void *addr) {
    Dl_info a, b;
    if (!dladdr(exported, &a) || !dladdr(addr, &b)) return 0;
    return a.dli_fbase && a.dli_fbase == b.dli_fbase;
}

static int mkb_open(void) {
    mkb = dlopen(MKB_PATH, RTLD_NOW);
    lock_state = mkb ? (lockstate_t)dlsym(mkb, "MKBGetDeviceLockState") : NULL;
    return lock_state ? 0 : -1;
}

// 内部函数 _aks_change_secret：只在 21G115 上按固定偏移取，取不到返回 NULL
static change_t resolve_change(void) {
    if (!lock_state || !build_matches()) return NULL;
    uintptr_t slide = (uintptr_t)lock_state - STATIC_LOCKSTATE;
    if (slide & 0x3fff) return NULL;                       // 不是 21G115 的缓存布局
    change_t change = (change_t)(STATIC_CHANGE + slide);
    return same_image((const void *)lock_state, (const void *)change) ? change : NULL;
}

// 等 AppleKeyStore 能回出有效状态（0–3），最多 seconds 秒；读不到返回 -1
static int wait_lock_state(int seconds) {
    for (int i = 0; i <= seconds; i++) {
        int st = lock_state(NULL);
        if (st >= 0 && st <= 3) return st;
        if (i < seconds) sleep(1);
    }
    return -1;
}

// ---- 运行时双系统检查（C-04）----

// allow 文件内容以 "dualboot" 开头：安装时用 REFRACT_KBTOKEN_DUALBOOT=1 显式开启（touchid_enroll.py 写入）。
// 文件必须是 root 的普通文件、组/其他不可写，否则不认
static int dualboot_opt_in(void) {
    int fd = open(ALLOW_FILE, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    char buf[32] = {0};
    ssize_t n = -1;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == 0 && !(st.st_mode & 022))
        n = read(fd, buf, sizeof buf - 1);
    close(fd);
    size_t want = sizeof ALLOW_DUALBOOT - 1;
    return n >= (ssize_t)want && memcmp(buf, ALLOW_DUALBOOT, want) == 0;
}

// 挂载点所在的 APFS 卷对象及其容器（快照挂载时沿 IOService 平面向上找到父对象是容器的那个卷）。
// 成功返回 0，*volume / *container 由调用方 IOObjectRelease
static int apfs_volume_of(const char *mountpoint, io_registry_entry_t *volume, io_registry_entry_t *container) {
    struct statfs sf;
    if (statfs(mountpoint, &sf) != 0 || strcmp(sf.f_fstypename, "apfs") != 0) return -1;
    if (strncmp(sf.f_mntfromname, "/dev/", 5) != 0) return -1;
    CFMutableDictionaryRef match = IOBSDNameMatching(kIOMainPortDefault, 0, sf.f_mntfromname + 5);
    if (!match) return -1;
    io_registry_entry_t e = IOServiceGetMatchingService(kIOMainPortDefault, match);   // 消耗 match
    for (int depth = 0; e && depth < 6; depth++) {
        io_registry_entry_t parent = 0;
        if (IORegistryEntryGetParentEntry(e, kIOServicePlane, &parent) != KERN_SUCCESS) parent = 0;
        if (parent && IOObjectConformsTo(e, "AppleAPFSVolume") && IOObjectConformsTo(parent, "AppleAPFSContainer")) {
            *volume = e;
            *container = parent;
            return 0;
        }
        IOObjectRelease(e);
        e = parent;
    }
    if (e) IOObjectRelease(e);
    return -1;
}

// 卷角色（apfs_role）：优先数值 RoleValue，其次字符串数组 Role（空数组 = 无角色 0）；都没有返回 -1
static int volume_role(io_registry_entry_t v) {
    int role = -1;
    CFTypeRef value = IORegistryEntryCreateCFProperty(v, CFSTR("RoleValue"), kCFAllocatorDefault, 0);
    if (value) {
        if (CFGetTypeID(value) == CFNumberGetTypeID() && CFNumberGetValue((CFNumberRef)value, kCFNumberIntType, &role)) {
            CFRelease(value);
            return role;
        }
        CFRelease(value);
        role = -1;
    }
    CFTypeRef names = IORegistryEntryCreateCFProperty(v, CFSTR("Role"), kCFAllocatorDefault, 0);
    if (!names) return -1;
    static const struct { const char *name; int role; } known[] = {
        {"System", 0x1}, {"User", 0x2}, {"Recovery", 0x4}, {"VM", 0x8}, {"Preboot", 0x10}, {"Installer", 0x20},
        {"Data", 0x40}, {"Baseband", 0x80}, {"Update", 0xC0}, {"xART", 0x100}, {"Hardware", 0x140}, {"Backup", 0x180},
    };
    if (CFGetTypeID(names) == CFArrayGetTypeID()) {
        CFIndex n = CFArrayGetCount((CFArrayRef)names);
        role = n == 0 ? 0 : -1;
        if (n == 1) {
            CFTypeRef item = CFArrayGetValueAtIndex((CFArrayRef)names, 0);
            char buf[32];
            if (item && CFGetTypeID(item) == CFStringGetTypeID() &&
                CFStringGetCString((CFStringRef)item, buf, sizeof buf, kCFStringEncodingUTF8)) {
                for (size_t i = 0; i < sizeof known / sizeof known[0]; i++)
                    if (!strcmp(buf, known[i].name)) { role = known[i].role; break; }
            }
        }
    }
    CFRelease(names);
    return role;
}

// 能装系统或用户数据的卷：System / User / Data，以及无角色（iOS 12 等原生卷可能是 0）和读不出角色的卷。
// Preboot、Recovery、VM、Installer、Baseband、Update、xART、Hardware 等辅助卷不算
static int role_may_hold_system(int role) {
    if (role <= 0) return 1;
    if (role & 0x3) return 1;                          // System 0x1、User 0x2
    return (role & ~0x3f) == 0x40;                     // Data（0x40 起是枚举值，不是位）
}

// 本系统所在 APFS 容器里，除了自己的 System（/）和 Data（/System/Volumes/Data），还有没有别的系统/数据卷。
// 1 = 确认只有本系统；0 = 有别的；-1 = 查不了（调用方按"有别的"处理）
static int single_system(void) {
    io_registry_entry_t sys = 0, sys_c = 0, data = 0, data_c = 0, child;
    io_iterator_t it = 0;
    int result = -1, others = 0;
    if (apfs_volume_of("/", &sys, &sys_c) != 0) {
        LOG("双系统检查：找不到根卷对应的 APFS 卷");
        return -1;
    }
    if (apfs_volume_of(DATA_MOUNT, &data, &data_c) != 0) {
        LOG("双系统检查：找不到 " DATA_MOUNT " 对应的 APFS 卷");
        goto out;
    }
    // Data 没挂上时 statfs 落回根卷：两者相同就不能判断
    if (IOObjectIsEqualTo(sys, data) || !IOObjectIsEqualTo(sys_c, data_c)) {
        LOG("双系统检查：System 与 Data 不是同一容器里的两个卷");
        goto out;
    }
    if (IORegistryEntryGetChildIterator(sys_c, kIOServicePlane, &it) != KERN_SUCCESS) {
        LOG("双系统检查：枚举容器里的卷失败");
        goto out;
    }
    while ((child = IOIteratorNext(it))) {
        if (IOObjectConformsTo(child, "AppleAPFSVolume") && !IOObjectIsEqualTo(child, sys) &&
            !IOObjectIsEqualTo(child, data)) {
            int role = volume_role(child);
            if (role_may_hold_system(role)) {
                io_name_t name = "";
                char bsd[64] = "?";
                IORegistryEntryGetName(child, name);
                CFTypeRef b = IORegistryEntryCreateCFProperty(child, CFSTR("BSD Name"), kCFAllocatorDefault, 0);
                if (b) {
                    if (CFGetTypeID(b) == CFStringGetTypeID())
                        CFStringGetCString((CFStringRef)b, bsd, sizeof bsd, kCFStringEncodingUTF8);
                    CFRelease(b);
                }
                LOG("双系统检查：容器里还有卷 %{public}s（%{public}s，角色 %d）", bsd, name, role);
                others++;
            }
        }
        IOObjectRelease(child);
    }
    IOObjectRelease(it);
    result = others ? 0 : 1;
out:
    if (sys) IOObjectRelease(sys);
    if (sys_c) IOObjectRelease(sys_c);
    if (data) IOObjectRelease(data);
    if (data_c) IOObjectRelease(data_c);
    return result;
}

// 每次改口令之前调用：确认是单系统，或安装时显式开启了双系统，才返回 1
static int passcode_change_allowed(void) {
    int single = single_system();
    if (single == 1) return 1;
    if (dualboot_opt_in()) {
        LOG("双系统检查：%{public}s；安装时显式开启了双系统（REFRACT_KBTOKEN_DUALBOOT），照常改口令",
            single == 0 ? "容器里有别的系统/数据卷" : "检查失败");
        return 1;
    }
    LOG("双系统检查：%{public}s，不改设备包口令（issue #34：可能换掉 iPadOS 共用的 BAG1）",
        single == 0 ? "容器里有别的系统/数据卷" : "检查失败");
    return 0;
}

static int unlock_with(const char *pass) {
    int (*unlock)(CFDataRef, CFDictionaryRef) = mkb ? dlsym(mkb, "MKBUnlockDevice") : NULL;
    if (!unlock) return -1;
    CFDataRef p = CFDataCreate(NULL, (const UInt8 *)pass, (CFIndex)strlen(pass));
    if (!p) return -1;
    int rc = unlock(p, NULL);
    CFRelease(p);
    return rc;
}

// 本次开机的标识：优先 kern.bootsessionuuid（kern.boottime 会随校时整秒漂移，预算会被多算几轮）；
// 这套内核没有时退回 kern.boottime
static int boot_id(char *out, size_t cap) {
    size_t len = cap;
    if (sysctlbyname("kern.bootsessionuuid", out, &len, NULL, 0) == 0 && len >= 2 && len <= cap) {
        out[cap - 1] = 0;
        int ok = out[0] != 0;
        for (char *p = out; *p; p++)
            if (*p == ' ' || *p == '\n') ok = 0;
        if (ok) return 0;
    }
    struct timeval tv;
    len = sizeof tv;
    int mib[2] = {CTL_KERN, KERN_BOOTTIME};
    if (sysctl(mib, 2, &tv, &len, NULL, 0) != 0) return -1;
    int n = snprintf(out, cap, "bt-%ld", (long)tv.tv_sec);
    return (n > 0 && (size_t)n < cap) ? 0 : -1;
}

// 每次开机的改口令预算：文件里存 "开机标识 已用次数"，标识变了就从 0 算。
// 本次开机（boot）已用了几次；坏文件按已用尽算
static int budget_used(const char *boot) {
    char saved[64] = "";
    int used = 0;
    int fd = open(BUDGET_FILE, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd >= 0) {
        char buf[128] = {0};
        ssize_t n = read(fd, buf, sizeof buf - 1);
        close(fd);
        if (n > 0 && (sscanf(buf, "%63s %d", saved, &used) != 2 || used < 0)) {   // 坏文件按本次开机已用尽算
            strcpy(saved, boot);
            used = MAX_SECRET_CHANGES_PER_BOOT;
        }
    }
    if (strcmp(saved, boot) != 0) used = 0;
    return used;
}

// 本次开机还剩几次；读不到开机标识按 0 算
static int budget_left(void) {
    char boot[64];
    if (boot_id(boot, sizeof boot) != 0) return 0;
    int used = budget_used(boot);
    return used >= MAX_SECRET_CHANGES_PER_BOOT ? 0 : MAX_SECRET_CHANGES_PER_BOOT - used;
}

// 成功扣一次返回 1
static int budget_take(void) {
    char boot[64];
    if (boot_id(boot, sizeof boot) != 0) return 0;
    int used = budget_used(boot);
    if (used >= MAX_SECRET_CHANGES_PER_BOOT) return 0;
    used++;
    unlink(BUDGET_FILE);
    int fd = open(BUDGET_FILE, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return 0;                                  // 记不下来就不动 SEP
    char line[128];
    int len = snprintf(line, sizeof line, "%s %d\n", boot, used);
    int ok = len > 0 && len < (int)sizeof line && write(fd, line, (size_t)len) == len;
    if (close(fd) != 0) ok = 0;
    return ok;
}

static int write_all(int fd, const char *s, size_t n) {
    while (n) {
        ssize_t w = write(fd, s, n);
        if (w < 0 && errno == EINTR) continue;
        if (w <= 0) return -1;
        s += w;
        n -= (size_t)w;
    }
    return 0;
}

// 口令先完整落盘再设：写不下来就不设（否则设备包会带一个没人知道的口令，审计 D10）
static int save_pass(const char *pass) {
    unlink(PASS_FILE);
    int fd = open(PASS_FILE, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    int bad = write_all(fd, pass, strlen(pass)) || fsync(fd);
    if (close(fd) != 0) bad = 1;
    if (bad) { unlink(PASS_FILE); return -1; }
    return 0;
}

// 读口令文件。只认本程序生成的格式 "rf-" + 16 位十六进制：内容不对就不拿它去试（每次试错都累加 AKS 失败计数）
static int read_pass_file(const char *path, char *pass, size_t cap) {
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    ssize_t n = -1;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == 0)
        n = read(fd, pass, cap - 1);
    close(fd);
    if (n != 19) { pass[0] = 0; return -1; }
    pass[n] = 0;
    if (strncmp(pass, "rf-", 3) != 0) { pass[0] = 0; return -1; }
    for (int i = 3; i < 19; i++) {
        char c = pass[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) { pass[0] = 0; return -1; }
    }
    return 0;
}

// 当前口令：优先 PASS_FILE，其次 .stale（之前清理时改名过去、但磁盘上的旧包可能仍带着它）
static int read_pass(char *pass, size_t cap) {
    if (read_pass_file(PASS_FILE, pass, cap) == 0) return 0;
    return read_pass_file(STALE_FILE, pass, cap);
}

// 设备包确认没有口令后：口令文件改名为 .stale（不删），预算文件删掉
static void retire_files(void) {
    if (rename(PASS_FILE, STALE_FILE) == 0) LOG("口令文件已改名为 " STALE_FILE);
    unlink(BUDGET_FILE);
}

// 删掉 Data 卷上旧安装留下的 launchd 任务（只删 root 的普通文件）
static void remove_plist(void) {
    struct stat st;
    if (lstat(PLIST_FILE, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == 0 && unlink(PLIST_FILE) == 0)
        LOG("已删除旧的 " PLIST_FILE);
}

// 由 launchd 拉起时把自己的任务卸掉：旧版 plist 是 KeepAlive=true，光退出会被反复拉起。手动运行时不动
static void bootout_self(void) {
    if (getppid() != 1) return;
    char *argv[] = {"launchctl", "bootout", JOB_TARGET, NULL};
    pid_t pid;
    if (posix_spawn(&pid, "/bin/launchctl", NULL, NULL, argv, NULL) != 0) return;
    int status;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
}

// 重新发令牌：先锁上设备包再用口令解开（SEP 重验口令，清锁定位、重发令牌；实测 0x4c → 0x208），
// 不改口令（锁/解锁会不会让原生代码存包未证实，但不涉及口令变更）。不行且预算还有时，再清口令重设
// （改口令，issue #34 风险所在）。模板不受影响（bioutil -c 实测仍在）
static int rearm(change_t change, const char *pass) {
    int n = (int)strlen(pass);
    int (*lock)(CFDictionaryRef) = mkb ? dlsym(mkb, "MKBLockDevice") : NULL;
    if (lock) {
        lock(NULL);
        if (unlock_with(pass) == 0) {
            sleep(1);
            int s = sks_state();
            if (s >= 0 && (s & 0x8) && !(s & LOCK_BITS)) return 0;
        }
    }
    if (!passcode_change_allowed()) return -1;            // 运行时双系统检查（C-04），只做锁上/解开
    if (!budget_take()) {
        LOG("本次开机改口令次数已达上限 %d，只做锁上/解开", MAX_SECRET_CHANGES_PER_BOOT);
        return -1;
    }
    change(0, pass, n, "", 0, 0, NULL);                    // 当前无口令时会失败，忽略
    sleep(1);
    if (change(0, "", 0, pass, n, 0, NULL)) return -1;
    sleep(2);
    int s = sks_state();
    return (s >= 0 && (s & 0x8)) ? 0 : -1;
}

// 未开启：只清理，不改口令
static int legacy_mode(void) {
    int st = wait_lock_state(60);
    if (st == 3) {
        sleep(5);                                          // 再读一次，确认不是刚起来时的瞬时值
        if (lock_state(NULL) != 3) return 0;
        LOG("未开启（%{public}s 不存在），设备包没有口令：清理旧安装留下的口令文件和任务后退出", ALLOW_FILE);
        retire_files();
        remove_plist();
        bootout_self();
        return 0;
    }
    if (st < 0) {
        // 旧安装的 plist 是 KeepAlive=true：直接 exit 0 会被反复拉起（每次又等 60 秒），把本次开机的任务卸掉；
        // plist 留着，下次开机再判断
        LOG("未开启，且读不到设备包状态：什么都不动，卸掉本次开机的任务");
        bootout_self();
        return 0;
    }
    char pass[40];
    if (read_pass(pass, sizeof pass) != 0) {
        LOG("未开启，设备包有口令（状态 %d）但口令文件不在或格式不对：什么都不动", st);
        bootout_self();
        return 0;
    }
    LOG("未开启，但设备包还带着旧安装设的口令（状态 %d）：保留任务，只在设备包上锁时用旧口令解开，不改口令。"
        "清回无口令请手动运行 /usr/libexec/refract-kbtoken --clear-passcode（有 issue #34 风险）", st);
    int fails = 0;
    for (;; sleep(10)) {
        int s = lock_state(NULL);
        if (s == 3) {                                      // 可能已被手动清掉：隔 5 秒再读一次，两次一致才清理
            sleep(5);
            if (lock_state(NULL) != 3) continue;
            retire_files();
            remove_plist();
            bootout_self();
            return 0;
        }
        if (s == 0) {                                      // 设备包已解开（不论谁解的）：AKS 失败计数已清，失败计数归零
            fails = 0;
            continue;
        }
        if (s != 1 || fails >= LEGACY_MAX_UNLOCK_FAILS) continue;
        if (unlock_with(pass) == 0) {
            LOG("设备包已用旧口令解开");
            fails = 0;
        } else if (++fails >= LEGACY_MAX_UNLOCK_FAILS) {
            LOG("用旧口令解开设备包连续失败 %d 次，不再尝试", fails);
        }
    }
}

static const char *state_name(int st) {
    switch (st) {
    case 0: return "有口令，已解锁";
    case 1: return "有口令，已上锁";
    case 2: return "有口令，正在上锁";
    case 3: return "无口令";
    default: return "读不到";
    }
}

// --status：只读
static int status_cmd(void) {
    int st = lock_state ? wait_lock_state(5) : -1;
    int s = sks_state();
    printf("系统版本匹配 %s：%s\n", EXPECTED_BUILD, build_matches() ? "是" : "否");
    printf("kbtoken 开启（%s）：%s\n", ALLOW_FILE, access(ALLOW_FILE, F_OK) == 0 ? "是" : "否");
    int single = single_system();
    printf("运行时双系统检查（C-04）：%s；安装时显式开启双系统：%s\n",
           single == 1 ? "容器里只有本系统" : single == 0 ? "容器里还有别的系统/数据卷" : "检查失败（按双系统处理）",
           dualboot_opt_in() ? "是" : "否");
    printf("设备包状态：%d（%s）\n", st, state_name(st));
    if (s >= 0)
        printf("SEP SKS 状态：%#x（解锁令牌%s，锁定位 %#x）\n", s, (s & 0x8) ? "在" : "不在", s & LOCK_BITS);
    else
        printf("SEP SKS 状态：读不到\n");
    int fingers = enrolled_count();
    if (fingers >= 0)
        printf("已录入的指纹（bioutil -c -s）：%d 个\n", fingers);
    else
        printf("已录入的指纹（bioutil -c -s）：数不出来\n");
    printf("本次开机还能改口令：%d 次（首次设口令最多用到剩 %d 次）\n", budget_left(), WATCHDOG_RESERVE);
    printf("口令文件 %s：%s\n", PASS_FILE, access(PASS_FILE, F_OK) == 0 ? "在" : "不在");
    printf("旧口令文件 %s：%s\n", STALE_FILE, access(STALE_FILE, F_OK) == 0 ? "在" : "不在");
    printf("launchd 任务 %s：%s\n", PLIST_FILE, access(PLIST_FILE, F_OK) == 0 ? "在" : "不在");
    return 0;
}

// --clear-passcode [--confirm]：用存下的口令把设备包清回无口令
static int clear_passcode_cmd(int confirmed) {
    if (geteuid() != 0) { fprintf(stderr, "需要 root\n"); return 1; }
    if (access(ALLOW_FILE, F_OK) == 0) {
        fprintf(stderr, "kbtoken 是开启的（%s 存在），清了下次开机还会重设。要关闭请不带 REFRACT_KBTOKEN_DUALBOOT 重新安装\n",
                ALLOW_FILE);
        return 1;
    }
    int st = wait_lock_state(10);
    printf("设备包状态：%d（%s）\n", st, state_name(st));
    if (st == 3) {
        sleep(5);                                          // 两次一致才清理，不按刚起来时的瞬时值删任务
        if (lock_state(NULL) != 3) { fprintf(stderr, "设备包状态不稳定，什么都没动，稍后再试\n"); return 1; }
        retire_files();
        remove_plist();
        printf("设备包没有口令，不需要清除；口令文件（如有）已改名为 %s\n", STALE_FILE);
        return 0;
    }
    if (st < 0) { fprintf(stderr, "读不到设备包状态\n"); return 1; }
    char pass[40];
    if (read_pass(pass, sizeof pass) != 0) {
        fprintf(stderr, "口令文件 %s / %s 不在或格式不对，无法清除\n", PASS_FILE, STALE_FILE);
        return 1;
    }
    change_t change = resolve_change();
    if (!change) { fprintf(stderr, "系统不是 %s 或内部偏移对不上，不调用 _aks_change_secret\n", EXPECTED_BUILD); return 1; }
    int single = single_system();
    if (single != 1)
        printf("警告：%s（详见系统日志 refract-kbtoken）。\n",
               single == 0 ? "本系统所在容器里还有别的系统/数据卷" : "无法确认是单系统");
    if (!confirmed) {
        printf("将用存下的口令把设备包清回无口令。\n"
               "风险：清口令也是一次设备包口令变更。如果原生代码在变更后以 EFFACEABLE ROLL 保存设备包（issue #34），\n"
               "共用的 BAG1 会被换掉，iPadOS 的 Data 可能永久解不开。风险与旧版 kbtoken 每次设口令相同。\n"
               "确认后加 --confirm 再运行一次。\n");
        return 2;
    }
    if (st == 1 && unlock_with(pass) != 0) {
        fprintf(stderr, "用存下的口令解不开设备包，放弃（没有改动）\n");
        return 1;
    }
    int rc = change(0, pass, (int)strlen(pass), "", 0, 0, NULL);
    sleep(1);
    int after = lock_state(NULL);
    printf("_aks_change_secret -> %d，设备包状态：%d（%s）\n", rc, after, state_name(after));
    if (rc != 0 || after != 3) {
        fprintf(stderr, "清除失败，口令文件保留\n");
        return 1;
    }
    retire_files();
    remove_plist();
    printf("已清回无口令。口令保留在 %s（重启后若设备包又带上口令，还要用它）；重启后再运行 --status 确认\n", STALE_FILE);
    return 0;
}

enum { BURST_TOKEN, BURST_MISSED, BURST_HAS_PASS, BURST_STOP };

// 首次设口令的一批：最多 SETUP_ROUNDS 轮"设口令 → 看令牌 → 清口令"，每轮扣一次预算。
//   BURST_TOKEN    令牌到了；或清不掉口令（口令留在包上，交给看门狗补发令牌）
//   BURST_MISSED   这批没等到令牌（或中途发现指纹被删光、读不到设备包状态）；设备包已是无口令，以后可以再试
//   BURST_HAS_PASS 设之前发现设备包已带口令：不改（可能上锁），交给看门狗用口令文件
//   BURST_STOP     不能再试：双系统检查不过、预算只剩留给看门狗的部分、设口令出错
static int setup_burst(change_t change, const char *pass) {
    int n = (int)strlen(pass);
    for (int i = 0; i < SETUP_ROUNDS; i++) {
        if (i > 0) sleep(8);
        int st = lock_state(NULL);
        if (st == 0 || st == 1 || st == 2) return BURST_HAS_PASS;   // 只在无口令时设：有口令（可能上锁）时绝不改
        if (st != 3) return BURST_MISSED;
        if (i > 0 && enrolled_count() == 0) return BURST_MISSED;    // 第一轮前调用方刚数过
        if (!passcode_change_allowed()) return BURST_STOP;          // 运行时双系统检查（C-04），每轮都查
        if (budget_left() <= WATCHDOG_RESERVE) {
            LOG("首次设口令已用到预算只剩 %d 次（留给看门狗），本次开机不再试", WATCHDOG_RESERVE);
            return BURST_STOP;
        }
        if (!budget_take()) return BURST_STOP;
        if (change(0, "", 0, pass, n, 0, NULL)) {
            int after = lock_state(NULL);
            LOG("设口令失败（设备包状态 %d）", after);
            // 报错但口令其实设上了：口令在口令文件里，交给看门狗；否则不再试
            return (after == 0 || after == 1 || after == 2) ? BURST_HAS_PASS : BURST_STOP;
        }
        sleep(2);
        int s = sks_state();
        if (s >= 0 && (s & 0x8)) return BURST_TOKEN;
        if (change(0, pass, n, "", 0, 0, NULL)) return BURST_TOKEN;   // 清不掉：口令还在，交给看门狗补发令牌
    }
    return BURST_MISSED;
}

// 首次设口令（设备包无口令、口令已存进口令文件之后）：SEP 要先有录入的指纹才发解锁令牌。
// 确认一个指纹都没有时只等，不设口令、不扣预算；有指纹或数不出来时试一批，落空就常驻等触发再试：
//   · 指纹数从 0 变成有：马上试；
//   · 指纹数增加、解锁/登录通知：记下来，离上一批至少 gap 秒后再试（gap 从 SETUP_GAP_MIN 逐次翻倍到 SETUP_GAP_MAX）。
// 等待期间设备包一直是无口令（每批结束要么拿到令牌，要么清回无口令，清不掉就交给看门狗）。
// 返回 1 = 进看门狗；0 = 放弃（本次开机不再试，设备包无口令）
static int setup_passcode(change_t change, const char *pass) {
    time_t next_burst = 0, next_poll = 0;
    int gap = SETUP_GAP_MIN, known = -1, tried = 0, pending = 0, idle_logged = 0;
    for (;; sleep(SETUP_TICK)) {
        time_t now = time(NULL);
        int event = atomic_exchange(&unlocked_event, 0), first_enroll = 0;
        if (event) pending = 1;
        if (now >= next_poll || event) {
            int fingers = enrolled_count();
            next_poll = time(NULL) + SETUP_POLL;
            if (fingers >= 0) {
                if (fingers != known) LOG("已录入的指纹：%d 个", fingers);
                if (known == 0 && fingers > 0) first_enroll = 1;
                else if (known > 0 && fingers > known) pending = 1;
                known = fingers;
            } else if (known < 0 && !tried) {
                LOG("数不出已录入的指纹（bioutil -c -s），照常试一批");
            }
        }
        if (known == 0) {                                  // 确认没有指纹（bioutil 偶尔失败时沿用上次的结果）
            if (!idle_logged) LOG("还没有录入指纹，SEP 不会发解锁令牌：先不设口令（不扣预算），录入后再设");
            idle_logged = 1;
            continue;
        }
        idle_logged = 0;
        if (tried && !first_enroll && !(pending && now >= next_burst)) continue;
        tried = 1;
        pending = 0;
        int r = setup_burst(change, pass);
        if (r == BURST_TOKEN) {
            LOG("设备包已设口令，SEP 已发解锁令牌");
            return 1;
        }
        if (r == BURST_HAS_PASS) {
            LOG("设备包已带口令，交给看门狗");
            return 1;
        }
        if (r == BURST_STOP) {
            LOG("首次设口令停止（Touch ID 解锁不可用，密码登录不受影响）");
            return 0;
        }
        next_burst = time(NULL) + gap;
        LOG("这批没等到解锁令牌，设备包已清回无口令；常驻等待，录入指纹或解锁/登录后再试（最早 %d 秒后）", gap);
        gap = gap * 2 > SETUP_GAP_MAX ? SETUP_GAP_MAX : gap * 2;
        next_poll = 0;                                     // 下次醒来重新数指纹（这批里可能被删光）
    }
}

// 开启：设口令 + 看门狗
static int enabled_mode(void) {
    if (!build_matches()) {
        LOG("系统不是 " EXPECTED_BUILD "，内部偏移不可信，退出");
        return 0;
    }
    change_t change = resolve_change();
    if (!change) {
        LOG("_aks_change_secret 偏移不在 MobileKeyBag 里，退出");
        return 0;
    }

    int st = -1;
    for (int i = 0; i < 60; i++) {                         // AppleKeyStore 刚起时可能还读不到
        st = lock_state(NULL);
        if (st == 3 || st == 0) break;
        sleep(1);
    }
    char pass[40] = "";
    if (st == 3 && !passcode_change_allowed()) return 0;   // 运行时双系统检查（C-04）；exit 0 不会被重拉
    // 解锁/登录通知：首次设口令时当"可以再试一批"的提示，看门狗里当锁定复位的提示
    int tok1, tok2, tok3;
    dispatch_queue_t q = dispatch_get_global_queue(0, 0);
    notify_register_dispatch("com.refract.unlocked", &tok1, q, ^(int t) { (void)t; atomic_store(&unlocked_event, 1); });   // refract-osk 在解锁/登录时发
    notify_register_dispatch("com.apple.screenIsUnlocked", &tok2, q, ^(int t) { (void)t; atomic_store(&unlocked_event, 1); });
    notify_register_dispatch("com.apple.sessionDidLogin", &tok3, q, ^(int t) { (void)t; atomic_store(&unlocked_event, 1); });
    if (st == 3) {
        // 口令必须设在 biometrickitd 启动之后：它先起来、SEP 的 Touch ID 子系统初始化过，设口令才发解锁令牌
        // （实测：口令设在 biometrickitd 启动前 3 秒 → SEP 状态只有位 9 0x200，指纹报 FingerOnTokenExpired；
        // 之后再设 → 0x008 正常）。biometrickitd 由登录后的 loginwindow/coreauthd 按需拉起，最多等 5 分钟
        for (int i = 0; i < 300; i++) {
            if (system("/usr/bin/pgrep -x biometrickitd >/dev/null 2>&1") == 0) break;
            sleep(1);
        }
        sleep(5);
        if (lock_state(NULL) != 3) return 0;
        if (!passcode_change_allowed()) return 0;          // 等了几分钟，设之前再查一次
        strcpy(pass, "rf-");
        unsigned char r[8];
        arc4random_buf(r, sizeof r);
        for (int i = 0; i < 8; i++) snprintf(pass + 3 + 2 * i, sizeof pass - 3 - 2 * i, "%02x", r[i]);
        if (save_pass(pass)) {
            LOG("口令文件写入失败，不设口令");
            return 0;
        }
        if (!setup_passcode(change, pass)) return 0;       // 放弃时设备包已是无口令；exit 0 不会被重拉
    } else if (read_pass(pass, sizeof pass) != 0) {        // 守护进程被重拉，或开机时设备包已带口令：沿用口令文件
        LOG("设备包状态 %d，但没有可用的口令文件，退出", st);
        return 0;
    }

    atomic_store(&unlocked_event, 0);                      // 首次设口令期间的通知不带进看门狗（锁定复位只认之后的解锁）
    time_t event_at = 0, next_try = 0, next_lockout = 0, last_lockout = 0;
    int backoff = BACKOFF_MIN, lockout_gap = LOCKOUT_GAP_MIN, fail_streak = 0, holding = 0;
    for (;; sleep(2)) {
        time_t now = time(NULL);
        if (atomic_exchange(&unlocked_event, 0)) event_at = now;
        if (event_at && now - event_at > EVENT_WINDOW) event_at = 0;
        int s = sks_state();
        if (s < 0) continue;
        int locked = s & LOCK_BITS, missing = !(s & 0x8);
        if (locked) {
            if (!event_at || now < next_lockout) continue;
            // 通知谁都能发：IOConsoleUsers 明确显示锁着/未登录就不算数；读不到时只靠限速
            if (console_unlocked() == 0) continue;
            if (last_lockout && now - last_lockout > LOCKOUT_GAP_MAX) lockout_gap = LOCKOUT_GAP_MIN;   // 久未复位，回落
        } else if (!missing || now < next_try) {
            continue;
        } else if (fail_streak > 0 && enrolled_count() == 0) {
            // 上次没补上，而且一个指纹都没有了（被删光）：SEP 不会发令牌，补发只会白扣预算、累加失败次数。
            // 每分钟再数一次，不碰 SEP；只在上次失败后才数，令牌正常用掉后的补发不多跑 bioutil
            if (!holding) LOG("令牌丢了，但已没有录入的指纹：先不补发，录入后再试");
            holding = 1;
            next_try = now + SETUP_POLL;
            continue;
        }
        holding = 0;
        int rc = rearm(change, pass);
        if (locked) {
            event_at = 0;
            last_lockout = time(NULL);
            next_lockout = last_lockout + lockout_gap;
            lockout_gap = lockout_gap * 2 > LOCKOUT_GAP_MAX ? LOCKOUT_GAP_MAX : lockout_gap * 2;
        }
        backoff = rc ? (backoff * 2 > BACKOFF_MAX ? BACKOFF_MAX : backoff * 2) : BACKOFF_MIN;
        next_try = time(NULL) + backoff;
        fail_streak = rc ? fail_streak + 1 : 0;
        LOG("SEP 状态 %#x（令牌%{public}s，锁定位 %#x）→ 重发令牌%{public}s，下次最早 %d 秒后",
            s, missing ? "丢失" : "在", locked, rc ? "失败" : "成功", backoff);
        if (fail_streak >= MAX_FAIL_STREAK) {
            LOG("连续失败 %d 次，不再碰 SEP，退出（Touch ID 解锁不可用，密码登录不受影响）", fail_streak);
            return 0;                                      // exit 0：launchd 不再拉起
        }
    }
}

int main(int argc, char **argv) {
    if (mkb_open() != 0) {
        if (argc > 1) fprintf(stderr, "打不开 MobileKeyBag\n");
        return 0;
    }
    if (argc > 1) {
        if (!strcmp(argv[1], "--status")) return status_cmd();
        if (!strcmp(argv[1], "--clear-passcode")) return clear_passcode_cmd(argc > 2 && !strcmp(argv[2], "--confirm"));
        fprintf(stderr, "用法：refract-kbtoken [--status | --clear-passcode [--confirm]]\n");
        return 1;
    }
    if (access(ALLOW_FILE, F_OK) != 0) return legacy_mode();
    return enabled_mode();
}
