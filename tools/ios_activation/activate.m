// refract-ios-activate：登录后在用户域里跑一次（失败由 launchd 重试），把本机交给 Albert 激活，再把激活身份导出给 apsd。
//   1. 经 XPC 问 refract-ios-mad 激活状态；未激活就走 Tunnel1：会话信息 → drmHandshake → 激活信息 → deviceActivation → handleActivationInfo。
//      mad 对 ActivationRandomness 做校验，且空闲几秒就退出，所以整个流程必须在这一个进程里一气呵成；
//   2. 激活身份（Apple iPhone Device CA 签发的设备证书 + 私钥，钥匙串组 lockdown-identities）只在用户域里取得到，
//      导出成 DER 放进投递目录（归 501、700）。系统域任务 com.refract.ios.apsd-identity 监视这个目录，
//      立刻把文件搬进 root 专用目录（root 700 / 文件 600）并重启 apsd；apsd 的钩子 refract-apsid.dylib 从那里读。
//      私钥只在投递目录里停留这一瞬间；同一身份导出过一次后（.exported 记着摘要）不再重复导出。
#import <Foundation/Foundation.h>
#import <Security/Security.h>
#include <CommonCrypto/CommonDigest.h>
#include <sys/stat.h>

#define IDENTITY_DIR @"/private/var/db/refract-ios-identity"
#define UA @"iOS Device Activator (MobileActivation-723.140.2.703.1)"

@protocol MobileActivationProtocol
- (void)getActivationStateWithCompletionBlock:(void (^)(id state, NSError *error))block;
- (void)createTunnel1SessionInfoWithCompletionBlock:(void (^)(id info, NSError *error))block;
- (void)createTunnel1ActivationInfo:(id)session options:(id)options withCompletionBlock:(void (^)(id info, NSError *error))block;
- (void)handleActivationInfo:(id)info withCompletionBlock:(void (^)(id r, NSError *error))block;
@end

static id<MobileActivationProtocol> g_mad;

static int fail(const char *what, NSError *e) {
    fprintf(stderr, "%s: %s\n", what, e ? e.description.UTF8String : "无结果");
    return 1;
}

// 同步调用 XPC 方法：块里取结果
#define CALL(var, err, call) \
    __block id var = nil; __block NSError *err = nil; { \
        dispatch_semaphore_t s = dispatch_semaphore_create(0); \
        call; \
        if (dispatch_semaphore_wait(s, dispatch_time(DISPATCH_TIME_NOW, 60 * NSEC_PER_SEC))) { fprintf(stderr, "XPC 超时\n"); return 1; } }
#define DONE do { dispatch_semaphore_signal(s); } while (0)

static NSData *post(NSString *url, NSData *body, NSString *type) {
    NSMutableURLRequest *rq = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:url]];
    rq.HTTPMethod = @"POST"; rq.HTTPBody = body; rq.timeoutInterval = 30;
    [rq setValue:UA forHTTPHeaderField:@"User-Agent"];
    [rq setValue:@"application/xml" forHTTPHeaderField:@"Accept"];
    [rq setValue:type forHTTPHeaderField:@"Content-Type"];
    dispatch_semaphore_t s = dispatch_semaphore_create(0);
    __block NSData *out = nil;
    [[[NSURLSession sharedSession] dataTaskWithRequest:rq completionHandler:^(NSData *d, NSURLResponse *r, NSError *e) {
        if (e || ((NSHTTPURLResponse *)r).statusCode != 200) fprintf(stderr, "%s: HTTP %ld %s\n", url.lastPathComponent.UTF8String, (long)((NSHTTPURLResponse *)r).statusCode, e ? e.description.UTF8String : "");
        else out = d;
        dispatch_semaphore_signal(s); }] resume];
    dispatch_semaphore_wait(s, dispatch_time(DISPATCH_TIME_NOW, 40 * NSEC_PER_SEC));
    return out;
}

static int activate(void) {
    CALL(sess, e1, [g_mad createTunnel1SessionInfoWithCompletionBlock:^(id i, NSError *e) { sess = i; e1 = e; DONE; }]);
    if (!sess) return fail("createTunnel1SessionInfo", e1);
    NSData *hs = post(@"https://albert.apple.com/deviceservices/drmHandshake",
                      [NSPropertyListSerialization dataWithPropertyList:sess format:NSPropertyListXMLFormat_v1_0 options:0 error:NULL], @"application/xml");
    if (!hs) return 1;
    CALL(info, e2, [g_mad createTunnel1ActivationInfo:hs options:@{} withCompletionBlock:^(id i, NSError *e) { info = i; e2 = e; DONE; }]);
    if (!info) return fail("createTunnel1ActivationInfo", e2);
    NSMutableCharacterSet *ok = [NSMutableCharacterSet alphanumericCharacterSet]; [ok addCharactersInString:@"*-._ "];
    NSData *xml = [NSPropertyListSerialization dataWithPropertyList:info format:NSPropertyListXMLFormat_v1_0 options:0 error:NULL];
    NSString *enc = [[[NSString alloc] initWithData:xml encoding:NSUTF8StringEncoding] stringByAddingPercentEncodingWithAllowedCharacters:ok];
    enc = [enc stringByReplacingOccurrencesOfString:@" " withString:@"+"];
    NSData *resp = post(@"https://albert.apple.com/deviceservices/deviceActivation",
                        [[@"activation-info=" stringByAppendingString:enc] dataUsingEncoding:NSUTF8StringEncoding], @"application/x-www-form-urlencoded");
    if (!resp) return 1;
    id record = [NSPropertyListSerialization propertyListWithData:resp options:0 format:NULL error:NULL];
    if (!record) { fprintf(stderr, "deviceActivation 应答不是 plist\n"); return 1; }
    CALL(res, e3, [g_mad handleActivationInfo:record withCompletionBlock:^(id i, NSError *e) { res = i; e3 = e; DONE; }]);
    if (e3) return fail("handleActivationInfo", e3);
    return 0;
}

static NSData *keychain_item(id cls, id ret) {
    NSDictionary *q = @{(__bridge id)kSecClass: cls, (__bridge id)kSecAttrAccessGroup: @"lockdown-identities",
                        (__bridge id)kSecAttrLabel: @"com.apple.lockdown.identity.activation", ret: @YES,
                        (__bridge id)kSecUseDataProtectionKeychain: @YES};
    CFTypeRef r = NULL;
    if (SecItemCopyMatching((__bridge CFDictionaryRef)q, &r)) return nil;
    if (CFGetTypeID(r) == SecCertificateGetTypeID()) { NSData *d = (__bridge_transfer NSData *)SecCertificateCopyData((SecCertificateRef)r); CFRelease(r); return d; }
    return (__bridge_transfer NSData *)r;
}

static BOOL put(NSString *name, NSData *data) {
    NSString *path = [IDENTITY_DIR stringByAppendingPathComponent:name];
    // umask 077（main 里设）：原子写的临时文件一创建就是 0600
    return [data writeToFile:path options:NSDataWritingAtomic error:NULL];
}

static NSString *digest(NSData *key, NSData *cert) {
    NSMutableData *all = [NSMutableData dataWithData:key];
    [all appendData:cert];
    unsigned char md[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(all.bytes, (CC_LONG)all.length, md);
    NSMutableString *hex = [NSMutableString string];
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; i++) [hex appendFormat:@"%02x", md[i]];
    return hex;
}

static int export_identity(void) {
    NSData *key = keychain_item((__bridge id)kSecClassKey, (__bridge id)kSecReturnData);
    NSData *cert = keychain_item((__bridge id)kSecClassCertificate, (__bridge id)kSecReturnRef);
    if (!key || !cert) { fprintf(stderr, "钥匙串里没有 com.apple.lockdown.identity.activation 身份\n"); return 1; }
    NSString *stamp = [IDENTITY_DIR stringByAppendingPathComponent:@".exported"];
    NSString *sum = digest(key, cert);
    NSString *last = [NSString stringWithContentsOfFile:stamp encoding:NSUTF8StringEncoding error:NULL];
    if ([last isEqualToString:sum]) { fprintf(stderr, "身份已导出过（无变化）\n"); return 0; }
    // 先证书后私钥：root 侧任务按文件搬运，两份都到了才算完整
    if (!put(@"cert.der", cert) || !put(@"key.der", key)) { fprintf(stderr, "身份写入投递目录失败\n"); return 1; }
    [sum writeToFile:stamp atomically:YES encoding:NSUTF8StringEncoding error:NULL];
    fprintf(stderr, "身份已导出（有更新）\n");
    return 0;
}

int main(void) { @autoreleasepool {
    umask(077);
    NSXPCConnection *c = [[NSXPCConnection alloc] initWithMachServiceName:@"com.refract.ios.activationd" options:0];
    c.remoteObjectInterface = [NSXPCInterface interfaceWithProtocol:@protocol(MobileActivationProtocol)];
    [c resume];
    g_mad = [c remoteObjectProxyWithErrorHandler:^(NSError *e) { fprintf(stderr, "XPC 错误: %s\n", e.description.UTF8String); }];
    CALL(state, e0, [g_mad getActivationStateWithCompletionBlock:^(id st, NSError *e) { state = st; e0 = e; DONE; }]);
    if (![state isKindOfClass:[NSDictionary class]]) return fail("getActivationState", e0);
    if (![state[@"ActivationState"] isEqual:@"Activated"]) {
        fprintf(stderr, "状态 %s，开始激活\n", [[state[@"ActivationState"] description] UTF8String]);
        if (activate()) return 1;
    }
    return export_identity();
}}
