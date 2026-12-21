"""共享构建、安装和启动管线。"""
import hashlib
import os
import plistlib
import shutil
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import json
import zipfile
from pathlib import Path

from . import log
from .context import Context, REPO
from .ramdisk import Ramdisk
from .apfs import Apfs
from .tools import Tools, run, wait_mode
from . import kcversion
from .trustcache import TrustCache
from .installation import IndependentInstallation, bind_volumes, restore_layout
from .volume_inventory import inventory, print_inventory
from .jailbreak_mode import ios_major, selected_mode, manifest_mode, require_backend

# rootfs 整个写完后在断点目录里留的完成标记（不是补丁 id）；volumes / rootfs 开始时随断点一起清掉
ROOTFS_DONE = "@rootfs-stream-complete"


def rootfs_complete(ctx):
    """这个工作目录对应的 System 上，rootfs 是否完整写完过（中断的写入没有标记）。"""
    return os.path.isfile(os.path.join(ctx.wk(".checkpoints"), ROOTFS_DONE))


class Flow:
    def __init__(self, ctx, selection, allow_manual=False, identity_check=True):
        self.ctx = ctx
        self.sel = selection
        self.t = ctx.tools = Tools(ctx)
        self.rd = Ramdisk(ctx)
        self.allow_manual = allow_manual
        self.identity_check = identity_check
        ctx.final_kernel = self._final_kernel
        if ctx.slot:
            # 系统记录给出卷号与卷名，独立卷流程接管（见 core/slots.py）
            ctx.t["volumes"] = {**ctx.t.get("volumes", {}), "mode": "independent",
                                "names": dict(ctx.slot["names"]), "min_slice": 1}
            restore_layout(ctx)
            bind_volumes(ctx, ctx.slot["system"], ctx.slot["data"])
            ctx.installation = IndependentInstallation(ctx)

    def _jailbreak_guard(self, stage):
        try:
            require_backend(self.ctx.t, stage, dry_run=self.ctx.dry_run,
                            palera1n_active=any(p.id == "kc.palera1n" for p in self.sel.get("kc", ())))
        except ValueError as exc:
            log.die(str(exc))

    def close(self):
        if self.ctx.installation and self.ctx.installation.mounted:
            self.ctx.installation.close()
        self.ctx.close_source_mounts()
        self.rd.close()

    # ============================ init ===============================
    def init(self):
        """进 ramdisk 前补齐：donor、IPSW 派生输入、SSH ramdisk、解密 iBSS/iBEC。已有的直接跳过。"""
        if self.ctx.dry_run:
            log.log("dry-run：跳过 donor 与派生输入准备。")
            return
        sys.path.insert(0, os.path.join(REPO, "tools"))
        try:
            import setup
        finally:
            sys.path.pop(0)
        # checkra1n 只给 13/14 用；15 只有 rootful 借用它的 dropbear/bash
        setup.ensure_donors(checkra1n=ios_major(self.ctx.t) < 15 or selected_mode(self.ctx.t) == "rootful")
        setup.ensure_firmware_tools()
        self.ctx.ensure_derived()
        if ios_major(self.ctx.t) >= 15:
            # rootless/rootful 用到的固定上游包（bootstrap、Sileo…），已有且哈希对得上的跳过
            from patches.lib.palera1n_upstream import artifacts
            log.log("补齐 iOS 15+ 越狱上游包…")
            artifacts.fetch()
        self._ensure_sshramdisk()
        self._ensure_iboot()
        log.log("donor 与派生输入已就绪。")

    SSHRAMDISK_FILES = ("iBSS", "iBEC", "ramdisk", "devicetree", "trustcache", "kernelcache")

    def _ensure_sshramdisk(self):
        """缺 SSH ramdisk 时用 SSHRD_Script 生成（脚本会读取机型并等待设备进入 DFU）。"""
        self.rd.ensure_images()

    # ============================ ramdisk ============================
    def ramdisk(self):
        if self.ctx.dry_run:
            log.log(f"进入 iOS {self.ctx.t['ramdisk_version']} SSH ramdisk…")
            log.log("dry-run：跳过设备发送。")
            return
        # 识别分区要先进 ramdisk；之后的阶段（含端到端）直接沿用正在运行的 ramdisk。
        if self.rd.ready():
            log.log("ramdisk 已在运行（SSH 已连通），跳过引导。")
            return
        self.init()     # 进 ramdisk 之后就没有 DFU 了，需要 DFU 的准备全在这里做完
        log.log(f"进入 iOS {self.ctx.t['ramdisk_version']} SSH ramdisk…")
        self.rd.boot()

    def _need_ramdisk(self):
        if self.ctx.dry_run:
            return
        self.rd.ensure()
        if self.ctx.slot:
            # 安装会清空分区：先确认连接的设备就是记录里的那台。
            from .slots_cli import bind_identity
            from .slots import SlotError
            try:
                bind_identity(self.rd)
            except SlotError as exc:
                log.die(str(exc))
            self._auto_donor()
            self._refresh_donor()

    def _auto_donor(self):
        """新设备或刷机后（这一代还没有 donor 快照）第一次写盘：s1 上还是原机系统，先从 s1 抓快照。"""
        if not getattr(self.ctx, "donor_auto", False) or self.ctx.donor_dir:
            return
        from . import slots_device
        from .slots_cli import SOURCE_BUILD, _donor_dir, _state, donor_ready
        state = _state()
        dest = _donor_dir(state)
        from . import donors
        log.log("这一代还没有 donor 快照：先从 s1 的原机系统抓取…")
        try:
            slots_device.snapshot_device(self.ctx, self.rd, dest, state["device_id"], SOURCE_BUILD)
        except donors.DonorError as exc:
            log.die(f"自动抓 donor 快照失败（s1 上可能已不是原机系统）：{exc}")
        if not donor_ready(_state()):
            log.die("donor 快照抓取后校验不通过")
        self.ctx.donor_dir = dest
        self.ctx._donor_checked = True

    def _refresh_donor(self):
        """快照里有每次刷机都会变的个性化文件（SEP 固件、基带票据）。设备刷过机后旧快照不能用，
        iOS 12 还在时比对一次，不一致就从 s1 重新生成。每次运行只查一次。"""
        donor = getattr(self.ctx, "donor_dir", None)
        if not donor or getattr(self.ctx, "_donor_checked", False):
            return
        from . import donors, slots
        from .slots_cli import SOURCE_BUILD, _state
        if slots.content_of(_state(), slots.ORIGINAL_SLICES[0]) != slots.purpose(slots.NATIVE, "Sys"):
            # s1 上已不是原机系统（覆盖 s1s2 安装后是这个系统自己）：没有可比对的，沿用快照
            self.ctx._donor_checked = True
            return
        try:
            donors.refresh_if_stale(self.rd, self.ctx.t["mounts"]["native"], donor,
                                    os.path.basename(donor), SOURCE_BUILD)
        except donors.DonorError as exc:
            log.die(f"donor 快照更新失败：{exc}")
        self.ctx._donor_checked = True

    def _slot_prepare_volumes(self):
        """全新安装的卷准备：Data 删卷重建（--keep-data 时保留），缺的卷按记录的号新建，清空 System。

        加密 Data 的卷密钥由 systembag 保护，只清空文件再建新 systembag，旧卷密钥就解不开了，所以删卷重建。
        设备上已有的卷，名字必须是这个系统的（s1 原机 System 除外，由 donor 门禁把关），否则一律不碰。
        每清空一个分区就记一次：中途失败时，记录不会再说它还是原内容。
        """
        from .slots_device import delete_slice, ensure_slot_volumes, validate_slot_volume_names, wipe_slice
        from . import slots
        from .slots_cli import state_path
        slot = self.ctx.slot

        def mark(number):
            slots.mutate(state_path(), lambda s: slots.mark_formatted(s, number))

        present = {v[0]: v for v in Apfs(self.ctx).volumes()}
        validate_slot_volume_names(self.ctx, present.values())
        keep = getattr(self.ctx, "keep_data", False)
        if slot["data"] in present and not keep:
            delete_slice(self.ctx, self.rd, slot["data"])
            mark(slot["data"])
        created = ensure_slot_volumes(self.ctx, self.rd)
        if created:
            self.ctx.hook("data_created", *created)
        if slot["system"] in present:
            wipe_slice(self.ctx, self.rd, slot["system"], encrypted=False,
                       on_deleted=lambda: mark(slot["system"]))
        mark(slot["system"])
        change = {}
        if slot["system"] == 1:
            # 覆盖 s1s2 安装：wipe_slice 沿用了原机卷名，改成这个系统的名称
            change["name"] = slot["names"]["system"]
        if self.ctx.t["volumes"].get("volume_group"):
            # macOS 卷组：System 的 inode 从高位区间分配，必须在铺内容之前切（之后建的文件才不和 Data 撞号）；
            # role 也提前设成 System：设 firmlink 的 fsctl 只认 System 卷（改超级块不过角色唯一性检查）
            from . import apfs as apfs_mod
            change.update(role=1, next_obj_id=apfs_mod.SYSTEM_INO_BASE,
                          features_or=apfs_mod.VOLGRP_SYSTEM_INO_SPACE)
        if change:
            Apfs(self.ctx).update_superblocks({slot["system"]: change}, write=True)
        if keep:
            log.warn(f"--keep-data：保留 s{slot['data']} 的原数据（实验性，未在设备上验证）")

    def status(self):
        if self.ctx.dry_run:
            log.log("dry-run：跳过读取卷信息。")
            return
        self._need_ramdisk()
        print_inventory(inventory(self.ctx, self.rd))

    # ============================ extract-im4m =======================
    def extract_im4m(self):
        """刷机后重提本机 IM4M（APTicket）：从 LLB 位置（/dev/disk2）里的 img4 取出 → <这一代>/IM4M.bin，
        读到原版 LLB 时顺带更新 <这一代>/llb/<ECID>/llb.img4 备份。

        ⚠ 刷机后 onboard APTicket 变化；所有启动组件用 -M 签名，必须先跑本步产出本地新件，
          否则 build 无法签名。
        """
        if self.ctx.dry_run:
            log.log("dry-run：跳过重提 IM4M。")
            return None
        self._need_ramdisk()
        from .llb import Llb
        return Llb(self.ctx, self.rd).extract_im4m()

    # ============================ volumes ============================
    def volumes(self):
        self._jailbreak_guard("volumes")
        if self.ctx.dry_run:
            log.log("dry-run：跳过创建卷。")
            return
        self._need_ramdisk()
        self._clear_checkpoints()      # System 会被清空，之前的断点全部作废
        try:
            self._slot_prepare_volumes()
            self.ctx.installation.prepare(create=True)
            Apfs(self.ctx).list()
        finally:
            self.ctx.installation.close()

    # ============================ rootfs =============================
    def rootfs(self):
        self._jailbreak_guard("rootfs")
        if not self.ctx.dry_run:
            self.ctx.hook("before_stage", "rootfs")
        self._need_ramdisk()
        if not self.ctx.dry_run:
            # 记"未装"、清断点推迟到第一次以读写方式挂 System 时（见 Ramdisk.mount）：
            # 写入之前就失败或被取消（准备、donor 门禁、构建改写层…），System 原样未动，现有系统照常能启动
            self.ctx.before_system_rw = self._system_write_starts
        try:
            if not self.ctx.dry_run:
                self.ctx.installation.prepare()
            self._run_patches(["stream"])
            if not self.ctx.dry_run:
                Path(self._checkpoint_dir(), ROOTFS_DONE).write_text("")
        finally:
            self.ctx.before_system_rw = None
            if self.ctx.installation:
                self.ctx.installation.close()
            self.ctx.close_source_mounts()

    def _system_write_starts(self):
        """rootfs 阶段第一次读写挂载 System（任何写入之前）时调用一次：之前的断点作废；
        系统记录里它不再是装好的系统（写完之前中断不能仍记为已装）。

        记账失败会让这次挂载连同整个 rootfs 中止，System 不会在记录仍说"已装"时被改写。"""
        self.ctx.before_system_rw = None          # 只触发一次
        self._clear_checkpoints()
        if self.ctx.slot:
            from . import slots
            from .slots_cli import state_path
            sid = self.ctx.slot["id"]
            slots.mutate(state_path(), lambda s: slots.mark_not_installed(s, sid))
            log.log(f"开始改写 s{self.ctx.t['mounts']['system_b']}：{sid} 记为未装，写完并打完补丁后再记为已装")

    # ============================ patch-rootfs =======================
    def patch_rootfs(self, finalize_only=False):
        self._jailbreak_guard("patch-rootfs")
        if not self.ctx.dry_run:
            self.ctx.hook("before_stage", "patch-rootfs")
        self._need_ramdisk()
        try:
            if not self.ctx.dry_run:
                self.ctx.installation.prepare()
                self.ctx.hook("before_system_write")
                self.ctx.installation.mount_system()
            if finalize_only and not self.ctx.dry_run:
                self._clear_checkpoints(only=[p.id for p in self.sel["rootfs"] if p.role == "finalize"])
            roles = ["finalize"] if finalize_only else ["overlay", "finalize"]
            self._run_patches(roles)
            if self.ctx.slot and not self.ctx.dry_run:
                # Data 根目录写系统编号，之后识别分区时据此认出它属于哪个系统。
                # 已有标记就不动：系统开过机后加密 Data 上的文件在 ramdisk 里读写都是 EPERM（没有解锁的类密钥），
                # 标记只在 volumes 重建 Data 后缺失，那时是新卷，可以写。
                from .slots import DATA_MARKER
                from .slots_device import write_data_marker
                self.ctx.installation.mount_data()
                if self.rd.sh(f"test -e /mnt7{DATA_MARKER} && echo yes || true").strip() == b"yes":
                    log.log("Data 上已有系统标记，保留")
                else:
                    write_data_marker(self.rd, self.ctx.slot["id"])
        finally:
            if self.ctx.installation:
                self.ctx.installation.close()
            self.ctx.close_source_mounts()

    def rootfs_finalize(self):
        self.patch_rootfs(finalize_only=True)

    def install(self):
        self._jailbreak_guard("install")
        if not self.ctx.dry_run:
            self.ctx.hook("before_stage", "install")
        self.volumes()
        self.rootfs()
        self.patch_rootfs()

    def _checkpoint_dir(self):
        return self.ctx.wk(".checkpoints")

    def _clear_checkpoints(self, only=None):
        """清断点标记。only 为 None 时全清；否则只清列出的补丁 id。

        System 卷没变时，s4 上已经完成的补丁不能因为 Data 重建而被重跑（非幂等的守卫会误判）。
        """
        path = self._checkpoint_dir()
        if os.path.isdir(path):
            for name in os.listdir(path):
                if only is None or name in only:
                    os.remove(os.path.join(path, name))

    def _run_patches(self, roles):
        """跑 rootfs 层中指定 role 的 patch（按注册表已排好的顺序）。

        每个 patch 成功后写一个完成标记；同一 workdir 重跑时跳过已完成的 patch，
        标记由 volumes / rootfs 阶段清空，避免设备被重建后误跳。
        """
        ran = skipped = 0
        resumable = "stream" not in roles
        if "stream" in roles:
            # 后面的 overlay/finalize 会整文件替换或删除的路径：写系统时跳过（Patch.replaces）
            self.ctx.stream_skip = set()
            for p in self.sel.get("rootfs", []):
                if p.role in ("overlay", "finalize") and (not p.manual or self.allow_manual):
                    self.ctx.stream_skip |= {str(x).lstrip("/") for x in p.replaces(self.ctx)}
            if self.ctx.stream_skip:
                log.log(f"写系统跳过 {len(self.ctx.stream_skip)} 个由后续补丁替换/删除的文件")
        ckpt = self._checkpoint_dir()
        if not self.ctx.dry_run:
            os.makedirs(ckpt, exist_ok=True)
        for p in self.sel.get("rootfs", []):
            if p.role not in roles:
                continue
            if p.manual and not self.allow_manual:
                log.warn(f"跳过 manual patch {p.id}（加 --allow-manual 才执行）；{p.note}")
                continue
            marker = os.path.join(ckpt, p.id)
            marker_version = self._marker_version(p)
            if resumable and os.path.exists(marker) and not self.ctx.dry_run:
                if Path(marker).read_text() == marker_version:
                    log.log(f"✓ {p.id} 已完成（断点），跳过")
                    skipped += 1
                    continue
            log.log(f"→ {p.id}  ({p.note})")
            if self.ctx.dry_run:
                continue
            p.apply(self.ctx)
            if resumable:
                Path(marker).write_text(marker_version)
            ran += 1
        log.log(f"rootfs {roles} 完成，执行 {ran} 个 patch，断点跳过 {skipped} 个。")

    def _marker_version(self, p):
        """断点标记的内容：补丁的 checkpoint_version，声明了开关（Patch.settings）的再带上开关的当前值，
        开关一变（slots set --setting 或改 ports）重跑 patch-rootfs 时这个补丁就不再按断点跳过。
        没声明开关的补丁标记内容与以前相同，已有断点照常生效。"""
        version = str(getattr(p, "checkpoint_version", ""))
        if not getattr(p, "settings", None):
            return version
        from .patch import setting_values
        return version + "|settings=" + json.dumps(setting_values(p, self.ctx.t), sort_keys=True)

    def _rootfs_settings(self):
        """选中的 rootfs 补丁声明的开关及当前值（TrustCache 收的 cdhash 随这些开关变）。没有就是空。"""
        from .patch import setting_values
        values = {}
        for p in self.sel.get("rootfs", []):
            if getattr(p, "settings", None):
                values.update(setting_values(p, self.ctx.t))
        return values

    # ============================ build ==============================
    def build(self, parts_ready=False):
        """构建五个启动组件 → workdir/boot_*.img4。parts_ready：除 TrustCache 外已由并行构建完成。"""
        self._jailbreak_guard("build")
        w = self.ctx.wk
        if not parts_ready:
            self._bind_build_volumes()
            log.log(f"构建启动组件 → {self.ctx.work}")
            self._build_parts()
        self._build_tc(w("boot_TC.img4"))
        log.log("五个组件构建完成：")
        for n in ("boot_iBSS", "boot_iBEC", "boot_DT", "boot_TC", "boot_KC"):
            f = w(n + ".img4")
            log.log(f"  {n}.img4  {os.path.getsize(f) if os.path.exists(f) else '缺'}")
        if not self.ctx.dry_run:
            self._write_manifest()
        self.ctx.close_source_mounts()
        return self.ctx.work

    COMPONENTS = ("iBSS", "iBEC", "DT", "KC", "TC", "logo")

    def _component_inputs(self):
        """每个启动组件真正依赖的输入（指纹）。只有自己的输入变了才重建，不因别层补丁变化连带重建 KC。"""
        t = self.ctx.t
        ids = lambda layer: [p.id for p in self.sel.get(layer, [])]
        common = dict(target=t["name"], mounts=t["mounts"], data_protection=t.get("data_protection", "encrypted"),
                      mode=selected_mode(t) if ios_major(t) >= 15 else None)
        raw = {"iBSS": dict(target=t["name"], ibss=ids("ibss")), "logo": dict(target=t["name"]),
               "iBEC": dict(target=t["name"], bootargs=t["bootargs"], root_part=t.get("root_part"), ibec=ids("ibec")),
               "DT": dict(common, dt=ids("dt")), "KC": dict(common, kc=ids("kc")),
               "TC": dict(common, rootfs=ids("rootfs"))}
        settings = self._rootfs_settings()
        if settings:
            # 开关决定层里装不装某些 Mach-O（温控、亮度代理…），TrustCache 要跟着重建；
            # 没有开关的目标不加这个键，指纹与以前相同
            raw["TC"]["settings"] = settings
        # 全部组件都用 -M IM4M 签名：ticket 换了（刷机后 extract-im4m）就得重签
        ticket = self._im4m_digest()
        return {name: hashlib.sha256(json.dumps(dict(value, im4m=ticket), sort_keys=True).encode()).hexdigest()[:16]
                for name, value in raw.items()}

    def _im4m_digest(self):
        if not self.ctx.im4m_is_fresh():
            return None
        with open(self.ctx.im4m(), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:16]

    def _component_file(self, name):
        return self.ctx.wk(f"boot_{name}.img4")

    def _stale_components(self):
        """输入变了或文件缺失的组件。旧 boot.json 没有指纹时按整体布局判断一次。"""
        path = Path(self.ctx.wk("boot.json"))
        boot = json.loads(path.read_text()) if path.is_file() else {}
        current = self._component_inputs()
        recorded = boot.get("inputs")
        if recorded is None:
            recorded = current if path.is_file() and self._boot_matches_layout() else {}
        return [n for n in self.COMPONENTS
                if not os.path.exists(self._component_file(n)) or recorded.get(n) != current[n]]

    def _write_manifest(self):
        path = Path(self.ctx.wk("boot.json"))
        old = json.loads(path.read_text()) if path.is_file() else {}
        manifest = dict(target=self.ctx.t["name"], version=self.ctx.t.get("os_version", "13.7"),
                        mounts=self.ctx.t["mounts"], bootargs=self.ctx.t["bootargs"],
                        data_protection=self.ctx.t.get("data_protection", "encrypted"),
                        patches={**old.get("patches", {}), **self.ctx.patch_reports},
                        selection={layer: [p.id for p in patches] for layer, patches in self.sel.items()},
                        inputs=self._component_inputs())
        if ios_major(self.ctx.t) >= 15:
            manifest["jailbreak_mode"] = selected_mode(self.ctx.t)
        path.write_text(json.dumps(manifest, indent=2) + "\n")

    def _refresh_components(self, stale):
        """只重建 stale 里的组件，其余原样复用。"""
        log.log(f"重建启动组件：{', '.join(stale)}（其余复用）")
        if self.ctx.dry_run:
            return
        self._bind_build_volumes()
        builders = {"iBSS": self._build_ibss, "iBEC": self._build_ibec, "DT": self._build_dt,
                    "KC": self._build_kc, "TC": self._build_tc, "logo": self._build_logo}
        for name in self.COMPONENTS:
            if name in stale:
                builders[name](self._component_file(name))
        self._write_manifest()
        self.ctx.close_source_mounts()

    def _bind_build_volumes(self):
        if self.ctx.installation and not self.ctx.dry_run:
            bind_volumes(self.ctx, self.ctx.t["mounts"]["system_b"], self.ctx.t["mounts"]["data_b"])

    def _build_parts(self):
        """不依赖 rootfs 的启动组件。TrustCache 要 patch-rootfs 产出的 cdhash，不在这里。"""
        w = self.ctx.wk
        self._build_ibss(w("boot_iBSS.img4"))
        self._build_ibec(w("boot_iBEC.img4"))
        self._build_dt(w("boot_DT.img4"))
        self._build_kc(w("boot_KC.img4"))
        self._build_logo(w("boot_logo.img4"))

    def _install_with_parts(self):
        """rootfs、patch-rootfs 与 _build_parts 并行（两边都要好几分钟）；rootfs.kernelcache 排在最后，等 KC。"""
        if self.ctx.dry_run:
            log.stage("rootfs")
            self.rootfs()
            log.stage("patch-rootfs")
            self.patch_rootfs()
            return
        self._bind_build_volumes()
        log.log(f"后台构建启动组件（TrustCache 除外）→ {self.ctx.work}")
        self.ctx.hold_source_mounts += 1
        pool = ThreadPoolExecutor(max_workers=1)
        self._parts = pool.submit(self._build_parts)
        try:
            log.stage("rootfs")
            self.rootfs()
            log.stage("patch-rootfs")
            self.patch_rootfs()
            self._parts.result()
        finally:
            pool.shutdown(wait=True)
            self._parts = None
            self.ctx.hold_source_mounts -= 1
            self.ctx.close_source_mounts()

    def _build_logo(self, out):
        if not self.ctx.dry_run:
            build_logo(self.ctx, out)

    def _build_ibss(self, out):
        log.log("iBSS…")
        if self.ctx.dry_run:
            return
        source = self.ctx.donor("ibss_src")
        for patch in self.sel.get("ibss", []):
            log.log(f"  ibss transform: {patch.id}")
            source = patch.apply(self.ctx, source)
        self.t.img4_sign(source, out, "ibss")

    def _build_ibec(self, out):
        log.log("iBEC（iBoot64Patcher boot-args + kairos root-matching + 签名）…")
        if self.ctx.dry_run:
            return
        patched = self.ctx.wk("iBEC.patched")
        kaired = self.ctx.wk("iBEC.kairos")
        source = self.ctx.donor("ibec_dec")
        for patch in self.sel.get("ibec", []):
            log.log(f"  ibec transform: {patch.id}")
            source = patch.apply(self.ctx, source)
        self.t.iboot_patch(source, patched, self.ctx.t["bootargs"])
        self.t.kairos(patched, kaired, self.ctx.t["root_part"])
        self.t.img4_sign(kaired, out, "ibec")
        self._prune([patched, kaired])

    def _build_dt(self, out):
        log.log("DeviceTree（选挂 dt patch + 签名 rdtr）…")
        dt = self.sel.get("dt", [])
        base = next((p for p in dt if p.role == "base"), None)
        if base is None:
            log.die("未选中 dt base（清单 bases['dt']）")
        if self.ctx.dry_run:
            return
        art = base.apply(self.ctx)
        arts = [art]
        for p in dt:
            if p.role == "transform":
                log.log(f"  dt transform: {p.id}")
                art = p.apply(self.ctx, art)
                arts.append(art)
        self.t.img4_sign(art, out, "rdtr")
        self._prune(arts)

    def _build_tc(self, out):
        log.log("TrustCache…")
        if self.ctx.dry_run:
            return
        daemon_dir = self.ctx.t.get("launchd_daemon_dir")
        if self.ctx.t.get("full_trustcache"):
            raw = TrustCache(self.ctx).build_full()
            self.t.img4_wrap_tc(raw, out)
        elif daemon_dir:
            res = TrustCache(self.ctx).build_launchd_cache(self.ctx.req(daemon_dir))
            self.t.img4_wrap_tc(res["raw"], out)
        else:
            # 原版静态 TC：img4 原样签 rtsc
            run([self.ctx.tool("img4"), "-i", self.ctx.donor("trustcache"),
                 "-o", out, "-M", self.ctx.im4m(), "-T", "rtsc"])

    def _build_kc(self, out):
        log.log("KernelCache（选挂 kc patch + mkcomplzss + watchtower + 签名 rkrn）…")
        kc = self.sel.get("kc", [])
        base = next((p for p in kc if p.role == "base"), None)
        if base is None:
            log.die("未选中 kc base（清单 bases['kc']）")
        if self.ctx.dry_run:
            return
        raw = base.apply(self.ctx)
        arts = [raw]
        for p in kc:
            if p.role == "transform":
                log.log(f"  kc transform: {p.id}")
                raw = p.apply(self.ctx, raw)
                arts.append(raw)
        self._pack_kc(raw, out)
        self.ctx.hook("kernel_built", raw)
        w = self.ctx.wk
        self._prune(arts + [w("kc.full.lzss"), w("kc.roundtrip.raw"), w("kc.stamped.raw"), w("mkcomplzss")])

    # 构建成功后留下的：启动包、kc.lzss（patch-rootfs 复用）、16 移植的类表缓存、16 KC 步骤要核对的 DT
    PRUNE_KEEP = {"kc.lzss", "transplant-cache", "DeviceTree.jsonc"}

    def _prune(self, paths):
        """删掉构建中间件：每步产物所在的工作目录顶层项（16 的步骤子目录整个删）。失败的构建走不到这里。"""
        work = Path(self.ctx.work).resolve()
        tops = set()
        for p in paths:
            try:
                rel = Path(p).resolve().relative_to(work)
            except ValueError:
                continue                    # 派生缓存等工作目录外的输入不动
            if rel.parts and rel.parts[0] not in self.PRUNE_KEEP and not rel.parts[0].startswith("boot_"):
                tops.add(work / rel.parts[0])
        for top in tops:
            if top.is_dir():
                shutil.rmtree(top)
            elif top.exists():
                top.unlink()

    def _final_kernel(self):
        """当前选择对应的 KC（complzss，即 kc.lzss）。启动包已按同一布局构建就复用，否则只构建 KC。"""
        lzss = self.ctx.wk("kc.lzss")
        if getattr(self, "_parts", None):
            log.log("等待后台 KC 构建…")
            self._parts.result()
            return lzss
        stale = self._stale_components()
        if not os.path.exists(lzss) or "KC" in stale:
            # 16 的 KC 移植步骤要核对本次 DT（工作目录 DeviceTree.jsonc）：单独跑 patch-rootfs 时
            # build 还没跑过，DT 缺失或过期就一起建（_refresh_components 按 DT→KC 顺序）
            self._refresh_components(["DT", "KC"] if "DT" in stale else ["KC"])
        return lzss

    def _pack_kc(self, raw, out):
        """raw 内核 → mkcomplzss → append_watchtower → img4 -R rkrn；roundtrip 校验。"""
        ref = self.ctx.donor(self.ctx.t.get("kernel_ref", "j96_kernel"))
        mklzss = self.ctx.wk("mkcomplzss")
        run(["cc", "-O2", "-I", self.ctx.local("tools/img4lib"),
             self.ctx.local("patches/lib/kcpack/mkcomplzss.c"),
             self.ctx.local("tools/img4lib/lzss.c"), "-o", mklzss])
        append_wt = self.ctx.local("patches/lib/kcpack/append_watchtower.py")
        lzss = self.ctx.wk("kc.lzss")
        full = self.ctx.wk("kc.full.lzss")
        stamped = self.ctx.wk("kc.stamped.raw")
        log.log("  内核版本串：" + kcversion.stamp(raw, stamped, self.ctx.t["device"].get("kernel_chip")))
        raw = stamped
        run([mklzss, raw, lzss])
        run([sys.executable, append_wt, ref, lzss, full])
        self.t.img4_sign_replace(ref, out, "rkrn", full)
        # roundtrip：解出的 raw 必须与输入一致
        rt = self.ctx.wk("kc.roundtrip.raw")
        self.t.img4_extract(out, rt)
        r = subprocess.run(["cmp", raw, rt], capture_output=True)
        if r.returncode != 0:
            log.die("KC roundtrip 校验失败：打包后解出与输入不一致")

    # ============================ boot ===============================
    def boot(self):
        self._jailbreak_guard("boot")
        w = self.ctx.wk
        imgs = {n: w(f"boot_{n}.img4") for n in ("iBSS", "iBEC", "DT", "TC", "KC")}
        if not self.ctx.dry_run:
            self._reboot_if_auto_dfu()      # 先让设备回 DFU，与构建重叠
        stale = self._stale_components()
        if stale:
            self._refresh_components(stale)
        if self.ctx.dry_run:
            log.log("dry-run：跳过设备发送。")
            return
        imgs["logo"] = w("boot_logo.img4")
        self.rd.dfu_ensure()
        self._identity_guard()
        send_chain(self.ctx, imgs, self.ctx.t.get("os_version", "13.7"))

    def _reboot_if_auto_dfu(self):
        """设备还在 ramdisk、LLB 位置是 logo（开机默认进 DFU）：直接重启，设备自己回到 DFU，不用手动按键。"""
        q = run([self.ctx.tool("irecovery"), "-q"], check=False, timeout=10).stdout or b""
        if b"MODE: DFU" in q or not self.rd.ready():
            return
        from .llb import Llb
        kind, _ = Llb(self.ctx, self.rd).current()
        if kind != "logo":
            log.log("设备在 ramdisk，LLB 是原版（开机进 iOS 12）：需要手动进 DFU")
            return
        log.log("LLB 已设为开机默认进 DFU：重启设备，等它回到 DFU…")
        # 后台延迟重启，让这条 SSH 先正常返回
        self.rd.sh("( /bin/sleep 1; /sbin/reboot ) >/dev/null 2>&1 &", check=False, timeout=20)

    def _apply_llb_mode(self):
        """端到端 --llb：设备还在 ramdisk 时设置开机方式。"""
        from .llb import Llb
        self.rd.ensure()
        llb = Llb(self.ctx, self.rd)
        if self.ctx.llb_mode == "dfu":
            llb.dfu()
        else:
            llb.restore()

    def _boot_matches_layout(self):
        if not self.ctx.installation:
            return True
        path = Path(self.ctx.wk("boot.json"))
        if not path.is_file():
            return False
        boot = json.loads(path.read_text())
        selection = {layer: [p.id for p in patches] for layer, patches in self.sel.items()}
        return (boot["target"] == self.ctx.t["name"]
                and boot["mounts"] == self.ctx.t["mounts"]
                and boot.get("data_protection", "encrypted") == self.ctx.t.get("data_protection", "encrypted")
                and boot["bootargs"] == self.ctx.t["bootargs"]
                and boot["selection"] == selection
                and (ios_major(self.ctx.t) < 15 or manifest_mode(boot) == selected_mode(self.ctx.t)))

    def _identity_guard(self):
        if not self.identity_check:
            return
        q = run([self.ctx.tool("irecovery"), "-q"], check=False, timeout=10).stdout or b""
        q = q.decode(errors="replace")
        dev = self.ctx.t["device"]
        model = dev["model"]
        if f"MODEL: {model}" not in q and model not in q.lower():
            log.die(f"连接的设备不是 {model}（irecovery -q 未匹配）。加 --no-identity-check 跳过。")

    def _ensure_iboot(self):
        """解密要求设备处于 DFU，进 ramdisk 后就无法补做，缺文件时必须在此之前完成。"""
        if self.ctx.dry_run:
            return
        derived = [os.path.normpath(os.path.join(self.ctx.derived_root, self.ctx.t["derived"][key]))
                   for key in ("ibss_src", "ibec_dec")]
        from .patch import Patch
        needs_device = any(type(p).prepare is not Patch.prepare for p in self.sel.get("ibec", []))
        if all(os.path.exists(path) for path in derived) and not needs_device:
            return      # 已解密、iBEC 补丁也没有要设备配合的准备：不需要 DFU（设备可能已在 ramdisk 里，识别分区先于安装）
        self.rd.dfu_ensure()
        self.ctx.derived("ibss_src")
        self.ctx.derived("ibec_dec")
        for patch in self.sel.get("ibec", []):
            patch.prepare(self.ctx)

    def all(self):
        """从头端到端：init（donor/派生输入、解密 iBSS/iBEC）→ 进 ramdisk → 重提 IM4M → 安装 → 构建 → 启动。"""
        self._jailbreak_guard("all")
        if not self.ctx.dry_run:
            self.ctx.hook("before_stage", "all")
        stages = [("init", self.init), ("ramdisk", self.ramdisk),
                  ("extract-im4m", self.extract_im4m), ("volumes", self.volumes)]
        stages += [(None, self._install_with_parts),
                   ("build", lambda: self.build(parts_ready=not self.ctx.dry_run))]
        stages.append(("boot", self.boot))
        self.done_stages = []        # 已完成的阶段：只有最后的启动失败时，refract.py 仍据此记下已装/启动包
        for name, run_stage in stages:
            if name == "boot" and self.ctx.llb_mode and not self.ctx.dry_run:
                self._apply_llb_mode()
            if name:
                log.stage(name)
            run_stage()
            self.done_stages.append(name or "install")


def build_logo(ctx, out):
    """开机 logo：原机 IPSW 里本机型（BuildManifest DeviceClass）的 AppleLogo，用本机 IM4M 签（APTicket 里有它的摘要）。
    iBEC 起来后显示，填上进内核之前的黑屏。"""
    src = ctx.wk("applelogo.im4p")
    with zipfile.ZipFile(ctx.ipsw_input(ctx.native)) as archive:
        manifest = plistlib.loads(archive.read("BuildManifest.plist"))
        identity = next(i for i in manifest["BuildIdentities"]
                        if i["Info"].get("DeviceClass") == ctx.t["device"]["model"])
        Path(src).write_bytes(archive.read(identity["Manifest"]["AppleLogo"]["Info"]["Path"]))
    run([ctx.tool("img4"), "-i", src, "-o", out, "-M", ctx.im4m()])


def send_chain(ctx, imgs, os_version):
    """设备在 DFU：gaster pwn → iBSS → iBEC → DeviceTree → TrustCache → KernelCache → bootx。"""
    import time
    irec = ctx.tool("irecovery")
    from . import generation
    for attempt in range(3):
        try:
            _send_chain_once(ctx, imgs, os_version, irec)
        except generation.IBootLost as e:
            # iBoot panic：设备自己回 DFU，从 pwn 开始重发
            if attempt == 2 or not wait_mode(irec, "DFU", 30):
                log.die(f"{e}，设备没回到 DFU")
            log.log(f"{e}（多为 iBoot panic），设备已回 DFU，从头重发启动链…")
            continue
        # iBoot panic / 启动链没接上（含 KernelCache 传一半断开）时设备几秒内回到 DFU（LLB=dfu）：
        # 看 30 秒，回来了就重发；最后一次也要看，三次都回 DFU 就报错，不让调用方空等开机。
        # 设备正常起来后不在 DFU，irecovery -q 会等到超时，所以按截止时间算
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(2)
            if _in_dfu(irec):
                log.log("设备回到 DFU（iBoot panic 或启动链未生效），重发启动链…")
                break
        else:
            return
    log.die("启动链连发 3 次设备都回到 DFU，启动失败")


def _in_dfu(irec):
    """不在 DFU 时 irecovery -q 会一直等设备，超时即视为不在。"""
    import subprocess
    try:
        return b"MODE: DFU" in (run([irec, "-q"], check=False, timeout=5).stdout or b"")
    except subprocess.TimeoutExpired:
        return False


def _send_chain_once(ctx, imgs, os_version, irec):
    import time
    # irecovery 的输出一律收进管道：进度直通终端/日志管道时 KC 偶发只传到 2.4% 就断（手动收输出则稳定）
    gaster = ctx.tool("gaster")
    log.step(1, 7, "准备 DFU（gaster pwn/reset）")
    q = run([irec, "-q"], check=False, timeout=10).stdout or b""
    if b"PWND" not in q:
        run([gaster, "pwn"], capture=False)
    run([gaster, "reset"], capture=False, check=False); wait_mode(irec, "DFU", 10)
    log.step(2, 7, "发送 iBSS"); run([irec, "-f", imgs["iBSS"]]); time.sleep(1); wait_mode(irec, "DFU", 10)
    log.step(3, 7, "发送 iBEC"); run([irec, "-f", imgs["iBEC"]])
    # iBEC 初始化完 USB 前就往里传（logo/DT/KC）偶尔会让它复位回 DFU：等到它以 Recovery 模式应答再发
    wait_mode(irec, "Recovery", 20)
    from . import generation
    if generation.ensure(ctx, irec):
        log.die("这台设备刷过机（NVRAM 里的标记已换新），启动包是按旧 ticket 签的：先进 ramdisk 重新 extract-im4m、安装")
    if getattr(ctx, "generation_switched", False):
        log.die("设备代次已切换（连的是另一台同型号设备？），启动包与系统记录属于原来那一代：确认设备后重新运行")
    if imgs.get("logo") and os.path.exists(imgs["logo"]):
        # iBEC：setpicture optmask，地址/大小缺省即刚上传的这张。0x1 刷新屏幕，0x4 按 restore 图处理：
        # 只有带 0x4 时 iBoot 才按设备颜色策略反色（白色机器白底黑苹果），bgcolor 管不到不透明的 logo 图。
        log.log("显示开机 logo")
        run([irec, "-f", imgs["logo"]], check=False)
        run([irec, "-c", "setpicture 0x5"], check=False)
    log.step(4, 7, "发送 DeviceTree")
    run([irec, "-f", imgs["DT"]]); run([irec, "-c", "devicetree"]); wait_mode(irec, "Recovery", 10)
    log.step(5, 7, "发送 TrustCache")
    run([irec, "-f", imgs["TC"]]); run([irec, "-c", "firmware"]); wait_mode(irec, "Recovery", 10)
    log.step(6, 7, "发送 KernelCache"); run([irec, "-f", imgs["KC"]])
    log.step(7, 7, f"启动 {'macOS' if ctx.t.get('userland') == 'mac' else 'iOS'} {os_version}（bootx）")
    run([irec, "-c", "bootx"])
    log.log("启动链已全部发送，观察设备屏幕。")
