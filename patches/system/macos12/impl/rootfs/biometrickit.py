"""biometrickitd 配 iOS 的 SEP 固件：Touch ID 设备列表。

macOS 的 biometrickitd 按 SEP 报的 Mesa 通信协议版本（_commProtocolVersion）决定设备列表怎么来：
≤1 时本地造一项内置传感器，>1 时发 GetBioDeviceList（SEP 命令 0x7c，Mac 才有，管 Touch ID 键盘配件）。
iOS 的 SEP 报的版本 >1 却不认 0x7c（kIOReturnBadArgument），配件列表为空；
触控 ID 面板的显示检测（TouchID.prefPane 的 AllowPasswordPref）没配件、没指纹就判"不显示"。
内置传感器本来就只有一个，-[BiometricKitXPCServerMesa performGetBioDeviceListCommand:] 一律走本地那支。

xART：macOS 的 Mesa 子类用 SEP 命令问 xART 是否可用（performIsXARTAvailableCommand:，Mac 才有），
iOS 的 SEP 不认（e00002c2）就当不可用；iOS 的 libBKDM1 不覆盖，基类 BiometricKitXPCServer 直接返回 YES。
这里同样直接给可用：*available = 1，返回 0。

catacomb（指纹模板存档）：macOS 子类的 loadCatacomb / saveCatacomb / saveCatacombForIdentity: 编译期走 MU 命令
（GetCatacombState 60、61–64、80），A8X 的 iOS sepOS 不实现 MU catacomb（回 22 / 0x101，录入失败）。
原机 iPadOS 15 实测全程走 SU（PrepareSaveCatacombSU 6 → CompleteSaveCatacombSU 7 → ConfirmSaveCatacombSU 28），
macOS 的 biometrickitd 里有 SU 方法（restoreTemplateListSU / saveTemplateListSU:）但没被引用，这里把三处改成调它们。
代价：SU 只存 uid 501 的身份（TemplateList.cat，root home 的 Library/Catacomb），其他账户的指纹不可靠。

录入命令（EnrollMode 3，版本 2，68 字节）：macOS 在末尾 20 字节填 [op deviceGroup]（配件组，上面本地造的那项），
iOS 的 libBKDM1 这 20 字节恒为 0（内置传感器）。SEP 见到非 0 的组回 0x101，这里同样清零。

解锁状态（GetSKSLockState，Mesa 命令 39）：BKDevice 的 extendedLockoutState 要 SEP 状态的位 3（0x8，解锁令牌在）
和位 9（0x200）同时置位才算"没有锁定"，缺一位就报 LAErrorBiometryLockout -8"Token for device unlock has expired"，
loginwindow 提示"需要密码以启用 Touch ID"。iOS 的 sepOS 只在设备钥匙包有口令时给这两位，而 macOS 的设备包无口令，
所以 A8X 上位 9 永远缺。这里保留 SEP 回的真实状态，只补上位 9（orr #0x200）：令牌在（位 3）且没有锁定位时是 0x208（无锁定）；
令牌丢了（位 3 空）或 SEP 真的锁定（0x02/0x04/0x10/0x40/0x100 任一位，连续输错进入）时如实上报，
loginwindow 就会显示"您必须输入密码才能启用触控ID"并停止重试，而不是静默地一直失败。令牌由 kbtoken 看门狗补发、锁定在密码解锁后复位。
kbtoken 没开（双系统默认）时设备包无口令，位 3 永远缺：同一条路径让 Touch ID 解锁干净地退回密码，不会反复报错。
固定成常量时这些信息全被盖掉，界面没有任何提示。
"""
import struct

BASE = 0x100000000
SITES = (
    (0x10004F730, 0x54000328, 0xD503201F),   # b.hi 发 SEP 命令那支 → nop
    # -[BiometricKitXPCServerMesa performIsXARTAvailableCommand:]（x2 = _Bool *available）
    (0x10005498C, 0xD503237F, 0x52800028),   # pacibsp → mov w8, #1
    (0x100054990, 0xD10243FF, 0x39000048),   # sub sp, sp, #0x90 → strb w8, [x2]
    (0x100054994, 0xA9055FF8, 0x52800000),   # stp → mov w0, #0
    (0x100054998, 0xA90657F6, 0xD65F03C0),   # stp → ret
    # loadCatacomb → restoreTemplateListSU；成功后 syncTemplateListForUser:-1
    (0x10004E2F4, 0x582F2D21, 0x582E24A1),
    (0x10004E2FC, 0x360000E0, 0xAA0003F4),
    (0x10004E300, 0xD503201F, 0x35000360),
    (0x10004E304, 0x582F07A1, 0x582F20A1),
    (0x10004E30C, 0x94008C9F, 0x12800002),
    (0x10004E310, 0x52800014, 0x94008C9E),
    (0x10004E314, 0x1400000A, 0x52800014),
    (0x10004E318, 0xD503201F, 0x14000009),
    # saveCatacomb → [self saveTemplateListSU:0]
    (0x10004DEB8, 0x582F9D88, 0xAA1303E0),
    (0x10004DEBC, 0xA90023F3, 0x52800002),
    (0x10004DEC4, 0x582F27E1, 0x582E4661),
    (0x10004DEC8, 0x910003E0, 0xD503201F),
    (0x10004DECC, 0x94008DB3, 0x94008DAF),
    # saveCatacombForIdentity: → [self saveTemplateListSU:1]
    (0x10004DEF4, 0x582F9BA8, 0x52800022),
    (0x10004DEF8, 0xA90023E0, 0xD503201F),
    (0x10004DF00, 0x582F4D01, 0x582E4481),
    (0x10004DF04, 0x910003E0, 0xD503201F),
    (0x10004DF08, 0x94008DA4, 0x94008DA0),
    # -[BiometricKitXPCServerMesa performEnrollCommand:]：deviceGroup 那 20 字节改为全 0
    (0x100034F48, 0x583B96C1, 0x6F00E400),   # ldr x1, deviceGroup → movi v0.2d, #0
    (0x100034F4C, 0xAA1303E0, 0xD503201F),   # mov x0, x19 → nop
    (0x100034F50, 0x9400F18E, 0xD503201F),   # bl objc_msgSend → nop
    (0x100034F54, 0xB9401008, 0xD503201F),   # ldr w8, [x0, #0x10] → nop
    (0x100034F58, 0x3DC00000, 0xD503201F),   # ldr q0, [x0] → nop
    (0x100034F60, 0xB90053E8, 0xB90053FF),   # str w8, [sp, #0x50] → str wzr
    # -[BiometricKitXPCServerMesa performGetSKSLockStateCommand:outState:]：SEP 回的状态补上位 9（0x200）再存出
    # 原三条 cbz x20 / ldr w8,[sp,#0x10] / str w8,[x20]：去掉输出指针空检查（调用方都传局部变量），腾出一格放 orr
    (0x100054760, 0xB4000074, 0xB94013E8),   # cbz x20, … → ldr w8, [sp, #0x10]
    (0x100054764, 0xB94013E8, 0x32170108),   # ldr w8, [sp, #0x10] → orr w8, w8, #0x200
)


def biometrickitd(data):
    for va, old, new in SITES:
        at = va - BASE
        if struct.unpack_from("<I", data, at)[0] != old:
            raise ValueError("biometrickitd 不是 21G115 版本")
        struct.pack_into("<I", data, at, new)


FIXUPS = {"usr/libexec/biometrickitd": biometrickitd}
