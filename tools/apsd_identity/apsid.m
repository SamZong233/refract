// 只在 apsd 进程里：把 iPad 的激活身份（Apple iPhone Device CA 签发的设备证书 + 私钥，由 refract-ios-activate 导出）
// 交给 apsd 当推送客户端身份。macOS 的 apsd 自己拼的 Albert 请求被判"未知设备"，iPad 的 mobileactivationd 激活出的身份
// 才是这块硬件的原生推送身份，APNs 认它。目录里没有文件就什么都不改，apsd 照旧走自己的流程。
//
// apsd 起来后会套沙盒，读不了文件，所以身份在构造函数里一次建好：证书和私钥导入进程内的临时钥匙串。
#import <Foundation/Foundation.h>
#import <Security/Security.h>
#import <objc/runtime.h>
#import <objc/message.h>
#include <unistd.h>

// root 专用目录（root 700、文件 root 600）：用户域的 refract-ios-activate 只能把身份放进投递目录
// /private/var/db/refract-ios-identity（归 501），系统域任务 com.refract.ios.apsd-identity 立刻把它搬到这里
// （见 ios_activation.py 的 MOVE_SCRIPT）。apsd 以 root 读这里。
#define DIR @"/private/var/db/refract-ios-identity-root"

static SecIdentityRef g_identity;

static void build_identity(void) {
    NSData *cert = [NSData dataWithContentsOfFile:DIR @"/cert.der"], *key = [NSData dataWithContentsOfFile:DIR @"/key.der"];
    if (!cert || !key) return;
    NSString *path = [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"refract-apsid-%d.keychain", getpid()]];
    SecKeychainRef kc = NULL;
    if (SecKeychainCreate(path.fileSystemRepresentation, 4, "refr", false, NULL, &kc)) return;
    // 新建钥匙串默认空闲约 5 分钟、睡眠时自动上锁；文件随后被 unlink，上锁后无法重新解锁，
    // apsd 取私钥报 CSSMERR_CSP_NO_USER_INTERACTION，身份被当成坏的、反复删除重连。关掉自动上锁。
    SecKeychainSettings settings = {SEC_KEYCHAIN_SETTINGS_VERS1, false, false, UINT32_MAX};
    SecKeychainSetSettings(kc, &settings);
    SecExternalFormat kf = kSecFormatOpenSSL, cf = kSecFormatX509Cert;
    SecExternalItemType kt = kSecItemTypePrivateKey, ct = kSecItemTypeCertificate;
    CFArrayRef ki = NULL, ci = NULL;
    SecItemImport((__bridge CFDataRef)key, NULL, &kf, &kt, 0, NULL, kc, &ki);
    SecItemImport((__bridge CFDataRef)cert, NULL, &cf, &ct, 0, NULL, kc, &ci);
    if (ci && CFArrayGetCount(ci))
        SecIdentityCreateWithCertificate((__bridge CFTypeRef)@[(__bridge id)kc], (SecCertificateRef)CFArrayGetValueAtIndex(ci, 0), &g_identity);
    unlink(path.fileSystemRepresentation);
}

static IMP o_available, o_manager, o_request, o_courier;
static BOOL h_available(id self, SEL _cmd) { return g_identity ? YES : ((BOOL (*)(id, SEL))o_available)(self, _cmd); }
static id h_manager(id self, SEL _cmd) { return g_identity ? (__bridge id)g_identity : ((id (*)(id, SEL))o_manager)(self, _cmd); }
static id h_courier(id self, SEL _cmd) { return g_identity ? (__bridge id)g_identity : ((id (*)(id, SEL))o_courier)(self, _cmd); }
// 有身份就不向 Albert 申请，直接告诉管理器"拿到了"
static void h_request(id self, SEL _cmd) {
    if (g_identity) { ((void (*)(id, SEL))objc_msgSend)(self, sel_registerName("gotClientIdentity")); return; }
    ((void (*)(id, SEL))o_request)(self, _cmd);
}

static void hook(const char *cls, const char *sel, IMP imp, IMP *orig) {
    Class k = objc_getClass(cls); Method m = k ? class_getInstanceMethod(k, sel_registerName(sel)) : NULL;
    if (!m) return;
    *orig = method_getImplementation(m); method_setImplementation(m, imp);
}

__attribute__((constructor)) static void init(void) {
    const char *n = getprogname();
    if (!n || strcmp(n, "apsd")) return;
    build_identity();
    if (!g_identity) return;
    hook("APSCertificateManager", "isClientIdentityAvailable", (IMP)h_available, &o_available);
    hook("APSCertificateManager", "clientIdentity", (IMP)h_manager, &o_manager);
    hook("APSCertificateManager", "_requestClientIdentity", (IMP)h_request, &o_request);
    hook("APSCourier", "_getClientIdentity", (IMP)h_courier, &o_courier);
}
