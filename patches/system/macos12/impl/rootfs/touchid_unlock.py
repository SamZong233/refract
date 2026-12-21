"""屏幕锁定时不锁用户钥匙包，Touch ID 才能解锁。

loginwindow 的 -[LWKeybagSupport lockKeybagForScreenLock:] 在锁屏时调 MKBLockDeviceNow/MKBLockDevice(NULL)，
把用户 501 的钥匙包锁掉。Touch ID 匹配成功后 loginwindow 走 PAM（pam_localauthentication → pam_aks），
pam_aks 起 LocalAuthentication 的 lastatus 查钥匙包状态：锁着就退出码 1，PAM_AUTH_ERR（9），界面报"密码错误"。
真 Mac 的 sepOS 匹配成功会直接在 SEP 里解开用户包；A8X 的 iOS sepOS 只会解设备包，解不开 macOS 按用户建的包，
所以锁了就只能输密码。这里把两处 MKBLock 调用换成"返回 0（成功）"，锁屏不再锁钥匙包。

代价（审计 D4，设计如此）：锁屏后用户包仍是解开的，设备包口令又明文存在 /private/var/db/refract-kbtoken，
checkm8 设备的启动链也无法保护，拿到设备的人能读出 Data——这台机器的 macOS 不提供数据静态保护。
"""
import struct

BASE = 0x100000000
SITES = (
    (0x100064CA4, 0x940168CF, 0x52800000),   # bl _MKBLockDeviceNow → mov w0, #0
    (0x100064D50, 0x940168A0, 0x52800000),   # bl _MKBLockDevice → mov w0, #0
)


def loginwindow(data):
    for va, old, new in SITES:
        at = va - BASE
        if struct.unpack_from("<I", data, at)[0] != old:
            raise ValueError("loginwindow 不是 21G115 版本")
        struct.pack_into("<I", data, at, new)


FIXUPS = {"System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow": loginwindow}
