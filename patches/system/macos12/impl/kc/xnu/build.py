"""把 iOS 内核裁掉的 xnu 功能编回宿主：审计会话（audit_session.c）、setuid 可执行文件（setuid.c）、
csrctl（csr.c）、
identitysvc（identitysvc.c）、
macOS 有而 iOS 没编的 sysctl 节点（sysctl_compat.c）、sendfile（sendfile.c）、
SysV IPC 信号量/消息队列/共享内存（sysv_*.c）、GPU 加速器 macOS→iOS 协议翻译（iogpu_compat.c；脏区环槽位在 shared client 释放、进程退出/exec 时回收）、IOMFB swap 记录 0x320→0x318（hooks.S hk_clcd_swap）、
ADBE0 当前数字输出模式：getBlock 块 0x3f 读、setDigitalOutMode 设（hooks.S hk_adbe_getblock/setmode）。

代码放 __PLK_TEXT_EXEC 空闲区，可变状态放 __DATA 段尾（__bss 之后到段末的空闲页内空间）。
宿主相关的挂钩点、寄存器、内部函数由设备层的 sites 模块给出（见 patches/device/<设备>/macos12）；
sysent 与 posix_spawn 端口动作跳转表按特征定位（syscalls.py）。
"""
import json
import struct
from pathlib import Path

from patches.lib import kcc
from patches.lib.cave import allocate_prelink, allocate_section_padding
from patches.lib.kernel import Kernel
from patches.system.macos12.impl.kc.syscalls import ENTRY, spawn_port_actions, sysent

HERE = Path(__file__).parent
NOP = 0xd503201f
SYSCALLS = {351: "refract_audit_auditon", 353: "refract_audit_getauid", 354: "refract_audit_setauid",
            357: "refract_audit_getaudit_addr", 358: "refract_audit_setaudit_addr",
            428: "refract_audit_session_self", 429: "refract_audit_session_join",
            432: "refract_audit_session_port", 483: "refract_csrctl", 293: "refract_identitysvc",
            337: "refract_sendfile",
            251: "refract_semsys", 254: "refract_semctl", 255: "refract_semget", 256: "refract_semop",
            252: "refract_msgsys", 258: "refract_msgctl", 259: "refract_msgget", 260: "refract_msgsnd",
            261: "refract_msgrcv", 418: "refract_msgsnd_nocancel", 419: "refract_msgrcv_nocancel",
            253: "refract_shmsys", 262: "refract_shmat", 263: "refract_shmctl", 264: "refract_shmdt",
            265: "refract_shmget"}
ARGS = {483: (3, 12), 293: (2, 8), 337: (6, 28),
        251: (5, 20), 252: (5, 20), 254: (4, 16), 255: (3, 12), 256: (3, 12), 258: (3, 12),
        259: (2, 8), 260: (4, 16), 261: (5, 20), 418: (4, 16), 419: (5, 20),
        253: (4, 16), 262: (3, 12), 263: (3, 12), 264: (1, 4), 265: (3, 12)}
RETTYPE = {261: 6, 419: 6, 262: 4}                 # sy_return_type（表项 +16）：SSIZE_T=6，ADDR_T=4；桩是 INT                       # iOS 表项是 ENOSYS 桩，参数个数/字节为 0：(sy_narg, sy_arg_bytes)
PSPA_AU_SESSION = 2


def _b(pc, target):
    delta = target - pc
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError(f"branch out of range: {pc:#x}->{target:#x}")
    return 0x14000000 | ((delta >> 2) & 0x3ffffff)


def _word(kernel, va):
    return struct.unpack_from("<I", kernel.data, kernel.offset(va, 4))[0]


def data_slack(kernel):
    seg = next(s for s in kernel.segs if s["name"] == "__DATA")
    start = (max(s["addr"] + s["size"] for s in seg["sections"]) + 15) & ~15
    return start, seg["vm"] + seg["vs"] - start


def build(input_path, output_dir, sites):
    work = Path(output_dir)
    work.mkdir(parents=True, exist_ok=True)
    kernel = Kernel(input_path)
    if sites.KERNEL_VERSION not in kernel.data:
        raise ValueError("宿主内核版本与挂钩点表不符")
    for name, s in sites.SITES.items():
        got = tuple(_word(kernel, s["site"] + 4 * i) for i in range(len(s["words"])))
        if got != s["words"]:
            raise ValueError(f"挂钩点 {name} @ {s['site']:#x} 原指令不符")
    for name, (va, old, _) in sites.WORDS.items():
        if _word(kernel, va) != old:
            raise ValueError(f"{name} @ {va:#x} 原指令不符")
    for name, (va, old) in getattr(sites, "QWORDS", {}).items():   # 只核对的数据（如 vtable 槽），不改
        if struct.unpack_from("<Q", kernel.data, kernel.offset(va, 8))[0] != old:
            raise ValueError(f"{name} @ {va:#x} 原值不符")
    sp = sites.SPAWN
    for key in ("next", "done"):
        if _word(kernel, sp[key]) != sp[f"{key}_word"]:
            raise ValueError(f"posix_spawn {key} 原指令不符")

    symbols = {k.lstrip("_"): v for k, v in kernel.symbols().items()}
    symbols.update(sites.SYMBOLS)
    objs = kcc.compile_sources([HERE / "audit_session.c", HERE / "setuid.c", HERE / "csr.c", HERE / "identitysvc.c", HERE / "sysctl_compat.c", HERE / "bootstate.c",
                                 HERE / "sendfile.c", HERE / "sysv_ipc.c", HERE / "sysv_sem.c", HERE / "sysv_msg.c",
                                 HERE / "sysv_shm.c", HERE / "iogpu_compat.c", HERE / "hooks.S"], work, defines=sites.DEFINES)
    data_base, room = data_slack(kernel)
    # refract_audit_startup 首次运行时把 [refract_data_start, refract_data_end) 整体清零（段尾开机内容不保证）
    symbols.update(refract_data_start=data_base, refract_data_end=data_base)
    code, data_size, _ = kcc.link(objs, 0xfffffff000000000, data_base, symbols)
    if data_size > room:
        raise ValueError(f"可写状态 {data_size:#x} 字节放不进 __DATA 段尾（{room:#x}）")
    symbols["refract_data_end"] = data_base + data_size
    try:
        base = allocate_prelink(kernel, len(code))
    except ValueError:                      # __PLK_TEXT_EXEC 空隙不够：__hib_text 与 __text 之间的填充
        base = allocate_section_padding(kernel, len(code))
    code, size_again, labels = kcc.link(objs, base, data_base, symbols)
    if size_again != data_size:
        raise ValueError("两次链接的可写区大小不一致")
    labels = {k.lstrip("_"): v for k, v in labels.items()}

    def put(label, word):
        at = labels[label] - base
        if struct.unpack_from("<I", code, at)[0] != NOP:
            raise ValueError(f"占位 {label} 不是 NOP")
        struct.pack_into("<I", code, at, word)

    data = bytearray(kernel.data)
    report = dict(cave=hex(base), code_size=len(code), data=hex(data_base), data_size=data_size, sites={})
    for name, s in sites.SITES.items():
        stub, site = labels[f"hk_{name}"], s["site"]
        if s["replay"]:
            put(f"hk_{name}_orig", s["words"][0])
            put(f"hk_{name}_back", _b(labels[f"hk_{name}_back"], site + 4))
        else:
            put(f"hk_{name}_back", _b(labels[f"hk_{name}_back"], site + 4 * len(s["words"])))
        struct.pack_into("<I", data, kernel.offset(site, 4), _b(site, stub))
        report["sites"][name] = hex(site)

    for name, (va, _, new) in sites.WORDS.items():
        struct.pack_into("<I", data, kernel.offset(va, 4), new)
    report["words"] = {name: hex(va) for name, (va, _, _) in sites.WORDS.items()}

    put("hk_spawn_next", _b(labels["hk_spawn_next"], sp["next"]))
    put("hk_spawn_done", _b(labels["hk_spawn_done"], sp["done"]))
    table, call = sysent(kernel)
    switch = spawn_port_actions(kernel, call)
    if _word(kernel, sp["restore"]) != sp["restore_word"]:
        raise ValueError("posix_spawn 出错路径的 x24 恢复指令不符")
    rel = labels["hk_spawn"] - switch["base"]
    struct.pack_into("<i", data, kernel.offset(switch["table"] + 4 * PSPA_AU_SESSION, 4), rel)
    # 第一遍预校验表：type 2 原本落进 default（EINVAL），先于上面的分发表，不改的话 hk_spawn 根本走不到
    pre = lambda i: struct.unpack_from("<i", kernel.data, kernel.offset(sp["precheck_table"] + 4 * i, 4))[0]
    if pre(0) != pre(1) or sp["precheck_base"] + pre(PSPA_AU_SESSION) != sp["done"]:
        raise ValueError("posix_spawn 端口动作预校验表与预期不符")
    struct.pack_into("<i", data, kernel.offset(sp["precheck_table"] + 4 * PSPA_AU_SESSION, 4), pre(0))
    report["spawn"] = dict(table=hex(switch["table"]), stub=hex(labels["hk_spawn"]), precheck=hex(sp["precheck_table"]))

    for nr, label in SYSCALLS.items():
        struct.pack_into("<Q", data, kernel.offset(table + nr * ENTRY, 8), labels[label])
        if nr in ARGS:
            struct.pack_into("<hH", data, kernel.offset(table + nr * ENTRY + 20, 4), *ARGS[nr])
        if nr in RETTYPE:
            struct.pack_into("<i", data, kernel.offset(table + nr * ENTRY + 16, 4), RETTYPE[nr])
    report["sysent"] = {nr: hex(labels[label]) for nr, label in SYSCALLS.items()}

    off = kernel.offset(base, len(code))
    data[off:off + len(code)] = code
    out = work / "kc.xnu.raw"
    out.write_bytes(data)
    report["output_kernel"] = str(out)
    (work / "xnu.json").write_text(json.dumps(report, indent=2) + "\n")
    return report
