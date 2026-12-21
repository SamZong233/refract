"""N56 音频：整套用 iOS 15（19H422 J96）的音频栈，编解码器 CS42L67 用我们 15 的适配版。

为什么不用 8 Plus 16 的中间层：16 的 AppleEmbeddedAudio 相对 15 改了布局（440→448 字节、340→341 槽，
[0xc0,0x160) 的字段前移 8、0x160 起后移 8，槽 331/332 挪到 180/181 并新增 182），CS42L67（12 代码按 15 ABI 适配）
和 CS35L19（只有 15 原生 550.3）要逐条改 this 字段与虚调用，其中大量是对兄弟音频对象的调用，类型无法静态确定。
15 整栈在 15 上已在 N56 出声，栈内 ABI 天然一致；与 16 内核侧的边界逐类核对过：
  IOService/OSObject/IOUserClient/IOEventSource、IOAudio2Device/UserClient、AppleARMIIS*（AppleIISController）、
  AppleARMIICController/AppleARMFunction、IOMikeyBus* —— 大小与槽数 15/16 完全一致；
  IOHIDDevice 16 在末尾多 2 槽（205/206，handleReport 系列的新虚函数），IOHIDEventService 多 1 槽（217）。
IOHIDDevice 的处理：16 里没有任何类覆写 205/206（构建时复核），而 15 的按键/Mikey 类（AppleCSEmbeddedAudio、
CS42L81/CS42L67 的 Mikey）在 15 布局下这两个位置是自己的方法。IOHIDFamily 里以"任意 HID 设备"为接收者调 205/206 的
只有 4 处（槽 189/190 两个 handleReport 转发、一处报告投递路径、IOHIDLibUserClient 外部方法），把这 4 处的
虚调用改成直接取 IOHIDDevice 的实现（adr），15 的类就不必改 vtable 和代码。其余调 205/206 的 3 处在 15 里就同样
调这两个槽，接收者不是 IOHIDDevice，不动。
IOMikeyBusFamily 用 8 Plus 16 的（类与 15 一致，IOMikeyBusHIDDevice 已是 16 布局且未覆写 205/206）。

施主：在原版 J96 上跑 15 的 CS42L67 适配得到的 KC（除 CS42L67 本身和 plist 外与 J96 逐字节相同），所以栈内各 kext
共用一个施主，后移植的对先移植的引用按布局精确映射。15/16 同名 kext 的外部引用，resolver 判 ambiguous 的按
transplant.align（函数序列对齐）补。
Lightning 配件（MikeyBus）：
  AppleEmbeddedMikeyBus 用 8 Plus 16 的——它的父类全在 16 内核侧（IOAccessoryManager/AppleTriStar/IOMikeyBusFamily/
  IOAudio2Family，不引用 AppleEmbeddedAudio/AppleCSEmbeddedAudio），且已是 16 布局（IOPort 456→544，底座类整体 +88）；
  类表与 15 逐类相同（只差底座类 +88）。AppleMikeyBusAudio 用 15 的（AppleMikeyBusCSMikey 继承 15 的 AppleCSHTDCodecMikey），
  它对 AppleEmbeddedMikeyBus 只用 AppleCSMikeyBusI2CInterface（144/172，两版一致）。
  AppleCS46L0xButtons 继承 IOHIDEventService：16 在末尾加了槽 217（0x5e89e38），214–216 两版都是空 ret；
  16 里没有类覆写 217，调 217 且接收者可为任意 IOHIDEventService 的只有 IOHIDFamily 0x5e920ec 一处
  （其余 0x6c8 读取的接收者是各自的子类或是导入桩），同样去虚化。
"""
import json
import struct
from pathlib import Path

from patches.lib.kernel import Kernel

from .transplant import align
from .transplant.align import auto_overrides
from .transplant.apply import LEGACY_WEAK, donor_8plus, transplant_kext
from .transplant.core import KC

REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
J96 = REPO / "ipsw/cache/derived/ios15-19H422/j96/kernel.raw"
NATIVE12 = REPO / "ipsw/cache/derived/ios15-19H422/n56/kernel.raw"

FROM_16 = ("com.apple.iokit.IOMikeyBusFamily", "com.apple.driver.AppleEmbeddedMikeyBus")
LATE_16 = {"com.apple.driver.AppleEmbeddedMikeyBus"}   # 依赖 AppleCSEmbeddedAudio，排在 15 栈里它之后
FROM_15 = ("com.apple.driver.AppleEmbeddedAudioLibs", "com.apple.iokit.AppleARMIISAudio",
           "com.apple.driver.AppleEmbeddedAudio", "com.apple.driver.AppleCSEmbeddedAudio",
           "com.apple.driver.AppleCS42L81Audio", "com.apple.driver.AppleCS35L19Amp",
           "com.apple.driver.AppleCS42L67Audio", "com.apple.driver.AppleMikeyBusAudio")
PERSONALITIES = {"com.apple.driver.AppleCS42L81Audio": {"AppleCS42L81Audio": None}}   # 只当库（MikeyBus 父类）

# IOHIDFamily（tvOS 16.6）：(位置, 原指令, 基类, 目标槽)；目标 = 基类该槽的实现
HID_NEW = {"IOHIDDevice": (207, (205, 206)), "IOHIDEventService": (218, (217,))}
HID_SITES = ((0xfffffff005e785a0, 0xf9433507, "IOHIDDevice", 205),   # ldr x7, [x8, #0x668]   IOHIDDevice 槽 189 转发
             (0xfffffff005e785bc, 0xf9433906, "IOHIDDevice", 206),   # ldr x6, [x8, #0x670]   IOHIDDevice 槽 190 转发
             (0xfffffff005e77f20, 0xf9433908, "IOHIDDevice", 206),   # ldr x8, [x8, #0x670]   报告投递（15 同处调槽 190）
             (0xfffffff005e715f4, 0xf9433508, "IOHIDDevice", 205),   # ldr x8, [x8, #0x668]   IOHIDLibUserClient 外部方法 → provider
             (0xfffffff005e920ec, 0xf9436435, "IOHIDEventService", 217))   # ldr x21, [x1, #0x6c8]  this->槽 217


def intermediate(output_dir):
    """15 的 CS42L67 适配跑在原版 J96 上（结果缓存，按输入摘要判断是否重跑）。"""
    from patches.device.t7000.impl.kc.j96.audio import adapt_audio
    out = Path(output_dir) / "c67"
    raw = out / "kc.audio.raw"
    if not raw.exists():
        raw, _ = adapt_audio(J96, NATIVE12, out, j96=J96)
    return Path(raw)


def _adr(pc, target, rd):
    off = target - pc
    if not -(1 << 20) <= off < 1 << 20:
        raise ValueError("adr 超出范围")
    return 0x10000000 | ((off & 3) << 29) | (((off >> 2) & 0x7ffff) << 5) | rd


def hid_devirtualize(path, cache):
    """HID_SITES 改成直接取基类实现；先核对没有 16 类覆写这些新槽。"""
    from patches.device.t7000.impl.kc.j96 import audio_support
    k = Kernel(path)
    data = bytearray(k.data)
    syms = k.symbols()
    rows = {}
    for bundle, info in k.kexts.items():
        if "_PrelinkExecutableLoadAddr" not in info or "_PrelinkInterfaceUUID" in info:
            continue
        if bundle != "com.apple.iokit.IOHIDFamily" and "com.apple.iokit.IOHIDFamily" not in info.get("OSBundleLibraries", {}):
            continue
        audio_support.NATIVE_BUNDLE = bundle
        for r in audio_support.classes(k, syms, bundles=(bundle,)):
            if r["bundle"] == bundle:
                rows[r["metaclass"]] = r
    legacy = set(FROM_15)
    impl, descendants = {}, {}
    for name, (count, slots) in HID_NEW.items():
        base = next(r for r in rows.values() if r["name"] == name)
        if len(base["slots"]) != count:
            raise ValueError(f"{name} 不是 {count} 槽")
        impl[name] = {n: base["slots"][n] for n in slots}

        def descends(r):
            while r:
                if r is base:
                    return True
                r = rows.get(r["parent_meta"])
        mine = [r for r in rows.values() if r is not base and descends(r)]
        descendants[name] = len(mine)
        overriders = [r["name"] for r in mine if r["bundle"] not in legacy and r.get("slots")
                      and any(r["slots"][n] != a for n, a in impl[name].items())]
        if overriders:
            raise ValueError(f"有 16 类覆写了 {name} 新槽，不能去虚化: {overriders}")
    for pc, word, name, slot in HID_SITES:
        off = k.offset(pc, 4)
        if struct.unpack_from("<I", data, off)[0] != word:
            raise ValueError(f"IOHIDFamily {pc:#x} 指令变了")
        struct.pack_into("<I", data, off, _adr(pc, impl[name][slot], word & 31))
    Path(path).write_bytes(data)
    return dict(impl={f"{c}.{n}": hex(a) for c, m in impl.items() for n, a in m.items()},
                sites=[hex(p) for p, *_ in HID_SITES], descendants=descendants)


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    donor15 = intermediate(output_dir)
    current, reports, moved = Path(input_path), {}, []
    plan = [(donor_8plus(), b) for b in FROM_16 if b not in LATE_16] + [(donor15, b) for b in FROM_15]
    at = next(i for i, (_, b) in enumerate(plan) if b == "com.apple.driver.AppleMikeyBusAudio")
    plan[at:at] = [(donor_8plus(), b) for b in FROM_16 if b in LATE_16]
    donors = {d: KC(d, cache) for d in {d for d, _ in plan}}     # 施主不变，类表挂在同一对象上复用
    for donor, bundle in plan:
        out = output_dir / f"kernel.{bundle.rsplit('.', 1)[1]}.raw"
        overrides, left = auto_overrides(donors[donor], KC(current, cache), bundle)
        reports[bundle] = transplant_kext(current, donor, bundle, out, overrides=overrides,
                                          personalities=PERSONALITIES.get(bundle), cache_dir=cache,
                                          moved=list(moved) if donor == donor15 else [], verified_weak=LEGACY_WEAK)
        reports[bundle]["auto_overrides"] = {hex(a): hex(b) for a, b in overrides.items()}
        if donor == donor15:
            moved += reports[bundle]["layout"]
        current = out
    final = output_dir / "kernel.port_audio15.raw"
    final.write_bytes(current.read_bytes())
    hid = hid_devirtualize(final, cache)
    conflicts = [[hex(x) for x in c] for c in align.CONFLICTS]
    (output_dir / "port_audio15.json").write_text(json.dumps(dict(reports, hid=hid, align_conflicts=conflicts),
                                                           indent=1, default=hex))
    return dict(output_kernel=str(final), hid=hid, align_conflicts=conflicts,
                kexts={b: dict(pieces=len(r["layout"]), overrides=len(r["auto_overrides"]), verify=r["verify"])
                       for b, r in reports.items()})
