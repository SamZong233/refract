"""8 Plus 16.7.16 的 dyld shared cache 按 16K 页签名（CD pageSize=14），A8 内核是 4K 页，
cs_validate_codedirectory 只认 12 或 PAGE_SHIFT，F_ADDFILESIGS 回 EBADEXEC，dyld 用不了 cache。
这里把每个子 cache 的 CodeDirectory 改成 4K 页重算哈希（ad-hoc，requirements/CMS 原样），
新 cdhash 写到 cdhashes.txt，由 impl/trustcache 并入 trust cache。重签前先打 rootfs.telephony / avgestalt / gpu_compat / motion 的补丁。
"""
import hashlib
import struct

from patches.device.t7000.ios16.impl.rootfs.common import DYLD4K as OUT, image

DYLD = "System/Library/Caches/com.apple.dyld"
PAGE = 1 << 12


SKIPPED = []


def modules(model):
    """该机型要打的 cache 补丁模块；机型值未就绪的跳过并记名。"""
    from patches.device.t7000.ios16.impl.rootfs import avgestalt, gpu_compat, motion, telephony
    chosen = [avgestalt, gpu_compat]                       # 与机型无关或已按机型参数化
    for module in (telephony, motion):
        if model in getattr(module, "READY_MODELS", (model,)):
            chosen.append(module)
        else:
            short = module.__name__.rsplit(".", 1)[-1]   # SKIPPED 里存短名，比较也用短名（否则每次都重复追加）
            if short not in SKIPPED:
                SKIPPED.append(short)
    return chosen


def resign(src, dst, model="N56", counts=None):
    """counts：可选 dict，按模块短名累加 apply() 打上的条数（build 用它核对每个补丁至少落了地）。"""
    data = bytearray(src.read_bytes())
    for module in modules(model):             # 补丁先打，哈希覆盖补丁后的内容
        done = module.apply(data, model)
        if counts is not None:
            short = module.__name__.rsplit(".", 1)[-1]
            counts[short] = counts.get(short, 0) + (done or 0)
    off, size = struct.unpack_from("<QQ", data, 0x28)
    if off + size != len(data):
        raise ValueError(f"{src.name}: 签名不在文件末尾")
    sb = bytes(data[off:off + size])
    magic, _, count = struct.unpack_from(">III", sb)
    if magic != 0xfade0cc0:
        raise ValueError(f"{src.name}: 不是 SuperBlob")
    blobs = []
    for i in range(count):
        typ, o = struct.unpack_from(">II", sb, 12 + i * 8)
        blen = struct.unpack_from(">I", sb, o + 4)[0]
        blobs.append([typ, sb[o:o + blen]])
    cd = next(b for b in blobs if b[0] == 0)[1]
    hash_off = struct.unpack_from(">I", cd, 0x10)[0]
    n_code, limit = struct.unpack_from(">II", cd, 0x1c)
    if (struct.unpack_from(">I", cd)[0] != 0xfade0c02 or cd[37] != 2 or cd[36] != 32
            or limit != off or hash_off + n_code * 32 != len(cd)):
        raise ValueError(f"{src.name}: CD 不是预期格式")
    slots = (limit + PAGE - 1) // PAGE
    # 新签名大小先按最终长度算好写进头（头在第 0 页，要先改再算哈希）
    cd_len = hash_off + slots * 32
    sb_len = 12 + count * 8 + sum(cd_len if t == 0 else len(b) for t, b in blobs)
    new_size = (sb_len + 0x3fff) & ~0x3fff
    struct.pack_into("<Q", data, 0x30, new_size)
    hashes = b"".join(hashlib.sha256(data[p:min(p + PAGE, limit)]).digest() for p in range(0, limit, PAGE))
    new_cd = bytearray(cd[:hash_off]) + hashes
    struct.pack_into(">I", new_cd, 4, len(new_cd))
    struct.pack_into(">I", new_cd, 0x1c, slots)
    new_cd[0x27] = 12
    for b in blobs:
        if b[0] == 0:
            b[1] = bytes(new_cd)
    out = bytearray(struct.pack(">III", 0xfade0cc0, sb_len, count))
    pos = 12 + count * 8
    for typ, b in blobs:
        out += struct.pack(">II", typ, pos)
        pos += len(b)
    for _, b in blobs:
        out += b
    out += bytes(new_size - len(out))
    del data[off:]
    data += out
    dst.write_bytes(data)
    return hashlib.sha256(new_cd).digest()[:20], new_size - size


def build(model="N56"):
    """SystemOS cryptex 里的全部子缓存 → dyld4k/（补丁 + 4K 页签名），cdhash 写 cdhashes.txt。"""
    OUT.mkdir(parents=True, exist_ok=True)
    rows, counts = [], {}
    for f in sorted((image("cryptex_os") / DYLD).glob("dyld_shared_cache_arm64*")):
        cdhash, _ = resign(f, OUT / f.name, model, counts)
        rows.append(cdhash.hex())
    # 子缓存是 cryptex 原件，补丁地址要是都没落进任何子缓存，apply() 全返回 0 —— 不能当成功
    missing = [name for name, n in counts.items() if n == 0]
    if not rows or missing:
        raise ValueError(f"dyld cache 补丁在所有子缓存里都没打上: {missing or '没有子缓存'}（{model}）")
    (OUT / "cdhashes.txt").write_text("\n".join(rows) + "\n")
    if SKIPPED:
        from core import log
        log.warn(f"dyld cache 跳过机型值未就绪的补丁：{', '.join(SKIPPED)}（{model}）；"
                 f"对应功能（基带/传感器）本轮不会有")
    return len(rows)
