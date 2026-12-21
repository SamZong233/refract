"""系统记录：设备上装的每个系统（版本 + System/Data 分区 + 自己的配置 + 启动包状态）记一条。

纯逻辑模块，不访问设备。设备上的实际状态由 volume_identify 读取后与这里的记录比对。

- systems：{编号: 记录}。编号是 版本-序号（"15-1"），同版本可以装多份；序号与分区号都取最小空号。
- content：分区上物理存在的东西（"12 Sys"、"15-1 Data"、None 表示已清空）。donor 门禁看它。
- s1、s2、s3 是原机 12 的 System、Data 与基带；s2、s3 永远不给新系统用，s1 可在 donor 快照后被覆盖。
"""
import copy
import fcntl
import hashlib
import json
import os
import re

from . import device_identity, target

# 原机分区布局与原机系统取自设备配置（devices/<设备>.py）
_DEVICE = target.device(target.current())
_SLICES = _DEVICE["slices"]
BASEBAND_SLICE = _SLICES.get("baseband")
ORIGINAL_SLICES = (_SLICES["system"], _SLICES["data"])   # 原机 SystemA 与 DataA
BASEBAND = "baseband"
NATIVE = _DEVICE["native"]["version"]
# 原机自带的其余系统卷（iOS 15 起的 Update/Preboot/Hardware 等）：和基带一样永不动
SYSTEM_SLICES = {n: name for name, n in _SLICES.items() if name not in ("system", "data", "baseband")}
ORIGINAL_CONTENT = {str(_SLICES["system"]): f"{NATIVE} Sys", str(_SLICES["data"]): f"{NATIVE} Data",
                    **({str(BASEBAND_SLICE): BASEBAND} if BASEBAND_SLICE else {}),
                    **{str(n): name for n, name in SYSTEM_SLICES.items()}}
RESERVED = tuple(n for n in (_SLICES["data"], BASEBAND_SLICE, *SYSTEM_SLICES) if n)   # 不能给新系统用的分区
# 覆盖 s1s2 安装：系统直接占原机 System/Data 这一对（原机系统作废），容器里不多出一对卷，
# 刷机时也和原厂布局一致。原机 Data 只能和原机 System 成对给出去
OVERWRITE_PAIR = ORIGINAL_SLICES
NATIVE_NAMES_BY_SLICE = {ORIGINAL_SLICES[0]: "System", ORIGINAL_SLICES[1]: "Data"}


def is_overwrite_pair(system, data):
    return (system, data) == OVERWRITE_PAIR


def overwrite_owner(state, system_id=None):
    """s1/s2 已被别的系统占用时返回它的编号，否则 None。"""
    owners = slice_owners(state)
    for n in OVERWRITE_PAIR:
        owner = owners.get(n)
        if owner and owner[0] != system_id:
            return owner[0]
    return None


def default_placement(version):
    """默认安装位置：所有系统默认 overwrite（覆盖 s1s2 安装）；目标清单可写 default_placement: "new" 改成空闲分区。"""
    from core.context import load_target
    return load_target(VERSION_TARGETS[version]).get("default_placement", "overwrite")


def default_slices(state, version):
    """新系统缺省的 (System, Data)：目标默认覆盖且 s1/s2 空着时给 s1s2，否则取最小空号（要先识别分区）。"""
    if default_placement(version) == "overwrite" and not overwrite_owner(state):
        return OVERWRITE_PAIR
    identified = state.get("identified")
    if not identified:
        raise SlotError("还没识别过设备分区：先运行 refract.py slots identify，或用 --slices 指定")
    return tuple(free_slices(state, identified, 2))

# 可安装版本 → 目标名（ports/<设备>.py 里列出的系统）
VERSION_TARGETS = target.versions()

# 系统 build 到版本号的对应（用于按 SystemVersion 识别 System 卷）
VERSION_BY_BUILD = {_DEVICE["native"]["build"]: NATIVE,
                    **{target.system(t.rpartition("-")[2])["build"]: v for v, t in VERSION_TARGETS.items()}}

# 安装时写入 Data 卷的标记文件（内容为系统编号），用于识别 Data 卷属于哪个系统
DATA_MARKER = "/.refract-slot"

ID_RE = re.compile(r"(1[3-9]|macos1[2-9])-([1-9][0-9]{0,2})")


class SlotError(ValueError):
    pass


def purpose(owner, kind):
    """owner：系统编号或 "12"；kind：'Sys' / 'Data'。"""
    return f"{owner} {kind}"


def owner_of(value):
    return None if value in (None, BASEBAND) else value.split()[0]


def version_of(system_id):
    return system_id.split("-")[0]


# 系统名称就是 System 卷名，Data 卷叫「名称 - Data」（照 Mac 的 Macintosh HD / Macintosh HD - Data）。
# 卷名在容器里按名字找（apfs.append_volume），不能和原机卷或别的系统重名；APFS 卷名上限 255 字节。
DATA_SUFFIX = " - Data"
NATIVE_NAMES = {"system", "data", "hardware", "preboot", "update", "xart", "vm", "recovery",
                "baseband data", "isc preboot"}


def os_label(version):
    """版本的显示名：macos12 → macOS 12，15 → iOS 15。"""
    return f"macOS {version[5:]}" if version.startswith("macos") else f"iOS {version}"


def volume_names(name):
    return {"system": name, "data": name + DATA_SUFFIX}


def _taken_names(state, exclude_id=None):
    return {n.casefold() for sid, r in state["systems"].items() if sid != exclude_id
            for n in r["names"].values()}


def check_name(state, name, system_id=None):
    """名称合法则返回去掉首尾空白后的名称，否则抛 SlotError。"""
    name = (name or "").strip()
    if not name:
        raise SlotError("名称不能为空")
    if "/" in name or any(ord(c) < 0x20 or c == "\x7f" for c in name):
        raise SlotError("名称不能含 / 或控制字符")
    if len((name + DATA_SUFFIX).encode()) > 255:
        raise SlotError("名称太长（加上「 - Data」不能超过 255 字节）")
    names = volume_names(name)
    if {n.casefold() for n in names.values()} & NATIVE_NAMES:
        raise SlotError(f"名称 {name} 和原机卷名冲突")
    if {n.casefold() for n in names.values()} & _taken_names(state, system_id):
        raise SlotError(f"名称 {name} 已被别的系统使用")
    return name


def default_name(state, version):
    """默认名称：版本显示名，重名时加 (2)、(3)…"""
    base, n = os_label(version), 1
    taken = _taken_names(state)
    while True:
        name = base if n == 1 else f"{base} ({n})"
        if not {v.casefold() for v in volume_names(name).values()} & taken:
            return name
        n += 1


def slices_on_device(state, system_id):
    """这个系统的哪些分区上可能有它的卷（删除、改名只碰这些）。

    原机分区（s1/s2）永远存在、识别结果与 content 里也总有它们，不能据此判断：
    只有记录的内容已不是原机内容（被安装流程清空过，或记为这个系统）时才算。
    其余分区：装过、最近一次识别里有、或被 Refract 清空/建过就算。"""
    record = get_system(state, system_id)
    known = {int(k) for k in state.get("identified", {})} | {int(k) for k in state.get("content", {})}
    result = []
    for n in (record["system"], record["data"]):
        if n in ORIGINAL_SLICES:
            content = content_of(state, n)
            if content != ORIGINAL_CONTENT[str(n)] and owner_of(content) in (None, system_id):
                result.append(n)
        elif record["installed"] or n in known:
            result.append(n)
    return result


def may_be_on_device(state, system_id):
    """设备上可能已有这个系统的卷：装过，或 slices_on_device 非空。"""
    return get_system(state, system_id)["installed"] or bool(slices_on_device(state, system_id))


def set_name(state, system_id, name):
    """改系统名称（记录里的卷名）。设备上已有的卷要同时改名，见 slots_device.rename_volumes。"""
    record = get_system(state, system_id)
    if record.get("adopted"):
        raise SlotError(f"{system_id} 是认领的系统，卷名沿用设备上的原名，不能改")
    name = check_name(state, name, system_id)
    new = _copy(state)
    new["systems"][system_id]["names"] = volume_names(name)
    return new


def default_config(version):
    """新系统的配置：对应目标清单的默认值。"""
    from core.context import load_target
    from core.jailbreak_mode import selected_mode
    t = load_target(VERSION_TARGETS[version])
    mode = selected_mode(t) if t.get("jailbreak_modes") else None
    layout = {f for group in t.get("jailbreak_layout_features", {}).values() for f in group}
    return {"features": [f for f in t.get("features", []) if f not in layout],
            "jailbreak_mode": mode,
            "data_protection": t.get("data_protection", "encrypted"),
            "bootargs": ""}


# ---------------------------------------------------------------- 存取

def default_state():
    return {"systems": {}, "content": dict(ORIGINAL_CONTENT)}


def migrate(state):
    """旧格式（按版本声明分区用途：slices/installed/boot/released/data_protection）转成系统记录。"""
    if "systems" in state:
        state.setdefault("content", dict(ORIGINAL_CONTENT))
        return state
    new = {k: v for k, v in state.items()
           if k not in ("slices", "installed", "boot", "released", "data_protection", "content")}
    new["systems"], new["content"] = {}, {}
    renamed = {}
    for version, record in sorted(state.get("installed", {}).items()):
        if version not in VERSION_TARGETS:
            continue
        sid = f"{version}-1"
        renamed[version] = sid
        config = default_config(version)
        dp = state.get("data_protection", {}).get(version)
        if dp:
            config["data_protection"] = dp
        boot = state.get("boot", {}).get(version)
        # 旧记录的卷名是 System<版本>/Data<版本>，照实记下，之后按名字核对时才认得
        new["systems"][sid] = {"version": version, "system": record["system"], "data": record["data"],
                               "names": {"system": f"System{version}", "data": f"Data{version}"},
                               "config": config, "installed": True, "adopted": bool(record.get("adopted")),
                               "boot": {"inputs_sha": boot["inputs_sha"], "stale": bool(boot.get("stale"))}
                               if boot and not record.get("adopted") else None}
    for key, value in state.get("content", {}).items():
        owner = owner_of(value)
        if value is None or owner in (None, NATIVE):
            new["content"][key] = value
        elif owner in renamed:
            new["content"][key] = purpose(renamed[owner], value.split()[1])
    for key, value in ORIGINAL_CONTENT.items():
        new["content"].setdefault(key, value)
    return new


def load_state(path):
    if not os.path.isfile(path):
        return default_state()
    with open(path, encoding="utf-8") as stream:
        return migrate(json.load(stream))


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(state, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    os.replace(tmp, path)


def mutate(path, fn):
    """加锁地读取、修改、保存记录。fn(state) 返回新的 state。CLI 与网页都通过它写入。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        new = fn(load_state(path))
        save_state(path, new)
        return new


def _copy(state):
    return copy.deepcopy(state)


# ---------------------------------------------------------------- 查询

def get_system(state, system_id):
    record = state["systems"].get(system_id)
    if record is None:
        raise SlotError(f"没有系统 {system_id}")
    return record


def content_of(state, slice_no):
    return state.get("content", {}).get(str(slice_no))


def slice_owners(state):
    """{分区号: (系统编号, 'Sys'/'Data')}，来自系统记录。"""
    owners = {}
    for sid, record in state["systems"].items():
        owners[record["system"]] = (sid, "Sys")
        owners[record["data"]] = (sid, "Data")
    return owners


def slice_table(state, identified=None):
    """分区明细：设备识别到的、记录里有的分区，各自属于谁、实际内容、权限。"""
    owners = slice_owners(state)
    numbers = {int(k) for k in state.get("content", {})} | set(owners) | {int(k) for k in (identified or {})}
    rows = []
    for n in sorted(numbers):
        sid, kind = owners.get(n, (None, None))
        if sid:
            belongs = purpose(sid, kind)
        elif n in (1, 2, 3):
            belongs = ORIGINAL_CONTENT[str(n)]
        else:
            belongs = None
        rows.append({"slice": n, "belongs": belongs, "system": sid, "content": content_of(state, n),
                     "known": str(n) in state.get("content", {}),
                     "protection": protection(n, sid)})
    return rows


def next_id(state, version):
    n = 1
    while f"{version}-{n}" in state["systems"]:
        n += 1
    return f"{version}-{n}"


def free_slices(state, identified, count, exclude=()):
    """最小的空分区号：设备上没有这个卷（按最近一次识别），也没有被任何系统记录占用。"""
    taken = {int(k) for k in identified} | set(slice_owners(state)) | {*ORIGINAL_SLICES, *RESERVED} | set(exclude)
    result, n = [], 1
    while len(result) < count:
        if n not in taken:
            result.append(n)
        n += 1
        if n > 100:
            raise SlotError("APFS 容器已没有可用的卷号")
    return result


def protection(slice_no, owner=None):
    """分区权限：format 为能否格式化，delete 为能否删除。"""
    if slice_no == BASEBAND_SLICE:
        return {"format": False, "delete": False, "why": "基带数据，永不格式化、不删除"}
    if slice_no in SYSTEM_SLICES:
        return {"format": False, "delete": False, "why": f"原机 {SYSTEM_SLICES[slice_no]} 卷，永不格式化、不删除"}
    if slice_no in ORIGINAL_SLICES:
        return {"format": True, "delete": False, "why": "原机分区：可格式化后给系统用，不可删除"}
    if owner:
        return {"format": True, "delete": True, "why": f"属于 {owner}，随系统一起删除"}
    return {"format": True, "delete": True, "why": "不属于任何系统"}


# ---------------------------------------------------------------- 修改

def _check_slices(state, system_id, system, data):
    for n in (system, data):
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 100:
            raise SlotError(f"分区号非法: {n}")
    if system == data:
        raise SlotError("System 与 Data 不能是同一个分区")
    if system in RESERVED or data in RESERVED and not is_overwrite_pair(system, data):
        raise SlotError("原机 Data、基带与系统分区（" + "、".join(f"s{n}" for n in RESERVED) + "）不能给系统用"
                        f"（原机 Data 只能用于覆盖 s{OVERWRITE_PAIR[0]}s{OVERWRITE_PAIR[1]} 安装：System s{OVERWRITE_PAIR[0]} + Data s{OVERWRITE_PAIR[1]}）")
    if data == ORIGINAL_SLICES[0]:
        raise SlotError(f"s{data} 只能做 System")
    for n in (system, data):
        owner = slice_owners(state).get(n)
        if owner and owner[0] != system_id:
            raise SlotError(f"s{n} 已属于 {owner[0]}")


def new_system(state, version, system, data, config, names=None, name=None):
    """建一条系统记录（还没装）。返回 (新 state, 编号)。name 是系统名称，缺省取 default_name。"""
    if version not in VERSION_TARGETS:
        raise SlotError(f"版本 {version} 不可安装")
    sid = next_id(state, version)
    _check_slices(state, sid, system, data)
    if config.get("data_protection") not in ("encrypted", "none"):
        raise SlotError(f"未知的 Data 保护模式: {config.get('data_protection')}")
    new = _copy(state)
    new["systems"][sid] = {"version": version, "system": system, "data": data,
                           "names": names or volume_names(check_name(state, name) if name
                                                          else default_name(state, version)),
                           "config": dict(config),
                           "installed": False, "adopted": False, "boot": None}
    return new, sid


def set_slices(state, system_id, system, data):
    """改还没装好的系统的分区分配。"""
    record = get_system(state, system_id)
    if record["installed"]:
        raise SlotError(f"{system_id} 已装好，分区不能改；要换分区请删除后重新安装")
    _check_slices(state, system_id, system, data)
    new = _copy(state)
    new["systems"][system_id].update(system=system, data=data)
    return new


def set_config(state, system_id, config):
    """改系统的配置。已装系统的 Data 保护模式由卷决定，不能改。启动包哈希包含配置，变了会自动重建。"""
    record = get_system(state, system_id)
    merged = {**record["config"], **config}
    if merged.get("data_protection") not in ("encrypted", "none"):
        raise SlotError(f"未知的 Data 保护模式: {merged.get('data_protection')}")
    if record["installed"] and merged["data_protection"] != record["config"]["data_protection"]:
        raise SlotError(f"{system_id} 已装好，Data 保护模式由卷决定，不能改（要改请重新安装）")
    new = _copy(state)
    new["systems"][system_id]["config"] = merged
    if merged != record["config"] and new["systems"][system_id].get("boot"):
        new["systems"][system_id]["boot"]["stale"] = True
    return new


def set_settings(state, system_id, changes):
    """改系统记录里的开关覆盖（config["settings"]）。changes：{键: 值}，值为 None 表示去掉覆盖（回到端口默认值）。
    键的合法性由调用方（slots_cli，按补丁声明）检查。有变化时启动包记为过期；已装的系统另记
    settings_pending_rootfs：设备上的文件要等 patch-rootfs 重跑后才变（只改记录不碰设备）。"""
    record = get_system(state, system_id)
    current = dict(record["config"].get("settings") or {})
    merged = dict(current)
    for key, value in changes.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    if merged == current:
        return state
    new = _copy(state)
    config = new["systems"][system_id]["config"]
    if merged:
        config["settings"] = merged
    else:
        config.pop("settings", None)
    if new["systems"][system_id].get("boot"):
        new["systems"][system_id]["boot"]["stale"] = True
    if record["installed"]:
        new["systems"][system_id]["settings_pending_rootfs"] = True
    return new


def clear_settings_pending(state, system_id):
    """patch-rootfs 按当前开关重跑完：去掉 settings_pending_rootfs。"""
    record = get_system(state, system_id)
    if not record.get("settings_pending_rootfs"):
        return state
    new = _copy(state)
    new["systems"][system_id].pop("settings_pending_rootfs", None)
    return new


def remove_system(state, system_id):
    """删掉系统记录（设备上的卷已删除，或还没装）。它占过的分区内容一并去掉。"""
    record = get_system(state, system_id)
    new = _copy(state)
    new.pop("identified_usb", None)
    del new["systems"][system_id]
    for n in (record["system"], record["data"]):
        if owner_of(content_of(new, n)) == system_id:
            if n in ORIGINAL_SLICES:
                new["content"][str(n)] = None
            else:
                new["content"].pop(str(n), None)
    return new


def mark_formatted(state, slice_no):
    """分区内容已清空：用到它的系统变成未装，启动包作废。"""
    new = _copy(state)
    new.pop("identified_usb", None)
    new["content"][str(slice_no)] = None
    for record in new["systems"].values():
        if slice_no in (record["system"], record["data"]):
            record["installed"] = False
            record["boot"] = None
    return new


def mark_not_installed(state, system_id):
    """System 正在被重写（rootfs 开始）：系统记为未装，启动包作废。分区内容记录不动。"""
    get_system(state, system_id)
    new = _copy(state)
    new["systems"][system_id]["installed"] = False
    new["systems"][system_id]["boot"] = None
    return new


def record_installed(state, system_id):
    """rootfs 与补丁都写完：两个分区的内容记为这个系统，系统记为已装。"""
    record = get_system(state, system_id)
    new = _copy(state)
    new.pop("identified_usb", None)
    new["systems"][system_id]["installed"] = True
    new["content"][str(record["system"])] = purpose(system_id, "Sys")
    new["content"][str(record["data"])] = purpose(system_id, "Data")
    return new


def record_boot(state, system_id, inputs_sha):
    """启动包按当前输入构建完成。"""
    get_system(state, system_id)
    new = _copy(state)
    new["systems"][system_id]["boot"] = {"inputs_sha": inputs_sha, "stale": False}
    return new


def adopt_system(state, version, system, data, names, config):
    """认领设备上已经装好、但没有记录的系统。启动包不记录：启动前需要确认后重建。"""
    new, sid = new_system(state, version, system, data, config, names=names)
    new.pop("identified_usb", None)
    new["systems"][sid].update(installed=True, adopted=True, config_unknown=True)
    new["content"][str(system)] = purpose(sid, "Sys")
    new["content"][str(data)] = purpose(sid, "Data")
    return new, sid


# ---------------------------------------------------------------- 门禁与判定

def current_identification(state):
    """没有当前 USB 连接的分区识别结果时返回 None。"""
    usb = state.get("identified_usb")
    if usb and usb == device_identity.usb_connection():
        return state.get("identified")
    return None


def record_identification(state, volumes, usb):
    """记录本次分区识别；已确认消失的分区不再算已装。"""
    new = _copy(state)
    new["identified"] = volumes
    if not usb:
        new.pop("identified_usb", None)
        return new
    new["identified_usb"] = usb
    for key in new["content"].keys() - volumes.keys() - ORIGINAL_CONTENT.keys():
        del new["content"][key]
    native = str(ORIGINAL_SLICES[0])
    if VERSION_BY_BUILD.get(volumes.get(native, {}).get("build")) == NATIVE:
        new["content"][native] = ORIGINAL_CONTENT[native]
    for record in new["systems"].values():
        if str(record["system"]) not in volumes or str(record["data"]) not in volumes:
            record.update(installed=False, boot=None, adopted=False)
    return new


def _is_original_12(content):
    """donor 门禁只针对原机 12 的 System：donor 取自 SystemA，与 Data 无关。"""
    return content == purpose(NATIVE, "Sys")


def check_format(state, slice_no, donor_ready):
    """格式化（或给系统写入）前的检查。返回 True 或抛出 SlotError。"""
    rule = protection(slice_no)
    if not rule["format"]:
        raise SlotError(f"s{slice_no}: {rule['why']}")
    if _is_original_12(content_of(state, slice_no)) and not donor_ready:
        raise SlotError(f"s{slice_no} 上仍是原机 12 System，覆盖前必须先完成 donor 快照")
    return True


def pair_status(state, system_id, identified):
    """把设备上识别出的分区与记录比对。返回 (状态, 说明)：ok / unknown / mismatch。"""
    record = state["systems"].get(system_id)
    if not record or not record["installed"]:
        return "unknown", f"{system_id} 未装"
    sys_info = identified.get(record["system"]) or {}
    data_info = identified.get(record["data"]) or {}
    if not sys_info or not data_info:
        return "mismatch", f"{system_id} 的 System 或 Data 卷不存在"
    for kind, info in (("system", sys_info), ("data", data_info)):
        name = info.get("name")
        if name and name != record["names"][kind]:
            return "mismatch", f"{kind} 卷名为 {name}，与记录不符"
    if sys_info.get("kind") is None and not sys_info.get("probed"):
        return "unknown", f"s{record['system']} 无法读取，尚未确认 System 卷"
    if sys_info.get("kind") != "System":
        return "mismatch", f"s{record['system']} 不是 System 卷（识别为 {sys_info.get('kind') or '未知'}）"
    if VERSION_BY_BUILD.get(sys_info.get("build")) != record["version"]:
        return "mismatch", f"s{record['system']} 的 build 为 {sys_info.get('build')}，不是 iOS {record['version']}"
    if data_info.get("kind") is None and data_info.get("encrypted"):
        return "unknown", f"s{record['data']} 为加密卷且未能挂载，无法确认归属"
    if data_info.get("marker") is None:
        return "unknown", f"s{record['data']} 没有系统标记（安装未完成，或早于标记功能）"
    if data_info.get("kind") != "Data":
        return "mismatch", f"s{record['data']} 不是 Data 卷"
    if data_info["marker"] not in (system_id, record["version"]):
        return "mismatch", f"s{record['data']} 的标记为 {data_info['marker']}，不是 {system_id}"
    return "ok", f"{system_id}：s{record['system']} / s{record['data']} 与记录一致"


def installation_status(state, system_id, identified):
    """网页和命令行使用同一个安装状态。identified 为当前连接的分区结果。"""
    if not state["systems"][system_id]["installed"]:
        return "planned", "", ""
    if identified is None:
        return "unverified", "", ""
    status, note = pair_status(state, system_id, identified)
    return ("installed" if status == "ok" else "unverified"), status, note


def boot_inputs_sha(parts):
    """启动包输入的哈希：bootargs、分区绑定、补丁选择、Data 保护模式。"""
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()
