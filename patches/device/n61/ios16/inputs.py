"""N61 的构建输入：tvOS 16.6 J42d 内核 + 本机 N61 12.5.8 硬件输入 + N66/J96 15.8.8 底料。

与 N56 版的差别只有一处：原生硬件输入取 n61ap/16H88，落在 ../ios15-19H422/n61/，
设备树基底即用的就是这份（dt.base 读 n61_dt）。
"""
from pathlib import Path

from patches.device.t7000.impl.inputs import (cache_ok, extract_j42d_kernel, generate as generate_inputs,
                                               j42d_cache_ok, outputs_for)

IOS15 = outputs_for("n61")

OUTPUTS = (
    "../ios16-20M73/j42d/KernelCache",
    "../ios16-20M73/j42d/kernel.raw",
    *(f"../ios15-19H422/{name}" for name in IOS15),
)


def generate_for(ctx):
    root = Path(ctx.derived_root)
    ios15 = (root / "../ios15-19H422").resolve()
    # 缓存不只看文件在不在：各子目录 BuildManifest 的 build 也得对上（extract() 会写这份标记）
    if not cache_ok(ios15, IOS15, {"j96": "19H422", "n66": "19H422", "n61": "16H88"}):
        generate_inputs(ctx.ipsw_input("n61"), ctx.ipsw_input("n66"), ctx.ipsw_input("j96"),
                        ios15, build="19H422",
                        board="n61ap", native="n61", native_build="16H88")
    j42d = (root / "../ios16-20M73/j42d").resolve()
    build = ctx.t.get("source_profiles", {}).get("j42d", {}).get("build", "20M73")
    if not j42d_cache_ok(j42d, build):
        extract_j42d_kernel(ctx.ipsw_input("j42d"), j42d, build, ctx.tool("img4"))
