"""横屏当 0°：SkyLight 内部按 90° 合成，对外报 0°；CA 不再自己转。

macOS 里旋转合成内容的是 SkyLight（显示对象 +0x490 的内部角度，is_rotated 交换宽高、合成变换、
指针换算都读它），CA 的内部方向只跟着 SkyLight 推的 setOrientation: 走。上机实测：只让 CA 把横屏当原生方向
（native=3、内部方向 1）时，SkyLight 仍按 0° 合成，画面不转；旧方案 SLS 转 90 完全正确。
所以内部状态保持旧方案（内部 90，模式表面板原生 1536x2048，SkyLight 自己交换成 2048x1536），
只在三个对外边界换算：
- E1 上报（显示状态记录的旋转字段，CGDisplayRotation / 显示器偏好读它）：上报 = (内部 - 90) mod 360；
- E2 客户端设置（SLSSetDisplayRotation 服务端入口）：内部 = 传入 + 90（setter 自己 mod 360）；
- E3 开机：没有覆盖值和持久化值（读到 0）时用 90，setter 随即推 setOrientation:rotate90 给 CA。
持久化存取的都是内部值，开机不会叠加；代价是内部 0（对外 270）开机时等同"没存过"，回到对外 0。
默认分辨率：SkyLight 按面板原生方向的物理宽判小屏，竖放面板宽不到 6.5 英寸被当成小屏（72 dpi，默认原生 1x），
同样是"面板原生竖放"带来的，这里一并改（见 SKYLIGHT 里的条目）。
CA 那边：IOMFB 显示构造函数原本问 MobileGestalt main-screen-orientation（DT display-rotation 换算）当原生方向，
WindowServer 里取值不稳定（实测为 0）；这里固定为 0，API 方向即内部方向，和旧方案一致。
开机默认角度取 ipados.DISPLAY_ROTATION（与 iBEC 写的 DT display-rotation、触摸插件的开机换算同出一处），
只允许横屏两向：E1/E2 的 ±90 按"横屏为原生"换算，竖屏开机会和对外角度对不上。
"""
from patches.device.t7001.macos12.impl.rootfs.ipados import DISPLAY_ROTATION
from patches.lib.dyld_cache import patch_words

if DISPLAY_ROTATION not in (90, 270):
    raise ValueError(f"DISPLAY_ROTATION 只能是 90 或 270，现在是 {DISPLAY_ROTATION}")

NOP = 0xD503201F
MOV_W8_0 = 0x52800008
MOV_W1_BOOT = 0x52800001 | DISPLAY_ROTATION << 5      # mov w1, #DISPLAY_ROTATION（90 时即原来的 0x52800B41）

CA = (
    # 构造函数：native 存 0、内部方向写 (-0)&3=0，保留原代码置的 0x2000000 位；type 1/2 走原跳过分支
    (0x18734698C, 0x54000203, 0x54000063),   # b.lo → 合流点 0x187346998
    (0x187346990, 0x1E22C000, MOV_W8_0),     # mov w8, #0
    (0x187346994, 0xF0000FC8, 0xB909D268),   # str w8, [x19, #0x9d0]
    (0x187346998, 0xFD438501, 0xB949D268),   # 合流点：ldr w8, [x19, #0x9d0]
    (0x18734699C, 0xF0000FC8, 0xB941DA69),   # ldr w9, [x19, #0x1d8]
    (0x1873469A0, 0xFD438902, 0x4B0803E8),   # neg w8, w8
    (0x1873469A4, 0x1F420400, 0x32070129),   # orr w9, w9, #0x2000000
    (0x1873469A8, 0x1E624000, 0x33000509),   # bfxil w9, w8, #0, #2
    (0x1873469AC, 0x90000FE8, 0xB901DA69),   # str w9, [x19, #0x1d8]
    *((0x1873469B0 + 4 * i, old, NOP) for i, old in enumerate(
        (0xBD406501, 0x1E210800, 0x9E240008, 0x51000509, 0x71000D3F, 0x1A9F3108, 0xB909D268, 0xB941DA68,
         0x32070108, 0xB901DA68))),
    # 内部方向 ↔ API 两个换算函数：native 读 +0x9d0 改成常量 0
    (0x187344F80, 0xB949D008, MOV_W8_0),
    (0x187344FB8, 0xB949D008, MOV_W8_0),
)

SKYLIGHT = (
    # E1 上报：序列化显示状态时取旋转（槽 0x580）后减 90 再 mod 360；用改写后空出的 PAC 序列位置
    (0x18565D38C, 0xD503201F, 0xD280B011),   # mov x17, #0x580
    (0x18565D390, 0xD280B011, 0x8B110210),   # add x16, x16, x17
    (0x18565D394, 0x8B110210, 0xF9400208),   # ldr x8, [x16]
    (0x18565D398, 0xF9400208, 0xAA1403E0),   # mov x0, x20
    (0x18565D39C, 0xAA1003E9, 0xD63F0100),   # blr x8
    (0x18565D3A0, 0xAA1403E0, 0x71016815),   # subs w21, w0, #90
    (0x18565D3A4, 0xAA0903F1, 0x1105A2A9),   # add w9, w21, #360
    (0x18565D3A8, 0xF2FBAB31, 0x1A954135),   # csel w21, w9, w21, mi
    (0x18565D3AC, 0xD63F0100, NOP),
    (0x18565D3B0, 0xAA0003F5, NOP),
    # E2 客户端设置：内部 = 传入 + 90
    (0x185656718, 0xAA1303E1, 0x11016A61),   # add w1, w19, #90
    # 默认分辨率（WS::Displays::GenerateModeListForDisplay）：面板物理宽（按面板原生方向）不超过 6.5 英寸时当小屏，
    # 按 72 dpi 选默认档 → 原生 1x。面板原生竖放，宽 148 mm = 5.83 英寸，被误判；改成一律按实际 ppi：
    # 目标 = 原生 264 ppi 的一半 → 1024×768，点宽相同时取像素多的 → 2x（显示器偏好的"默认"）
    (0x18551C470, 0x5400016D, NOP),          # fcmp 物理宽, 6.5; b.le 小屏分支 → nop
    # E3 开机默认 DISPLAY_ROTATION：汇合点前移到 0x1856527b4，四个跳转改指它
    (0x185652738, 0x37000420, 0x370003E0),   # tbnz w0, #0 → 0x1856527b4
    (0x185652748, 0xB4000388, 0xB4000368),   # cbz x8 → 0x1856527b4
    (0x185652750, 0xB4000360, 0xB4000320),   # cbz x0 → 0x1856527b4
    (0x1856527A8, 0xB40000B4, 0xB4000074),   # cbz x20 → 0x1856527b4
    (0x1856527B4, 0x14000002, 0xB85203A1),   # ldur w1, [x29, #-0xe0]
    (0x1856527B8, 0xB81203BF, 0x35000041),   # cbnz w1, 0x1856527c0
    (0x1856527BC, 0xB85203A1, MOV_W1_BOOT),  # mov w1, #DISPLAY_ROTATION
)

SITES = CA + SKYLIGHT


def apply(paths):
    return patch_words(paths, SITES)
