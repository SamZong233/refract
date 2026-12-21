// bktok：从 stdin 读登录密码，用 AKS 生成会话钥匙包(-3) AuthToken，把原始 16 字节写到 stdout。
// 由 TouchID.prefPane 的注入 dylib 在用户 GUI 会话里 spawn（继承 asid/auid）。
// 只做一次 AppleKeyStore 调用：selector 0x26，句柄 -3（kc.aks_session 按 auid 解析成登录用户的会话包 -uid），
// 不碰 MobileKeyBag，也不碰设备包（handle 0）。
// entitlement 见 touchid_enroll.py 的 BKTOK_ENT（keystore.auth-token；keystore.device 是否必需未能离线确认，暂保留）。
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <IOKit/IOKitLib.h>

int main(void) {
    // 读到 EOF 为止（管道可能分几次送到）；超长就当失败，不拿截断的密码去算令牌
    char pw[256];
    size_t pn = 0;
    for (;;) {
        ssize_t r = read(0, pw + pn, sizeof pw - 1 - pn);
        if (r < 0 && errno == EINTR) continue;
        if (r < 0) { memset(pw, 0, sizeof pw); return 1; }
        if (r == 0) break;
        pn += (size_t)r;
        if (pn == sizeof pw - 1) {
            char extra;
            ssize_t more;
            do { more = read(0, &extra, 1); } while (more < 0 && errno == EINTR);
            if (more != 0) { memset(pw, 0, sizeof pw); return 1; }
            break;
        }
    }
    pw[pn] = 0;

    io_service_t s = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleKeyStore"));
    if (!s) { memset(pw, 0, sizeof pw); return 2; }
    io_connect_t c;
    kern_return_t kr = IOServiceOpen(s, mach_task_self(), 0, &c);
    IOObjectRelease(s);
    if (kr) { memset(pw, 0, sizeof pw); return 3; }

    unsigned char tok[64] = {0}; size_t tokn = sizeof tok;
    uint64_t sc[4] = {(uint64_t)(int64_t)-3, 0, (uint64_t)(uintptr_t)pw, (uint64_t)pn};
    kr = IOConnectCallMethod(c, 0x26, sc, 4, NULL, 0, NULL, NULL, tok, &tokn);
    memset(pw, 0, sizeof pw);
    IOServiceClose(c);
    if (kr || tokn == 0 || tokn > 32) { memset(tok, 0, sizeof tok); return 4; }

    const unsigned char *p = tok;
    size_t left = tokn;
    while (left) {
        ssize_t w = write(1, p, left);
        if (w < 0 && errno == EINTR) continue;
        if (w <= 0) { memset(tok, 0, sizeof tok); return 5; }
        p += w;
        left -= (size_t)w;
    }
    memset(tok, 0, sizeof tok);
    return 0;
}
