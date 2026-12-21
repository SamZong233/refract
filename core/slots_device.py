"""系统卷的设备端操作：按系统记录建卷、清空分区内容（格式化）、删卷、识别分区。需要 ramdisk 会话。

清空（wipe）删卷后在原分区号按原名、原加密状态重建空卷（快照一并释放），原 role 写回。
删卷（delete）用 ramdisk 自带的 /sbin/apfs_deletefs，按设备名删除一个 APFS 卷。
识别（identify）不依赖 role：System 卷看 SystemVersion.plist，Data 卷看安装时写入的标记文件。

注意：以下操作的命令与参数来自 ramdisk 镜像的二进制（sbin/apfs_deletefs、sbin/newfs_apfs、
System/Library/Filesystems/apfs.fs/apfs.util），尚未在真机上执行过。
"""
import plistlib
import re

from . import log
from .apfs import Apfs, NAME_OFF
from .slots import DATA_MARKER, ID_RE, NATIVE_NAMES_BY_SLICE, VERSION_BY_BUILD
from .volume_identify import MOUNT, _read_plist

DELETE_TOOL = "/sbin/apfs_deletefs"
SYSTEM_VERSION = "System/Library/CoreServices/SystemVersion.plist"


def slot_volume_name(slot, kind):
    """系统记录里的卷名（新装的是 System<编号>/Data<编号>，认领的照设备上原名）。"""
    return slot["names"]["system" if kind == "Sys" else "data"]


def volume_name(volume):
    """从卷超级块读取 APFS 卷名。"""
    return volume[2][NAME_OFF:NAME_OFF + 256].split(b"\0")[0].decode(errors="replace")


def validate_slot_volume_names(ctx, volumes):
    """按系统记录核对已有卷名。原机分区（s1/s2）还是原机卷名时放行：覆盖 s1s2 安装第一次装，
    原机 System 由 donor 门禁把关。"""
    slot = ctx.slot
    present = {v[0]: v for v in volumes}
    for index, kind in ((slot["system"], "Sys"), (slot["data"], "Data")):
        if index not in present:
            continue
        name = volume_name(present[index])
        expected = slot_volume_name(slot, kind)
        if name != expected and name != NATIVE_NAMES_BY_SLICE.get(index):
            log.die(f"s{index} 的卷名为 {name}，与槽位 {expected} 不符；拒绝使用")


def rename_volumes(ctx, record, names):
    """把 record（改名前的系统记录）在设备上的卷改成 names；设备上没有的卷跳过。返回改了的分区号。

    卷名只在卷超级块里（apfs_volname），和 role 一样离线改超级块。卷名在容器里不能重名。"""
    apfs = Apfs(ctx)
    present = {v[0]: v for v in apfs.volumes()}
    others = {volume_name(v).casefold(): n for n, v in present.items()}
    changes = {}
    for kind in ("system", "data"):
        index = record[kind]
        if index not in present:
            continue
        name = volume_name(present[index])
        if name == NATIVE_NAMES_BY_SLICE.get(index) != record["names"][kind]:   # 原机分区还是原机卷名：不改
            continue
        if name != record["names"][kind]:
            log.die(f"s{index} 的卷名为 {name}，与记录 {record['names'][kind]} 不符；拒绝改名")
        holder = others.get(names[kind].casefold())
        if holder not in (None, index):
            log.die(f"容器里 s{holder} 已叫 {names[kind]}")
        if name != names[kind]:
            changes[index] = {"name": names[kind]}
    if changes:
        apfs.update_superblocks(changes, write=True)
        after = {v[0]: volume_name(v) for v in Apfs(ctx).volumes()}
        for index, change in changes.items():
            if after.get(index) != change["name"]:
                log.die(f"s{index} 改名后读回 {after.get(index)}")
    return sorted(changes)


def ensure_slot_volumes(ctx, rd):
    """缺失的卷按记录里的分区号建立。返回新建了 Data 卷时它的 (分区号, UUID)，否则 None。"""
    slot = ctx.slot
    apfs = Apfs(ctx)
    volumes = apfs.volumes()
    validate_slot_volume_names(ctx, volumes)
    present = {v[0] for v in volumes}
    created_data = None
    for index, kind in ((slot["system"], "Sys"), (slot["data"], "Data")):
        if index in present:
            continue
        encrypted = kind == "Data" and ctx.t.get("data_protection") == "encrypted"
        if encrypted:
            # newfs_apfs -P 要靠 SEP 的密钥服务；SEP 没起来时它会一直等，不报错（与 Installation.prepare 一致）
            rd.require_sep()
        if kind == "Data":
            ctx.hook("before_protected_create")
        apfs.append_volume(slot_volume_name(slot, kind), encrypted=encrypted, index=index)
        present.add(index)
        if kind == "Data":
            volume = next(v for v in Apfs(ctx).volumes() if v[0] == index)
            created_data = (index, volume[2][0xf0:0x100].hex())
    return created_data


def mounted_points(rd, slice_no):
    """分区当前挂载在哪些挂载点上（来自 /sbin/mount）。"""
    text = rd.sh("/sbin/mount", check=False).decode(errors="replace")
    prefix = f"/dev/disk0s1s{slice_no} on "
    return [line.split(" on ", 1)[1].split(" (", 1)[0] for line in text.splitlines() if line.startswith(prefix)]


def wipe_slice(ctx, rd, slice_no, encrypted=False, on_deleted=None):
    """清空分区：删卷后按原卷号、原名、原加密状态重建空卷，原 role 非 0 时写回。
    不用 rm -rf：删几 GB 小文件要很久，卷上的快照（如 com.apple.os.update-…）还会占着空间不放。
    encrypted 参数保留兼容，实际以设备上卷的加密状态为准。返回剩余项数（恒为 0）。
    删卷没有回滚：重建要用的 SEP 先起好；on_deleted() 在删卷成功后立即调用（调用方据此马上记账，
    重建失败时记录也不会再说它还是原内容）。

    记账（on_deleted）出错不能挡住重建：卷已经删了，跳过重建设备上就少一个卷（s1/s2 原机分区尤其要紧）。
    所以记账异常先记下，照常重建，重建完成后再抛出记账的异常，让调用方知道记录没写上；
    重建本身失败时抛重建的异常，记账异常只打警告。"""
    import struct
    from .apfs import NAME_OFF, ROLE_OFF
    apfs = Apfs(ctx)
    volume = next((v for v in apfs.volumes() if v[0] == slice_no), None)
    if volume is None:
        log.log(f"s{slice_no} 不存在，无需清空")
        return 0
    sb = volume[2]
    name = sb[NAME_OFF:NAME_OFF + 256].split(b"\0")[0].decode()
    role = struct.unpack_from("<H", sb, ROLE_OFF)[0]
    encrypted = apfs.enc_state(sb) == "encrypted"
    if encrypted:
        rd.require_sep()          # 删卷之前：SEP 起不来就什么都不动
    delete_slice(ctx, rd, slice_no)
    bookkeeping_error = None
    if on_deleted:
        try:
            on_deleted()
        except BaseException as exc:      # 含 Ctrl-C：卷已删，先把它建回来再响应
            bookkeeping_error = exc
            log.warn(f"s{slice_no} 已删除，但记账失败（{exc!r}）：先重建空卷，之后再报错")
    try:
        Apfs(ctx).append_volume(name, encrypted=encrypted, index=slice_no)
        if role:
            Apfs(ctx).set_roles({slice_no: role}, write=True, allow_duplicates=True)   # 写回原状，不另查重
    except BaseException:
        log.warn(f"s{slice_no}（{name}）已删除，但重建空卷没有完成：设备上可能缺这个卷"
                 f"（encrypted={encrypted}，role={role}），需要按这些参数重建")
        if bookkeeping_error is not None:
            log.warn(f"另外，删卷后的记账也失败了（{bookkeeping_error!r}）：系统记录可能仍说 s{slice_no} 是原内容，"
                     f"处理完设备后先跑 slots identify 核对")
        raise
    log.log(f"s{slice_no} 已删卷重建为空卷 {name}")
    if bookkeeping_error is not None:
        raise bookkeeping_error
    return 0


def delete_slice(ctx, rd, slice_no):
    """删除一个卷：先卸载所有挂载点，再调用 apfs_deletefs。成功后核对卷已不在容器中。"""
    apfs = Apfs(ctx)
    volume = next((v for v in apfs.volumes() if v[0] == slice_no), None)
    if volume is not None and apfs.enc_state(volume[2]) == "encrypted":
        # 加密卷：apfs_deletefs 和 newfs_apfs -P 一样要 SEP，
        # SEP 没起来时会一直等，不报错（2026-11-15 实机卡满 120 秒超时）。
        rd.require_sep()
    for point in mounted_points(rd, slice_no):
        rd.umount(point)
    out = rd.sh(f"{DELETE_TOOL} /dev/disk0s1s{slice_no} 2>&1", check=False).decode(errors="replace")
    if "Successfully deleted" not in out:
        raise RuntimeError(f"apfs_deletefs 未成功删除 s{slice_no}: {out.strip()[:300]}")
    still = [v for v in Apfs(ctx).volumes() if v[0] == slice_no]
    if still:
        raise RuntimeError(f"s{slice_no} 仍在容器中，删除未生效")
    log.log(f"s{slice_no} 已删除")
    return True


def identify_slice(ctx, rd, slice_no, encrypted):
    """兼容旧调用：委托给统一识别（core/volume_identify.py），deep 模式。"""
    from .volume_identify import probe
    return probe(rd, slice_no, name="", role=0, encrypted=encrypted, deep=True).to_dict()


def write_data_marker(ssh, system_id):
    """安装收尾时在 Data 卷（/mnt7）写入系统编号，供之后识别。"""
    if not ID_RE.fullmatch(str(system_id)):
        raise ValueError(f"系统编号非法: {system_id}")
    ssh.sh(f"echo {system_id} > /mnt7{DATA_MARKER} && sync")


def snapshot_device(ctx, rd, dest, device_id, expected_build):
    from . import donors
    return donors.snapshot_device(rd, ctx.t["mounts"]["native"], dest, device_id, expected_build)


__all__ = ["slot_volume_name", "volume_name", "validate_slot_volume_names", "rename_volumes",
           "ensure_slot_volumes", "wipe_slice", "delete_slice",
           "identify_slice", "write_data_marker", "snapshot_device", "MOUNT"]


def adopt_slice(ctx, rd, slice_no, kind, system_id, encrypted):
    """认领：Sys 只读检查版本；Data 写入系统编号标记（加密时用 -o protect 读写挂载）。返回检查结果字典。"""
    if kind == "Sys":
        rd.mount(slice_no, MOUNT, ro=True)
        try:
            plist = _read_plist(rd, f"{MOUNT}/{SYSTEM_VERSION}")
        finally:
            rd.umount(MOUNT)
        if plist is None:
            raise RuntimeError(f"s{slice_no} 没有 SystemVersion.plist，不是系统卷")
        build = plist.get("ProductBuildVersion")
        return {"build": build, "version": VERSION_BY_BUILD.get(build)}
    if encrypted:
        rd.require_sep()
        rd.mount_install_volume(slice_no, MOUNT, ro=False, protected=True)
    else:
        rd.mount(slice_no, MOUNT, ro=False)
    try:
        if not ID_RE.fullmatch(str(system_id)):
            raise ValueError(f"系统编号非法: {system_id}")
        rd.sh(f"echo {system_id} > {MOUNT}{DATA_MARKER} && sync")
        marker = rd.sh(f"cat {MOUNT}{DATA_MARKER}", check=False).decode(errors="replace").strip()
    finally:
        rd.umount(MOUNT)
    if marker != str(system_id):
        raise RuntimeError(f"s{slice_no} 写入的标记读回为 {marker!r}，不是 {system_id}")
    return {"marker": marker}
