"""N61 上从未构建、也未上机验证过的系统（13 / 14 / 15）：选中即在 stderr 打醒目警告。

入口放在这些目标的 input_builder 模块里（ctx.ensure_derived 每次构建都会 import 它），不用改 core。
"""
import sys

UNTESTED = {"ios13", "ios14", "ios15"}
_warned = set()


def warn(system):
    if system not in UNTESTED or system in _warned:
        return
    _warned.add(system)
    bar = "!" * 78
    print(f"\n{bar}\n"
          f"WARNING: n61-{system} 是实验性目标：从未完整构建过，也从未在 iPhone 6 上验证过。\n"
          f"         补丁偏移、donor 资源和设备树都可能不对；刷入前请确认有可恢复的原机系统。\n"
          f"         (n61-{system} is EXPERIMENTAL: never built end-to-end or booted on a device.)\n"
          f"{bar}\n", file=sys.stderr, flush=True)
