"""N61 的 15.8.8 构建输入：J96/N66 19H422 + 本机 N61 12.5.8（16H88）硬件输入。

输出落在 ipsw/cache/derived/ios15-19H422/，原生部分在 n61/ 下（与 16 共用）。
"""
from patches.device.n61 import experimental
from patches.device.t7000.impl.inputs import generate as generate_inputs, outputs_for

experimental.warn("ios15")

OUTPUTS = outputs_for("n61")


def generate(n61, n66, j96, out):
    return generate_inputs(n61, n66, j96, out, build="19H422", board="n61ap",
                           native="n61", native_build="16H88")
