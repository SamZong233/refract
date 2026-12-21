// 电量计插件（iPadOS AppleHDQGasGaugeHID）顶替 libSystem 用：re-export macOS 的 libSystem，
// 补 iOS 独有的 OSThermalNotificationCurrentLevel（macOS 没有，插件 dlopen 失败、没人读电量计）。
//
// iOS 的实现读 Darwin 通知 com.apple.system.thermalstatus 的状态（由 thermalmonitord 写，值是
// OSThermalNotificationLevel：0 Normal、1/3 限手电、2/4/6 限背光、8 终止 App、9 需要重启…）。这里照读：
// 将来移植了 iPadOS 的 thermalmonitord（或别的热管理进程写这个键），插件就拿到真实等级。
// 没人写时退到 macOS 的热压力 com.apple.system.thermalpressurelevel（0 nominal、1 moderate、2 heavy、
// 3 trapping、4 sleeping），按 iOS 刻度保守换算；两边都没人写时状态是 0，即 Normal——与原来的恒报 0 相同。
#include <notify.h>
#include <pthread.h>
#include <stdint.h>

#ifndef NOTIFY_TOKEN_INVALID
#define NOTIFY_TOKEN_INVALID (-1)
#endif

static int ios_token = NOTIFY_TOKEN_INVALID, mac_token = NOTIFY_TOKEN_INVALID;
static pthread_once_t once = PTHREAD_ONCE_INIT;

static void setup(void) {
    if (notify_register_check("com.apple.system.thermalstatus", &ios_token) != NOTIFY_STATUS_OK)
        ios_token = NOTIFY_TOKEN_INVALID;
    if (notify_register_check("com.apple.system.thermalpressurelevel", &mac_token) != NOTIFY_STATUS_OK)
        mac_token = NOTIFY_TOKEN_INVALID;
}

int OSThermalNotificationCurrentLevel(void) {
    pthread_once(&once, setup);
    uint64_t state = 0;
    if (ios_token != NOTIFY_TOKEN_INVALID && notify_get_state(ios_token, &state) == NOTIFY_STATUS_OK && state)
        return (int)state;
    // macOS 热压力 → iOS 等级：moderate → 2（背光 70%）、heavy → 4（背光 50%）、trapping/sleeping → 8（终止 App）
    static const int map[] = {0, 2, 4, 8, 8};
    if (mac_token != NOTIFY_TOKEN_INVALID && notify_get_state(mac_token, &state) == NOTIFY_STATUS_OK)
        return state < sizeof map / sizeof *map ? map[state] : 4;     // 不认识的值不按最重处理
    return 0;
}
