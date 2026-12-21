// bkenrollfix.dylib：注入 TouchID.prefPane 宿主（系统偏好设置），用方法交换拦截
//   -[BKUIFingerprintEnrollViewController setProperty:forKey:]
// 当 key==@"credset" 时：从 enrollVC.delegate 的 ctp 取登录明文 → spawn bktok 生成
//   AuthToken(16B) → 改成 setProperty:token forKey:@"authtoken"，跳过 credset。
// A8X 的 SEP 拒 CredentialSet(0x101)，只认 AuthToken(type1)。bktok 在 GUI 会话里跑，继承 asid。
//
// 另外：安装时没开 kbtoken（双系统默认不开，见 touchid_enroll.py）时，设备包没有口令，SEP 不发解锁令牌，
// 指纹能录入但锁屏/登录窗口只会提示输入密码。面板本身看不出这一点，所以第一次打开面板时弹一个说明
// （可勾"不再提示"）：交换面板主类的 -didSelect。
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#import <objc/message.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static NSString *const kBktokPath = @"/usr/libexec/refract-bktok";
static const char *const kKbtokenAllow = "/usr/libexec/refract-kbtoken.allow";   // 与 kbtoken.c 的 ALLOW_FILE 一致
static NSString *const kNoticeDomain = @"com.refract.touchid";
static NSString *const kNoticeSuppressed = @"UnlockUnavailableNoticeSuppressed";

// 日志：/private/var/tmp 是全局可写的粘滞目录，别人可以预先放一个同名符号链接/文件。
// 所以用 O_NOFOLLOW 打开（不带 O_TRUNC），确认是属于当前用户、无硬链接的普通文件后才截断/写入；
// 不对就只打 stderr（审计 D12）。
static const char *const kLogPath = "/private/var/tmp/bkenrollfix.log";

static void bkfix_write(NSString *s, BOOL truncate) {
    NSString *line = [NSString stringWithFormat:@"[bkenrollfix] %@\n", s];
    const char *bytes = line.UTF8String;
    fputs(bytes, stderr);
    int fd = open(kLogPath, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0600);
    if (fd < 0) return;
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_uid != getuid() || st.st_nlink != 1) {
        close(fd);
        return;
    }
    if (truncate && ftruncate(fd, 0) != 0) {
        close(fd);
        return;
    }
    size_t n = strlen(bytes);
    while (n) {
        ssize_t w = write(fd, bytes, n);
        if (w <= 0) break;
        bytes += w;
        n -= (size_t)w;
    }
    close(fd);
}
static void bkfix_log(NSString *s) { bkfix_write(s, YES); }
static void bkfix_append(NSString *s) { bkfix_write(s, NO); }

// 用登录明文 spawn bktok 生成 AuthToken，返回 16 字节 NSData（失败返回 nil）
static NSData *mint_token(NSString *plaintext) {
    @try {
        NSTask *t = [NSTask new];
        t.launchPath = kBktokPath;
        NSPipe *inp = [NSPipe pipe], *outp = [NSPipe pipe];
        t.standardInput = inp; t.standardOutput = outp;
        t.standardError = [NSPipe pipe];
        // bktok 没读 stdin 就退出（如启动时被杀）时，写管道会收到 SIGPIPE，默认处置会直接杀掉系统偏好设置；
        // 关掉 SIGPIPE，让写失败变成 NSFileHandle 异常，由下面的 @catch 接住
        fcntl(inp.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1);
        [t launch];
        NSData *pw = [plaintext dataUsingEncoding:NSUTF8StringEncoding];
        [inp.fileHandleForWriting writeData:pw];
        [inp.fileHandleForWriting closeFile];
        NSData *tok = [outp.fileHandleForReading readDataToEndOfFile];
        [t waitUntilExit];
        bkfix_append([NSString stringWithFormat:@"bktok 退出码 %d，令牌 %lu 字节",
                      t.terminationStatus, (unsigned long)tok.length]);
        if (t.terminationStatus == 0 && tok.length >= 16 && tok.length <= 32) return tok;
    } @catch (NSException *e) {
        bkfix_append([NSString stringWithFormat:@"spawn bktok 异常 %@", e.reason]);
    }
    return nil;
}

// 安全调 [obj sel]（无参、返回 id），不响应则 nil
static id msg0(id obj, SEL sel) {
    if (obj && [obj respondsToSelector:sel])
        return ((id(*)(id,SEL))objc_msgSend)(obj, sel);
    return nil;
}

// 在 obj 上取 ctp 明文（非空 NSString 才算）
static NSString *ctp_of(id obj) {
    id v = msg0(obj, NSSelectorFromString(@"ctp"));
    if ([v isKindOfClass:[NSString class]] && [(NSString *)v length]) return v;
    return nil;
}

// 从 enrollVC 找持有 ctp 明文的对象。实测 ctp 在 enrollVC.delegate.parentController 上
// （prefPane 0x10c88：setCtp: 的接收者是 [controller parentController]，controller 即 enrollVC 的 delegate）。
static NSString *fetch_plaintext(id enrollVC) {
    id delegate = msg0(enrollVC, NSSelectorFromString(@"delegate"));
    bkfix_append([NSString stringWithFormat:@"enrollVC=%@ delegate=%@",
                  NSStringFromClass([enrollVC class]),
                  delegate ? NSStringFromClass([delegate class]) : @"(nil)"]);
    SEL selParent = NSSelectorFromString(@"parentController");
    id cands[4] = {msg0(delegate, selParent), delegate,
                   msg0(enrollVC, selParent), enrollVC};
    for (int i = 0; i < 4; i++) {
        NSString *p = ctp_of(cands[i]);
        if (p) {
            bkfix_append([NSString stringWithFormat:@"从 %@ 取到 ctp 明文",
                          NSStringFromClass([cands[i] class])]);
            return p;
        }
    }
    bkfix_append([NSString stringWithFormat:@"未找到 ctp 明文（delegate.parentController=%@）",
                  NSStringFromClass([msg0(delegate, selParent) class])]);
    return nil;
}

static IMP orig_setProperty = NULL;

static void hook_setProperty(id self, SEL _cmd, id value, id key) {
    @try {
        if ([key isKindOfClass:[NSString class]] && [(NSString *)key isEqualToString:@"credset"]) {
            bkfix_append(@"拦到 setProperty:forKey:@\"credset\"");
            NSString *pt = fetch_plaintext(self);
            if (pt) {
                NSData *tok = mint_token(pt);
                if (tok) {
                    bkfix_append(@"改发 authtoken，跳过 credset");
                    ((void(*)(id,SEL,id,id))orig_setProperty)(self, _cmd, tok, @"authtoken");
                    return;
                }
            }
            bkfix_append(@"取令牌失败，回退原 credset");
        }
    } @catch (NSException *e) {
        bkfix_append([NSString stringWithFormat:@"hook 异常 %@，回退", e.reason]);
    }
    ((void(*)(id,SEL,id,id))orig_setProperty)(self, _cmd, value, key);
}

// 对 enrollVC 的真实类动态交换 setProperty:forKey:（整个进程只交换一次）。
// 不能对第二个类再换：KVO 子类（NSKVONotifying_*）或子类继承来的方法已经是 hook，再换会让
// orig_setProperty 指向 hook 自己，调用时无限递归把系统偏好设置弄崩。
static void swizzle_setProperty_on(Class cls) {
    if (!cls || orig_setProperty) return;
    SEL sel = NSSelectorFromString(@"setProperty:forKey:");
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) { bkfix_append([NSString stringWithFormat:@"%@ 无 setProperty:forKey:",
                            NSStringFromClass(cls)]); return; }
    IMP cur = method_getImplementation(m);
    if (cur == (IMP)hook_setProperty) return;
    orig_setProperty = cur;
    method_setImplementation(m, (IMP)hook_setProperty);
    bkfix_append([NSString stringWithFormat:@"已交换 -[%@ setProperty:forKey:]",
                  NSStringFromClass(cls)]);
}

static IMP orig_getEnrollVC = NULL;

// hook -[BiometricKitUI getEnrollUIViewController:bundleName:]：拿到真实 enrollVC 类并 swizzle
static id hook_getEnrollVC(id self, SEL _cmd, int a, id bundleName) {
    id vc = ((id(*)(id,SEL,int,id))orig_getEnrollVC)(self, _cmd, a, bundleName);
    @try {
        if (vc) swizzle_setProperty_on(object_getClass(vc));
    } @catch (NSException *e) {
        bkfix_append([NSString stringWithFormat:@"swizzle 异常 %@", e.reason]);
    }
    return vc;
}

// ---- 面板说明：kbtoken 没开时 Touch ID 解锁不可用 ----

static void show_unlock_notice(id pane) {
    static BOOL shown = NO;                       // 每个进程最多弹一次
    if (shown || access(kKbtokenAllow, F_OK) == 0) return;
    if (CFPreferencesGetAppBooleanValue((__bridge CFStringRef)kNoticeSuppressed,
                                        (__bridge CFStringRef)kNoticeDomain, NULL)) return;
    id view = msg0(pane, NSSelectorFromString(@"mainView"));
    NSWindow *win = [view isKindOfClass:[NSView class]] ? [(NSView *)view window] : nil;
    if (!win) return;
    shown = YES;
    NSAlert *alert = [NSAlert new];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = @"Touch ID 解锁未开启";
    alert.informativeText =
        @"安装时没有开启设备钥匙包口令（refract-kbtoken）：保留原生 iPadOS 的双系统默认不开，"
        @"以免改动共用的 BAG1 让 iPadOS 的数据解不开（refract issue #34）。\n\n"
        @"指纹可以录入，但锁屏和登录窗口会提示输入密码，其他用到 Touch ID 的地方也可能要求输入密码；"
        @"密码始终可用。确认风险后可以用 REFRACT_KBTOKEN_DUALBOOT=1 重新安装来开启。\n\n"
        @"Touch ID unlock is off on this dual-boot install to protect iPadOS data. "
        @"Fingerprints can be enrolled, but unlocking asks for your password.";
    alert.showsSuppressionButton = YES;
    alert.suppressionButton.title = @"不再提示";
    [alert addButtonWithTitle:@"好"];
    __weak NSAlert *weakAlert = alert;
    [alert beginSheetModalForWindow:win completionHandler:^(NSModalResponse r) {
        (void)r;
        if (weakAlert.suppressionButton.state == NSControlStateValueOn) {
            CFPreferencesSetAppValue((__bridge CFStringRef)kNoticeSuppressed, kCFBooleanTrue,
                                     (__bridge CFStringRef)kNoticeDomain);
            CFPreferencesAppSynchronize((__bridge CFStringRef)kNoticeDomain);
        }
    }];
    bkfix_append(@"已提示：Touch ID 解锁未开启");
}

static IMP orig_didSelect = NULL;

static void hook_didSelect(id self, SEL _cmd) {
    if (orig_didSelect) ((void(*)(id,SEL))orig_didSelect)(self, _cmd);
    @try {
        show_unlock_notice(self);
    } @catch (NSException *e) {
        bkfix_append([NSString stringWithFormat:@"面板说明异常 %@", e.reason]);
    }
}

// 在 TouchID 面板的镜像里找 NSPreferencePane 子类（面板主类）
static Class find_pane_class(void) {
    static const char suffix[] = "/TouchID.prefPane/Contents/MacOS/TouchID";
    Class base = objc_getClass("NSPreferencePane");
    if (!base) return nil;
    for (uint32_t i = 0, n = _dyld_image_count(); i < n; i++) {
        const char *name = _dyld_get_image_name(i);
        size_t len = name ? strlen(name) : 0;
        if (len < sizeof suffix - 1 || strcmp(name + len - (sizeof suffix - 1), suffix) != 0) continue;
        unsigned int count = 0;
        const char **names = objc_copyClassNamesForImage(name, &count);
        Class found = nil;
        for (unsigned int k = 0; names && k < count && !found; k++) {
            Class c = objc_getClass(names[k]);
            for (Class s = c ? class_getSuperclass(c) : nil; s; s = class_getSuperclass(s))
                if (s == base) { found = c; break; }
        }
        free(names);
        if (found) return found;
    }
    return nil;
}

// 面板主类没覆盖 didSelect 时只给它自己加一个，不改 NSPreferencePane 基类（影响别的面板）
static void hook_pane_didSelect(void) {
    Class cls = find_pane_class();
    if (!cls) { bkfix_append(@"找不到 TouchID 面板主类，不加说明"); return; }
    SEL sel = NSSelectorFromString(@"didSelect");
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) return;
    IMP cur = method_getImplementation(m);
    if (cur == (IMP)hook_didSelect) return;
    orig_didSelect = cur;
    if (!class_addMethod(cls, sel, (IMP)hook_didSelect, method_getTypeEncoding(m)))
        method_setImplementation(m, (IMP)hook_didSelect);
    bkfix_append([NSString stringWithFormat:@"已交换 -[%@ didSelect]", NSStringFromClass(cls)]);
}

__attribute__((constructor))
static void bkenrollfix_init(void) {
    bkfix_log(@"已加载");
    @try {
        hook_pane_didSelect();
    } @catch (NSException *e) {
        bkfix_append([NSString stringWithFormat:@"交换 didSelect 异常 %@", e.reason]);
    }
    Class f = objc_getClass("BiometricKitUI");
    if (!f) { bkfix_append(@"找不到 BiometricKitUI 类"); return; }
    SEL sel = NSSelectorFromString(@"getEnrollUIViewController:bundleName:");
    Method m = class_getInstanceMethod(f, sel);
    if (!m) { bkfix_append(@"找不到 getEnrollUIViewController:bundleName:"); return; }
    orig_getEnrollVC = method_getImplementation(m);
    method_setImplementation(m, (IMP)hook_getEnrollVC);
    bkfix_append(@"已交换 getEnrollUIViewController:bundleName:");
}
