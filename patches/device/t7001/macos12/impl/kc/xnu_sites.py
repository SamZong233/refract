"""J81（iPad Air 2 Wi-Fi）iPadOS 15.8.8 19H422 内核上 xnu 移植（审计会话、setuid）的挂钩点与内部函数。

内核：kernelcache.release.ipad5b，xnu-8020.241.44~1/RELEASE_ARM64_T7000。地址都是未滑动的虚拟地址；
words 是挂钩点的原指令，构建时逐字核对，对不上就拒绝（换了内核不会打错地方）。
内部函数来自静态分析（符号化签名 + 调用关系 + 与 xnu 源码对照），导出函数构建时从内核符号表取。
"""

KERNEL_VERSION = b"root:xnu-8020.241.44~1/RELEASE_ARM64_T7000"

# 挂钩点：site 起始地址、原指令、被替换条数（mid 点不重放；entry/replay 点在跳板里重放第一条）
SITES = {
    # kauth_cred_create 内联 kauth_cred_alloc：adrp/add x8=&audit_default_se; stp x8,xzr,[sp,#0x80]
    "cred_create": dict(site=0xfffffff007553190, words=(0xb0001408, 0x91228108, 0xa9087fe8), replay=False),
    # kauth_cred_update 内联 kauth_cred_dup：...; str x8,[sp,#0x80]
    "cred_dup1": dict(site=0xfffffff007554d28, words=(0x90001408, 0x91228108, 0xf90043e8), replay=False),
    # kauth_cred_copy_real 内联 kauth_cred_dup：...; str x8,[sp,#0x110]
    "cred_dup2": dict(site=0xfffffff007555aa0, words=(0xf00013e8, 0x91228108, 0xf9008be8), replay=False),
    # kauth_cred_free 入口：sub sp, sp, #0x60
    "cred_free": dict(site=0xfffffff0075538ac, words=(0xd10183ff,), replay=True),
    # forkproc：add x0, x20, #0xd8（fdt_fork 参数，紧跟内联的 proc_update_creds_onproc）
    "procnew": dict(site=0xfffffff00757d188, words=(0x91036280,), replay=True),
    # forkproc_free 入口：stp x24, x23, [sp, #-0x40]!
    "forkfree": dict(site=0xfffffff00757d5b0, words=(0xa9bc5ff8,), replay=True),
    # reap_child_locked：zfree(p_ru) 之后 mov x0, x19（persona_proc_drop 参数）
    "reap": dict(site=0xfffffff007579248, words=(0xaa1303e0,), replay=True),
    # ipc_kobject_register_startup 入口：sub sp, sp, #0x30
    "semexit": dict(site=0xfffffff00757863c, words=(0xb9400308,), replay=True),  # proc_exit：ldr w8, [x24]（x19=p）
    "shmexec": dict(site=0xfffffff00756f37c, words=(0x79482a68,), replay=True),  # exec_mach_imgact：_aio_exec 之后 ldrh w8, [x19, #0x414]
    # GPU macOS->iOS 协议翻译（iogpu_compat.c），均为函数入口
    "iogpu_newuc": dict(site=0xfffffff00665d7d0, words=(0xd10543ff,), replay=True),   # IOGraphicsAccelerator2::newUserClient：sub sp, sp, #0x150
    "iogpu_dev": dict(site=0xfffffff00668259c, words=(0xa9bd57f6,), replay=True),     # AGXDevice::getTargetAndMethodForIndex：stp x22, x21, [sp, #-0x30]!
    "iogpu_shared": dict(site=0xfffffff0066a5e60, words=(0x7100403f,), replay=True),  # AGXSharedUserClient::externalMethod：cmp w1, #0x10
    "iogpu_queue": dict(site=0xfffffff00667d0dc, words=(0x7104003f,), replay=True),   # AGXCommandQueue::externalMethod：cmp w1, #0x100
    # IOAccelSharedUserClient2::free 入口（IOAcceleratorFamily2；AGXSharedUserClient vtable 的 free 槽直接指向它）：
    # stp x20, x19, [sp, #-0x20]!（重放这一条）；后几条 stp x29, x30 / add x29 / mov x19, x0 / ldr x0, [x0, #0xe0] 只核对
    "iogpu_close": dict(site=0xfffffff006654520, words=(0xa9be4ff4, 0xa9017bfd, 0x910043fd, 0xaa0003f3, 0xf9407000),
                        replay=True),
    # IOMFB swap 提交（CLCDTransaction 大小检查函数入口：sub sp, sp, #0x40）：macOS 0x320 记录转 iOS 0x318
    "clcd_swap": dict(site=0xfffffff0067efa80, words=(0xd10103ff,), replay=True),
    # AppleMobileADBE0::getBlock 入口（mov x8, x0）：块 0x3f 当前数字输出模式（kc/adbe_digital_modes.py 配套）
    "adbe_getblock": dict(site=0xfffffff006cb50d0, words=(0xaa0003e8,), replay=True),
    # AppleMobileADBE0::setDigitalOutMode 入口（stp x22, x21, [sp, #-0x30]!）：设内屏那唯一的模式时空操作返回成功
    "adbe_setmode": dict(site=0xfffffff006cb425c, words=(0xa9bd57f6,), replay=True),
    # verifyPermission 查 NVRAM 变量权限落到默认项：adrp/add x8=&默认项（hooks.S hk_nvram_perm）
    "nvram_perm": dict(site=0xfffffff007733c90, words=(0xb0ffce88, 0x912e0108), replay=False),
    "kobj": dict(site=0xfffffff0077b1c60, words=(0xd100c3ff,), replay=True),
    # exec_handle_sugid 的 handle_mac_transition 入口：mov w23, #leave_sugid_clear
    "sugid_uid": dict(site=0xfffffff0075703c0, words=(0x52800017,), replay=True),   # VSUID 且 euid 不同 / 不在 VSGID 组
    "sugid_gid": dict(site=0xfffffff007570784, words=(0x52800037,), replay=True),   # 在 VSGID 组但 egid 不同
    "sugid_mac": dict(site=0xfffffff007570390, words=(0x52800037,), replay=True),   # 非 setuid，仅 MAC 标签迁移
}

# 按字改：(地址, 原指令, 新指令)
WORDS = {
    # battery-health 不拦：powerd 的电池健康状态只存这里（约 282 字节），锁成 KernelOnly 后读不到，
    # 系统信息显示"建议维修/最大容量 —"。其余 Mac 变量仍由 hooks.S hk_nvram_perm 拦，common 余量够放它和睡眠 ART。
    # mount_common：SECURE_KERNEL 强制 mnt_flag |= MNT_NOSUID（orr w9, w8, #0x8 -> mov w9, w8）
    "mount_nosuid": (0xfffffff00730f60c, 0x321d0109, 0x2a0803e9),
    # 同处 MNT_MULTILABEL 分支合并进来的 NOSUID（mov w9, #0x8 -> #0，后接 movk #0x400 lsl 16）
    "mount_nosuid_ml": (0xfffffff00730f620, 0x52800109, 0x52800009),
}

# AGXSharedUserClient 的 vtable（对象 +0 存的值，即 ZTV+0x10；构造函数 0xfffffff006672164、0xfffffff0066a6c60 处
# adrp/add x8 取它写进对象，元类 0xfffffff007a4d5f0 以 "AGXSharedUserClient" 注册）。
# 槽位序号取自 __ZTV12IOUserClient：free 14、externalMethod 168。free 槽不是 AGX 的覆盖，而是基类
# IOAccelSharedUserClient2 的 free（它自己的 vtable 0xfffffff006f251a8 也指向同一函数），所以 C 里要按 vtable 过滤。
AGX_SHARED_VTABLE = 0xfffffff006f31d28

# 按 8 字节核对（不改）：(地址, 原值)。构建时对不上就拒绝
QWORDS = {
    "agx_shared_free": (AGX_SHARED_VTABLE + 8 * 14, 0xfffffff006654520),             # -> iogpu_close 挂钩点
    "agx_shared_external_method": (AGX_SHARED_VTABLE + 8 * 168, 0xfffffff0066a5e60),  # -> iogpu_shared 挂钩点
}

# posix_spawn 端口动作循环（PSPA_AU_SESSION 分支用）：继续下一项 / 出错收尾 / 出错前恢复 x24
SPAWN = dict(next=0xfffffff007573080, next_word=0x91000718,
             done=0xfffffff007573654, done_word=0x52800014,
             restore=0xfffffff007573258, restore_word=0xf9401ff8,        # ldr x24, [sp, #0x38]
             # 端口动作第一遍预校验（先于上面那张分发表）：type 2 原指向 done（没编 CONFIG_AUDIT，落进 default=EINVAL），
             # 改成与 SPECIAL(0) 同一项（继续下一项）。表 0xfffffff007574708，基址 = adr x15 那条 0xfffffff007572c9c
             precheck_table=0xfffffff007574708, precheck_base=0xfffffff007572c9c)

# AppleH7GADBE0 personality 里 ColorElements/TimingElements 的当前元素 ID（getBlock 块 0x3f 返回它们）
DIGITAL_COLOR_ID = 1
DIGITAL_TIMING_ID = 1

DEFINES = {
    # bootstate.c：开机清"远程启动"标记，让 panic 后原厂链按 Local 提取日志。0x20e029000 bit6=LLB 已锁存、
    # bit5=Remote（iBSS 0x18038e1d4 在 GPIO 0xd03 的 (cfg&0x6e)==2 时置位，只置不清；iBoot 0x870012500 读它）；
    # 0x20e029054 bit0 内核 panic 标志；GPIO 0xd03 = 107 号，配置寄存器 0x20e300000 + 107*4，运行时 0x70202
    # （PCIe 驱动按 function-debug_gpio 配置，开机/唤醒都会重设，只读观察用）（DT：wdt function-panic_notify / apcie function-debug_gpio，
    # 内核只有 -panic_notify 才用）。
    "BOOTSTATE_SCRATCH_PA": "0x20e029000ull",
    "BOOTSTATE_FLAG_PA": "0x20e029054ull",
    "BOOTSTATE_GPIO_PA": "0x20e3001acull",
    "BOOTSTATE_SCRATCH_CLEAR": "0x20u",
    "ADBE_COLOR_ID": str(DIGITAL_COLOR_ID),
    "ADBE_TIMING_ID": str(DIGITAL_TIMING_ID),
    "CREATE_MODEL": "x22, #0x68",        # 模型凭据 +0x80（x22 = 模型 +0x18）
    "CREATE_NEW": "sp, #0x80",
    "DUP1_MODEL": "x26, #0x68",
    "DUP1_NEW": "sp, #0x80",
    "DUP2_MODEL": "sp, #0x80",
    "DUP2_NEW": "sp, #0x110",
    "FORK_CHILD": "x20",
    "REAP_CHILD": "x19",
    "FORK_PARENT": "x19",                # forkproc：mov x19, x0（父进程）
    "SEMEXIT_PROC": "x19",
    "EXEC_PROC": "x19",
    "UTHREAD_UU_FLAG": "0x5f8",
    "SPAWN_TASK": "0x60",                # get_threadtask(imgp->ip_new_thread)
    "SPAWN_PORT": "-0xe0",               # 已 copyin 的端口
    "SPAWN_RESTORE": "ldr x24, [sp, #0x38]",
    "SPAWN_RET": "w26",
    "SUGID_PROC": "x19",
    "SUGID_VATTR": "x20, #0x30",         # imgp->ip_origvattr
    "VA_MODE": "0x4c",
    "VA_UID": "0x44",
    "VA_GID": "0x48",
}

# 宿主内部函数/数据（未导出）
SYMBOLS = {
    "nvram_perm_default": 0xfffffff007104b80,       # IONVRAM 权限表末尾的默认项（FullAccess）
    "nvram_perm_kernel_only": 0xfffffff007104b50,   # 权限表 com.apple.System.sep.art 项（KernelOnly）
    "agx_shared_user_client_vtable": AGX_SHARED_VTABLE,  # iogpu_compat.c refract_iogpu_client_gone 比对用
    "audit_default_se": 0xfffffff0077d48a0,
    "kauth_cred_update": 0xfffffff00755490c,
    "kauth_cred_proc_update": 0xfffffff007584c10,
    "set_security_token": 0xfffffff00758b530,
    "ipc_object_copyin": 0xfffffff00714d154,
    "ipc_object_copyout": 0xfffffff00714de24,
    "ipc_kobject_make_send_lazy_alloc_port": 0xfffffff00716f0ec,
    "ipc_port_lock": 0xfffffff00714cd34,
    "ipc_kobject_dealloc_port_and_unlock": 0xfffffff00716e748,
    "ipc_kobject_register_startup": 0xfffffff0077b1c60,
    "enodev": 0xfffffff0075b39dc,
    "enodev_strat": 0xfffffff0075b39e4,
    "kauth_cred_setresuid": 0xfffffff007554800,
    "kauth_cred_setresgid": 0xfffffff007554eb4,
    "writev_nocancel": 0xfffffff0075b4e64,
    "unix_syscall_return": 0xfffffff007685cb4,          # sysent[412]：跳共享 writev，无取消点检查
}
