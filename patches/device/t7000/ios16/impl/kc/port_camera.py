"""把 iPad mini 4（J96）iOS 15.8 的 AppleH6CameraInterface（A8 ISP，AppleH6CamIn）移植进 tvOS 16.6 KC。

  build(input_path, output_dir) -> report  (report["output_kernel"])

personality 不改：s5l8960x（IONameMatch isp,s5l8960x，provider AppleARMIODevice），N56 DT /arm-io/isp 的
compatible 是 "isp,t7000\\0isp,s5l8960x"。依赖 IOSurface 52.6.0 / IOReportFamily / AppleARMPlatform / corecrypto，
目标 KC 都有（IOSurface 336.60.1）。ISP 固件在用户态插件里（rootfs/camera），内核这边只是 IOKit 外壳。

外部引用：284 个内核符号精确匹配；IOSurface 15 个函数（302.15 → 336.60.1）中 5 个 code-sig/xref 解出、
4 个 align.auto_overrides 按函数序列解出，其余 6 个这里手写（masked 签名把字段偏移遮掉了，同形函数有 10 个）。
全部 15 个都逐条对过未遮掩的指令（只差字符串地址与 IOSurface 自身字段整体后移）：
  平面访问器（平面数组 [x0+0xc8]、个数 [x0+0xb0]、每项 0x50 字节；16 只多了 [x0+0xd0] 边界检查）按
  "平面内字段偏移 + 非平面回退字段偏移"一一对应，两版的这两个偏移全部相同；
  IOSurface::lock / unlock 按 kdebug 码 0x85210014、错误码 0xe00002cc / 0xe00002c2 与字段访问次序对应
  （16 的 lock 里 0x2ec/0x2ac 两个缓冲区整体后移 8，unlock 多认了 0x700 一种格式）。
H6 不派生 IOSurface 的类，也不直接读 IOSurface 对象字段（只经上述访问器）。
"""
import json
from pathlib import Path

from .transplant.align import auto_overrides
from .transplant.apply import LEGACY_WEAK, transplant_kext
from .transplant.core import KC

BUNDLE = "com.apple.driver.AppleH6CameraInterface"
REPO = next(p for p in Path(__file__).resolve().parents if (p / "core" / "target.py").is_file())
DONOR = REPO / "ipsw/cache/derived/ios15-19H422/j96/kernel.raw"

OVERRIDES = {
    0xfffffff005ef7e24: 0xfffffff00670f440,   # IOSurface::lock（kdebug 0x85210013 路径、0xe00002cc）
    0xfffffff005ef82a8: 0xfffffff00670f92c,   # IOSurface::unlock（kdebug 0x85210014、0xe00002c2）
    0xfffffff005ef8ecc: 0xfffffff006710934,   # 平面 +0x0c，回退 +0xa0
    0xfffffff005ef8f04: 0xfffffff0067109f0,   # 平面 +0x14，回退 +0xac
    0xfffffff005ef8f40: 0xfffffff006710ab0,   # 平面 +0x00，回退 +0x90
    0xfffffff005ef8f78: 0xfffffff006710b68,   # 平面 +0x04，回退 +0x94
    0xfffffff005ef902c: 0xfffffff006710da8,   # 平面 +0x10，回退 +0x98
}
AUTO_EXPECTED = {
    0xfffffff005b3c218: 0xfffffff005d9eb64,   # AppleARMPlatform（只差字符串地址）
    0xfffffff005ef9680: 0xfffffff006711960,   # IOSurfaceRoot（[+0x420]→[+0x438]、+0x1fc→+0x204）
    0xfffffff005ef981c: 0xfffffff006711b0c,   # 同上
    0xfffffff005f013cc: 0xfffffff00671c0f8,   # （+0x201→+0x209）
}


def build(input_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache = output_dir.parent / "transplant-cache"
    out = output_dir / "kernel.port_camera.raw"
    auto, left = auto_overrides(KC(DONOR, cache), KC(Path(input_path), cache), BUNDLE, skip=set(OVERRIDES))
    if auto != AUTO_EXPECTED:
        raise ValueError(f"auto_overrides 结果变了: { {hex(a): hex(b) for a, b in auto.items()} }")
    if left:
        raise ValueError(f"还有没解出的外部地址: {[(hex(a), m, o) for a, m, o in left]}")
    report = transplant_kext(input_path, DONOR, BUNDLE, out, overrides={**auto, **OVERRIDES}, cache_dir=cache, verified_weak=LEGACY_WEAK)
    (output_dir / "port_camera.json").write_text(json.dumps(report, indent=1, default=hex))
    return dict(report, output_kernel=str(out))
