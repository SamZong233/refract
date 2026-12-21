// xnu 移植代码在宿主内核里的挂钩跳板。寄存器/栈偏移由构建脚本按宿主内核传入（宏）。
// 约定：_hk_<名>_orig 是被替换的原指令（构建时写入），_hk_<名>_back 是跳回原处的 b（构建时写入）。
// 中途挂钩点后面紧跟函数调用，调用者保存寄存器（含 x30）在那里已经是死的，所以这里可以直接 bl。

.text
.p2align 2

// 模型的 as_aia_p 为空时换成默认会话、mask 清零（原版无条件写 audit_default_se）。
// personas_bootstrap 的模型是 bzero 出来的（CONFIG_AUDIT 才补默认会话），照抄会让 persona 凭据带 NULL，
// launchd 以 persona spawn 时 set_security_token 读 as_aia_p->ai_auid 空指针 panic。
.macro default_session
    cbnz x8, 1f
    adrp x8, audit_default_se
    add x8, x8, :lo12:audit_default_se
    mov x9, xzr
1:
.endm

// kauth_cred_create 内联的 kauth_cred_alloc：新凭据带上模型的 cr_audit（不加会话引用）
.globl _hk_cred_create
_hk_cred_create:
    ldp x8, x9, [CREATE_MODEL]
    default_session
    stp x8, x9, [CREATE_NEW]
.globl _hk_cred_create_back
_hk_cred_create_back:
    nop

// kauth_cred_update 内联的 kauth_cred_dup：带上 cr_audit 并 AUDIT_SESSION_REF
.globl _hk_cred_dup1
_hk_cred_dup1:
    ldp x8, x9, [DUP1_MODEL]
    default_session
    stp x8, x9, [DUP1_NEW]
    mov x0, x8
    bl refract_audit_cred_ref
.globl _hk_cred_dup1_back
_hk_cred_dup1_back:
    nop

// kauth_cred_copy_real 内联的 kauth_cred_dup
.globl _hk_cred_dup2
_hk_cred_dup2:
    ldp x8, x9, [DUP2_MODEL]
    default_session
    stp x8, x9, [DUP2_NEW]
    mov x0, x8
    bl refract_audit_cred_ref
.globl _hk_cred_dup2_back
_hk_cred_dup2_back:
    nop

// kauth_cred_free(cred, remove) 入口：AUDIT_SESSION_UNREF
.globl _hk_cred_free
_hk_cred_free:
    stp x0, x1, [sp, #-0x20]!
    str x30, [sp, #0x10]
    bl refract_audit_cred_unref
    ldr x30, [sp, #0x10]
    ldp x0, x1, [sp], #0x20
.globl _hk_cred_free_orig
_hk_cred_free_orig:
    nop
.globl _hk_cred_free_back
_hk_cred_free_back:
    nop

// forkproc：proc_update_creds_onproc(child) 之后 AUDIT_SESSION_PROCNEW
.globl _hk_procnew
_hk_procnew:
    mov x0, FORK_CHILD
    bl refract_audit_procnew
    mov x0, FORK_PARENT                 // SysV shm：子进程继承父进程的挂接
    mov x1, FORK_CHILD
    bl refract_shm_fork
.globl _hk_procnew_orig
_hk_procnew_orig:
    nop
.globl _hk_procnew_back
_hk_procnew_back:
    nop

// forkproc_free(p) 入口：AUDIT_SESSION_PROCEXIT
.globl _hk_forkfree
_hk_forkfree:
    stp x0, x30, [sp, #-0x10]!
    bl refract_audit_procexit
    ldr x0, [sp]
    bl refract_shm_forkfree
    ldp x0, x30, [sp], #0x10
.globl _hk_forkfree_orig
_hk_forkfree_orig:
    nop
.globl _hk_forkfree_back
_hk_forkfree_back:
    nop

// reap_child_locked：释放 p_ru 之后 AUDIT_SESSION_PROCEXIT(child)
.globl _hk_reap
_hk_reap:
    mov x0, REAP_CHILD
    bl refract_audit_procexit
.globl _hk_reap_orig
_hk_reap_orig:
    nop
.globl _hk_reap_back
_hk_reap_back:
    nop

// ipc_kobject_register_startup 入口：首次调用时登记 IKOT_AU_SESSIONPORT
.globl _hk_kobj
_hk_kobj:
    stp x0, x30, [sp, #-0x10]!
    bl refract_audit_startup
    ldp x0, x30, [sp], #0x10
.globl _hk_kobj_orig
_hk_kobj_orig:
    nop
.globl _hk_kobj_back
_hk_kobj_back:
    nop

// posix_spawn 端口动作 switch 的 PSPA_AU_SESSION 分支：audit_session_spawnjoin
.globl _hk_spawn
_hk_spawn:
    ldr x0, [sp, #SPAWN_TASK]
    ldur x1, [x29, #SPAWN_PORT]
    bl refract_audit_spawnjoin
    cbnz w0, 1f
.globl _hk_spawn_next
_hk_spawn_next:
    nop                                 // b 下一个端口动作
1:  SPAWN_RESTORE
    mov SPAWN_RET, w0
.globl _hk_spawn_done
_hk_spawn_done:
    nop                                 // b 收尾（错误码在 SPAWN_RET）

// exec_handle_sugid 的 handle_mac_transition 三条入口（各是一条 mov w23, #leave_sugid_clear）：
// 先按 VSUID/VSGID 换 euid/egid（CONFIG_SETUID 段），再回到原处；w0 是 mac_transition，要保住
.macro SUGID name
.globl _hk_\name
_hk_\name:
    stp x0, x30, [sp, #-0x10]!
    mov x0, SUGID_PROC
    ldr x1, [SUGID_VATTR]
    bl refract_exec_setuid
    ldp x0, x30, [sp], #0x10
.globl _hk_\name\()_orig
_hk_\name\()_orig:
    nop
.globl _hk_\name\()_back
_hk_\name\()_back:
    nop
.endm

SUGID sugid_uid
SUGID sugid_gid
SUGID sugid_mac

// proc_exit：workq_exit/throttle_lowpri_io 之后（xnu 在这里依次 shmexit、semexit）
// 另清掉这个进程 task 名下的 GPU 脏区环槽位（iogpu_compat.c）
.globl _hk_semexit
_hk_semexit:
    mov x0, SEMEXIT_PROC
    bl refract_shm_exit
    mov x0, SEMEXIT_PROC
    bl refract_sem_exit
    mov x0, SEMEXIT_PROC
    bl refract_iogpu_proc_gone
.globl _hk_semexit_orig
_hk_semexit_orig:
    nop
.globl _hk_semexit_back
_hk_semexit_back:
    nop

// exec_mach_imgact：_aio_exec 之后（xnu 在这里 shmexec、semexit）。refract_iogpu_proc_gone 按 p->task 清 GPU 脏区环槽位，
// 但这里 p->task 多半已换成新 task（还没有环），通常什么也清不掉；旧 task 的槽位靠 iogpu_compat.c 的第 1 道
// （旧 task 的端口销毁后 user client 释放）和第 3 道兜底回收，cookie 核对保证不会写错进程。留着这次调用无害。
.globl _hk_shmexec
_hk_shmexec:
    mov x0, EXEC_PROC
    bl refract_shm_exec
    mov x0, EXEC_PROC
    bl refract_sem_exit
    mov x0, EXEC_PROC
    bl refract_iogpu_proc_gone
.globl _hk_shmexec_orig
_hk_shmexec_orig:
    nop
.globl _hk_shmexec_back
_hk_shmexec_back:
    nop

// GPU 加速器 macOS->iOS 协议翻译（iogpu_compat.c）：函数入口挂钩，x0..x5 原样传给 C。
// C 返回 bit32=1：不进原函数，直接以低 32 位返回（x0 零扩展）；否则低 32 位写回 \reg 后重放原指令进原函数。
.macro IOGPU name, fn, reg
.globl _hk_\name
_hk_\name:
    stp x0, x1, [sp, #-0x40]!
    stp x2, x3, [sp, #0x10]
    stp x4, x5, [sp, #0x20]
    str x30, [sp, #0x30]
    bl \fn
    ldr x30, [sp, #0x30]
    tbnz x0, #32, 1f
    mov x9, x0
    ldp x4, x5, [sp, #0x20]
    ldp x2, x3, [sp, #0x10]
    ldp x0, x1, [sp], #0x40
    mov \reg, w9
.globl _hk_\name\()_orig
_hk_\name\()_orig:
    nop
.globl _hk_\name\()_back
_hk_\name\()_back:
    nop
1:  add sp, sp, #0x40
    mov w0, w0
    ret
.endm

IOGPU iogpu_newuc, refract_iogpu_newuc, w3      // IOGraphicsAccelerator2::newUserClient：w3 = 类型
IOGPU iogpu_dev, refract_iogpu_dev, w2          // AGXDevice::getTargetAndMethodForIndex：w2 = 序号
IOGPU iogpu_shared, refract_iogpu_shared, w1    // AGXSharedUserClient::externalMethod：w1 = 选择子
IOGPU iogpu_queue, refract_iogpu_queue, w1      // AGXCommandQueue::externalMethod：w1 = 选择子

// IOAccelSharedUserClient2::free(this) 入口（AGXSharedUserClient 没覆盖 free，与基类共用）：
// C 里按 vtable 认出 AGXSharedUserClient，清掉它的脏区环槽位；随后重放原指令进原函数
.globl _hk_iogpu_close
_hk_iogpu_close:
    stp x0, x30, [sp, #-0x10]!
    bl refract_iogpu_client_gone
    ldp x0, x30, [sp], #0x10
.globl _hk_iogpu_close_orig
_hk_iogpu_close_orig:
    nop
.globl _hk_iogpu_close_back
_hk_iogpu_close_back:
    nop

// IOMFB（legacy，CLCDTransaction）swap 提交入口：x0 = this，x1 = 记录，w2 = 大小（iOS 15 只收 0x318）。
// macOS 12 的记录 0x320：在 +0x2ea 插了 1 字节（其后字节字段整体后移 1），末尾追加 8 字节 double。
// 把 [0x2eb, 0x319) 前移 1 字节、大小改 0x318，丢掉两处新增。函数入口 x30 还活着：只用 x9-x11，不调用。
.globl _hk_clcd_swap
_hk_clcd_swap:
    cmp w2, #0x320
    b.ne 2f
    add x9, x1, #0x2ea
    mov x10, #0x2e
1:  ldrb w11, [x9, #1]
    strb w11, [x9], #1
    subs x10, x10, #1
    b.ne 1b
    mov w2, #0x318
2:
.globl _hk_clcd_swap_orig
_hk_clcd_swap_orig:
    nop
.globl _hk_clcd_swap_back
_hk_clcd_swap_back:
    nop

// AppleMobileADBE0::getBlock(this, ?, block, sub, in, nIn, out, outSize) 入口：iOS 只认块 0x13。
// macOS IOMobileFramebufferGetDigitalOutMode 取块 0x3f（0x28 字节，+4 color ID、+8 timing ID），
// 填 personality 里 ColorElements/TimingElements 的当前元素 ID；其余块原样进原函数。入口 x30 还活着：只用 x9，不调用。
.globl _hk_adbe_getblock
_hk_adbe_getblock:
    cmp w2, #0x3f
    b.ne 1f
    cbz x6, 1f
    cmp x7, #0x28
    b.lo 1f
    stp xzr, xzr, [x6]
    stp xzr, xzr, [x6, #0x10]
    str xzr, [x6, #0x20]
    mov w9, #ADBE_COLOR_ID
    str w9, [x6, #4]
    mov w9, #ADBE_TIMING_ID
    str w9, [x6, #8]
    mov w0, #0
    ret
1:
.globl _hk_adbe_getblock_orig
_hk_adbe_getblock_orig:
    nop
.globl _hk_adbe_getblock_back
_hk_adbe_getblock_back:
    nop

// AppleMobileADBE0::setDigitalOutMode(this, color, timing) 入口（IOMFB 选择子 0x17）：iOS 只给外接数字输出用，
// 内屏走到这里返回失败，macOS CA 设当前模式失败就 abort（failed to set internal panel mode）。
// 设的正是 personality 里发布的内屏模式（唯一一个）时是空操作，返回成功；其余原样进原函数。
.globl _hk_adbe_setmode
_hk_adbe_setmode:
    cmp w1, #ADBE_COLOR_ID
    b.ne 1f
    cmp w2, #ADBE_TIMING_ID
    b.ne 1f
    mov w0, #0
    ret
1:
.globl _hk_adbe_setmode_orig
_hk_adbe_setmode_orig:
    nop
.globl _hk_adbe_setmode_back
_hk_adbe_setmode_back:
    nop

// IODTNVRAM 变量权限查表（verifyPermission 里内联展开的 getVariablePermission）落到默认项时：
// Mac 专用变量的写（及其它未知操作）改按 KernelOnly 项（com.apple.System.sep.art 那项）处理，用户态写不进去；
// 读和删改按本文件里的零权限项（.Lnvram_perm_root）处理：只有 root（IOUserClient::clientHasPrivilege
// administrator）、带 nvram 读/写 entitlement 的进程和内核能读、能删。早先装的系统里已经写进去的这些变量
// 因此 `sudo nvram -p` 看得到、`sudo nvram -d <名>` 删得掉，空间能腾出来；普通用户的 `nvram -p` 仍看不到。
// J81 NVRAM 共 8KB，common 分区只有 2032 字节，com.apple.System.sep.art 也存在里面；bluetoothd、airportd、
// FindMy、安装器写的 Mac 变量（Mac 固件开机用，iOS 的 iBoot 不读）把分区塞满后，睡眠存 ART 写不进去，
// AppleSEPManager panic "Error (-536870212) capturing sleep ART"。
// x21 = 变量名，出口 x8 = 权限项；只用 x8-x10、x16、x17。
// 名单（.Lnvram_mac_vars）：一项一个 .asciz，完整变量名精确匹配；以 * 结尾的项按前缀匹配（* 只能放在末尾）；
// 空串结束。表没有项数上限：adr 够得着 ±1MB，循环只认结尾空串。名单只放 j81 的 iBoot（iBEC 字符串里没有）和
// 内核权限表都不用的 Mac 变量；内核自己读写不受 KernelOnly 限制。
// 局限：这是名单外放行的黑名单，没列进来的 Mac 变量照样能写满分区（核对方法见 docs/j81/macos12.md 的 NVRAM 一条）。
// w20 = 操作（verifyPermission 0xfffffff00773221c 序言 mov x20, x0，到钩子处没再写过）：xnu IONVRAMOperation，
// 0 Init、1 Read、2 Write、3 Delete、4 Obliterate、5 Reset。已在 21G115 宿主内核 j81 上核对：
// 直接调用方 mov w0, #1（getProperty/copyProperties 三处）、#2（setProperty）、#3（removeProperty）；
// 函数里 sub w9, w20, #3 / cmp w9, #3 / b.hs 把 3..5 归到删除分支（NeverAllowedToDelete bit4、ResetNVRAMOnlyDelete bit3），
// cmp w20, #2 进写分支、cmp w20, #1 进读分支，其余（0）一律拒绝。权限位：bit0 UserWrite、bit2 KernelOnly
// （tbnz w24, #2 直接返回"是否内核"）、bit5 SystemReadHidden、bit6 FullAccess。零权限项下：读 = 内核|root|读 entitlement；
// 删 = 内核|root|写 entitlement（系统 GUID 下另有内核自己的名单/entitlement 要求，与这里无关）。
// 0（Init）也留在 KernelOnly：零权限项下它会被拒，改了反而变行为。
// 白名单留作以后的方案（暂不实施）：x23 = GUID，只对 w20 == 2 查白名单、读和删照旧放行即可；白名单至少要有 iBoot 读的变量（内核 0xfffffff007104660 起
// 21 项的系统变量表：auto-boot、boot-args 等）和 battery-health（powerd 的电池健康只存这里）。macOS 还会写哪些
// 默认项变量没有清点过，贸然收紧会让写入静默失败，所以暂不改。
.globl _hk_nvram_perm
_hk_nvram_perm:
    adr x9, .Lnvram_mac_vars
1:  ldrb w10, [x9]
    cbz w10, 4f
    mov x16, x21
2:  ldrb w10, [x9], #1
    cmp w10, #0x2a                      // '*'：前缀已全部吻合
    b.eq 7f
    ldrb w17, [x16], #1
    cmp w10, w17
    b.ne 3f
    cbnz w10, 2b
7:  cmp w20, #1                         // 1 读：零权限项（只给 root/entitlement/内核）
    b.eq 8f
    sub w10, w20, #3
    cmp w10, #3                         // 3 删、4 Obliterate、5 Reset：同上，留存的变量能删掉腾空间
    b.lo 8f
    adrp x8, nvram_perm_kernel_only     // 2 写及其余：KernelOnly
    add x8, x8, :lo12:nvram_perm_kernel_only
    b 5f
8:  adr x8, .Lnvram_perm_root
    b 5f
3:  cbz w10, 1b
6:  ldrb w10, [x9], #1
    cbnz w10, 6b
    b 1b
4:  adrp x8, nvram_perm_default
    add x8, x8, :lo12:nvram_perm_default
5:
.globl _hk_nvram_perm_back
_hk_nvram_perm_back:
    nop
.Lnvram_mac_vars:
    .asciz "Bluetooth*"                 // bluetoothd：BluetoothInfo（配对设备，几百字节）、BluetoothUHEDevices
    .asciz "bluetooth*"                 // bluetoothd：bluetoothInternalControllerInfo、bluetoothActiveControllerInfo、
                                        // bluetoothExternalDongleFailed、bluetoothHostControllerSwitchBehavior
    .asciz "preferred-networks"         // airportd：已知 Wi-Fi（给 Mac 固件联网恢复用）
    .asciz "preferred-count"
    .asciz "fmm-*"                      // FindMyMacd：fmm-mobileme-token(-FMM) 令牌（几百字节以上）、fmm-computer-name、
                                        // 远程锁定/抹盘的 fmm-*；拦了以后“查找我的 Mac”开不了
    .asciz "efi-*"                      // bless、diskmanagementd、固件更新程序：efi-boot-device(-data) 等 Mac EFI
                                        // 启动/恢复/更新变量（XML 设备路径，几百字节）
    .asciz "LocationServicesEnabled"
    .asciz "prev-lang:kbd"              // 它和 SystemAudioVolume 在内核 21 项系统变量表里（xnu 通用表，给 Mac 固件），
                                        // j81 的 iBEC 字符串里没有，不读
    .asciz "prev-lang-diags:kbd"
    .asciz "lca_has_keyboard"
    .asciz "IASInstallPhaseList"
    .asciz "IASCurrentInstallPhase"
    .asciz "SystemAudioVolume"
    .asciz "SystemAudioVolumeDB"
    .byte 0
// 零权限项：与权限表项同形（+0 名字指针，+8 权限位）；宿主在钩子后只读 [x8, #8]，+0 不用。
// +0 故意填非零标记：这项可能落在 cave 末尾，全零的话跨进程续建时 cave 分配器（只认非零内容）会把它当空闲区
// 分给别的步骤，权限位被代码覆盖。16 字节对齐后，分配起点（都按 16 对齐）只可能是 +0（非零，不会给）或 +16 之后。
    .p2align 4
.Lnvram_perm_root:
    .ascii "rfctroot"
    .quad 0
