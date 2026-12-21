"""apple80211 ioctl（SIOCGA80211/SIOCSA80211）的权限按 macOS 的分工：读（GET）谁都能发，写（SET）要 root。

iOS 的 IO80211Family 只放行带 com.apple.wlan.authentication 的进程（root 也不行，返回 EACCES）。macOS 上
CoreWLAN/Apple80211 由各应用进程直接发 GET（Setup Assistant、系统设置、菜单栏），Apple80211GetIfListCopy 对每块
网卡探一次 ioctl，全被拒就报 -3903（没有 Wi-Fi 网卡）；关电、断开、关联、信道/国家码/功率、建 AWDL/P2P 接口这些
SET 在 macOS 上只有 root 的 airportd 发，普通进程发了内核回 EPERM。早先把权限检查整个改成恒真，任何进程（含沙盒里的、
非 root 的）都能发 SET，直接打进 iOS 驱动的参数解析，这里收回来。

权限检查函数 CHECK 没有参数（各 ioctl 入口共用；iPadOS 15.8.8 19H422 J81 内核）：
    p = proc_self(); if (!p) return 1;
    ok = 1; if (AMFI 查 p 的 entitlement "com.apple.wlan.authentication" 出错 || !ok) ok = (proc_pid(p) == 0);
    proc_rele(p); return ok;
1. 兜底那次 bl proc_pid（经桩，GOT 里是 _proc_pid）换成 bl _proc_suser：proc_suser(p) 是 root 时返回 0，于是
   CHECK = 有 entitlement 或 euid 为 0（内核线程也是 root，原来放行的 pid 0 照样放行）。
2. 三个带 ioctl 命令字的调用点把 bl CHECK 换成 bl 各自的 cave：命令是 SIOCGA80211 一族（'i' 201、带 IOC_OUT 位，
   尺寸 0x20/0x28/0x30 不论）直接返回 1，其余 b CHECK。命令字在调用者的被调用者保存寄存器里（x20/x20/x21），
   调用点 1、3 后面按 64 位比较命令字，高 32 位不为 0 时不当 GET；调用点 2 的命令字是 32 位参数（后面 cmp w20），
   高 32 位可能是垃圾，只看低 32 位。cave 只用 x16/x17（调用点本来就是 bl，x0-x18 随便改）。
另有一个调用 CHECK 的包装函数（0xfffffff0062319a0，没有带命令字，内核里也找不到对它的引用），只吃到第 1 条：
entitlement 或 root。
"""
import struct

from core.patch import Patch
from patches.lib.cave import allocate_prelink
from patches.lib.kernel import Kernel

CHECK = 0xfffffff00620b084
CHECK_HEAD = (0xD100C3FF, 0xA9014FF4)               # sub sp, sp, #0x30; stp x20, x19, [sp, #0x10]
ENT_NAME = 0xfffffff0056d209f                       # 原始内核里 CHECK 的 adrp/add 取的 entitlement 名（仅作说明）
ENT_TEXT = b"com.apple.wlan.authentication\0"
# 字符串在 IO80211Family 的 __cstring（__PRELINK_TEXT 内）；kc.macos_kextport 扩容会把 __PRELINK_TEXT 整段下移，
# 所以不能按固定地址读，改为从 CHECK 里的 adrp+add 解码出实际引用的地址再核对内容。
ENT_SCAN_WORDS = 32                                 # 在 CHECK 开头这么多条指令里找 adrp+add
FALLBACK = 0xfffffff00620b0dc                       # bl proc_pid 桩；后两条 cmp w0, #0; cset w8, eq
FALLBACK_WORDS = (0x9403221B, 0x7100001F, 0x1A9F17E8)
PROC_PID_GOT = 0xfffffff006e8b778                   # 那个桩取的 GOT 项，应当是 _proc_pid
# (调用点, 命令字寄存器, 是否按 64 位看, (相对调用点的偏移, 原指令) 用来核对命令字确实在那个寄存器)
SITES = (
    (0xfffffff006203310, 20, True, ((-0x2c, 0xF9400054),      # ldr x20, [x2]
                                    (4, 0x370000E0),          # tbnz w0, #0, 放行
                                    (0x34, 0xEB08029F))),     # cmp x20, x8（x8 = 0xc02869c9）
    (0xfffffff0062315ac, 20, False, ((-0x28, 0xAA0103F4),     # mov x20, x1
                                     (4, 0x370000E0),         # tbnz w0, #0, 放行
                                     (0x34, 0x6B08029F))),    # cmp w20, w8（w8 = 0xc02869c9）
    (0xfffffff00626c658, 21, True, ((-0x20, 0x926CFAA8),      # and x8, x21, #~0x80000
                                    (4, 0x37000160))),        # tbnz w0, #0, 放行
)
STUB_WORDS = 10                                     # 64 位版的长度；32 位版少两条，按 10 条分配


def _adrp_add_targets(word, pc0, count):
    """CHECK 开头 count 条指令里所有 adrp xN + add xN, xN, #imm 组合指向的地址。"""
    words = [word(pc0 + 4 * i) for i in range(count)]
    found = []
    for i, w in enumerate(words):
        if w & 0x9F000000 != 0x90000000:                                # adrp
            continue
        rd = w & 31
        imm = ((w >> 29) & 3) | (((w >> 5) & 0x7FFFF) << 2)
        if imm & (1 << 20):
            imm -= 1 << 21
        page = ((pc0 + 4 * i) & ~0xFFF) + (imm << 12)
        for j in range(i + 1, min(i + 4, count)):
            v = words[j]
            if v & 0xFF800000 == 0x91000000 and (v >> 5) & 31 == rd and v & 31 == rd:   # add xN, xN, #imm12（sh=0）
                found.append((page + ((v >> 10) & 0xFFF)) & 0xFFFFFFFFFFFFFFFF)
                break
    return found


def _b(pc, target, link=False):
    delta = target - pc
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError(f"跳转超出 ±128MB：{pc:#x} → {target:#x}")
    return (0x94000000 if link else 0x14000000) | ((delta >> 2) & 0x3FFFFFF)


def _stub(pc, reg, wide):
    """返回 cave 指令：GET 一族返回 1，其余 b CHECK。"""
    body = []
    if wide:
        body += [0xD360FC10 | reg << 5, ("cbnz x16", None)]            # lsr x16, xR, #32; cbnz x16, 1f
    body += [0x12003C10 | reg << 5,                                    # and w16, wR, #0xffff
             0x528D3931,                                               # mov w17, #0x69c9（'i' 201）
             0x6B11021F,                                               # cmp w16, w17
             ("b.ne", None),                                           # b.ne 1f
             ("tbz", reg),                                             # tbz wR, #30, 1f（不带 IOC_OUT）
             0x52800020,                                               # mov w0, #1
             0xD65F03C0]                                               # ret
    tail = 4 * len(body)                                               # 1: b CHECK
    words = []
    for i, w in enumerate(body):
        if isinstance(w, tuple):
            imm = (tail - 4 * i) >> 2
            kind, arg = w
            w = {"cbnz x16": 0xB5000010 | (imm & 0x7FFFF) << 5,
                 "b.ne": 0x54000001 | (imm & 0x7FFFF) << 5,
                 "tbz": 0x36F00000 | (imm & 0x3FFF) << 5 | (arg or 0)}[kind]
        words.append(w)
    words.append(_b(pc + tail, CHECK))
    return words


class WlanIoctlOpen(Patch):
    id = "kc.wlan_ioctl_open"
    layer = "kc"
    feature = "macos"
    requires = ("kc.j81_clean",)
    note = "apple80211 ioctl：GET 不要求 wlan entitlement（macOS 应用直接调 CoreWLAN），SET 要 root 或 entitlement"

    def apply(self, ctx, art):
        kernel = Kernel(art)
        data = bytearray(kernel.data)
        word = lambda va: struct.unpack_from("<I", data, kernel.offset(va, 4))[0]
        if tuple(word(CHECK + 4 * i) for i in range(2)) != CHECK_HEAD:
            raise ValueError("IO80211 ioctl 权限检查函数变化")
        ents = []
        for va in _adrp_add_targets(word, CHECK, ENT_SCAN_WORDS):
            try:
                if kernel.read(va, len(ENT_TEXT)) == ENT_TEXT:
                    ents.append(va)
            except ValueError:
                pass
        if len(ents) != 1:
            raise ValueError(f"IO80211 ioctl 权限检查查的 entitlement 变化（CHECK 里指向 {ENT_TEXT[:-1].decode()} 的引用有 {len(ents)} 处）")
        if tuple(word(FALLBACK + 4 * i) for i in range(3)) != FALLBACK_WORDS:
            raise ValueError("IO80211 ioctl 权限检查的兜底判断变化")
        symbols = kernel.symbols()
        if "_proc_pid" not in symbols or "_proc_suser" not in symbols:
            raise ValueError("内核缺符号 _proc_pid / _proc_suser")
        if struct.unpack_from("<Q", data, kernel.offset(PROC_PID_GOT, 8))[0] != symbols["_proc_pid"]:
            raise ValueError("IO80211 权限检查兜底调的不是 proc_pid")
        for site, reg, wide, context in SITES:
            if word(site) != _b(site, CHECK, link=True):
                raise ValueError(f"IO80211 ioctl 调用点 {site:#x} 不是 bl 权限检查")
            for delta, old in context:
                if word(site + delta) != old:
                    raise ValueError(f"IO80211 ioctl 调用点 {site:#x}{delta:+#x} 指令变化（命令字寄存器对不上）")

        struct.pack_into("<I", data, kernel.offset(FALLBACK, 4), _b(FALLBACK, symbols["_proc_suser"], link=True))
        cave = allocate_prelink(kernel, 4 * STUB_WORDS * len(SITES), near=CHECK, reach=1 << 27)
        for n, (site, reg, wide, _) in enumerate(SITES):
            pc = cave + 4 * STUB_WORDS * n
            stub = _stub(pc, reg, wide)
            off = kernel.offset(pc, 4 * len(stub))
            data[off:off + 4 * len(stub)] = struct.pack(f"<{len(stub)}I", *stub)
            struct.pack_into("<I", data, kernel.offset(site, 4), _b(site, pc, link=True))
        out = ctx.wk("kc.wlan-ioctl-open.raw")
        with open(out, "wb") as f:
            f.write(data)
        return out
