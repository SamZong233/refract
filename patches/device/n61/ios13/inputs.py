"""N61 的 13.7 构建输入：J96/N66 17H35 + 本机 N61 12.5.8（16H88）硬件输入。

输出布局同 N56 的 13（tools/extract_ipsw），原生部分在 extracted/n61ap_ios12、wifi/n61。
"""
from patches.device.n61 import experimental
from tools import extract_ipsw

experimental.warn("ios13")

OUTPUTS = extract_ipsw.native_outputs("n61") + extract_ipsw.SHARED_OUTPUTS


def generate(n61, n66, j96, out):
    return extract_ipsw.generate(n61, n66, j96, out, native_board="n61")
