/*
 * 审计会话：移植自 xnu-10002.1.13 bsd/security/audit/audit_session.c、osfmk/kern/audit_sessionport.c、
 * bsd/security/audit/audit_syscalls.c（getauid/setauid/getaudit_addr/setaudit_addr）。
 * 宿主是没编 CONFIG_AUDIT 的 iOS 15 内核（15.8.8 回移了 10002 的 block 式凭据接口），差异：
 *   - 会话表照 8020 用读写锁 + 链表（宿主没有 SMR 接口）；p_audit_mlock 换成一把全局锁。
 *   - 没有审计日志流水线：会话事件的 BSM 记录同步编码后直接投给 /dev/auditsessions。
 *   - kauth_cred_proc_update 是宿主回移版：(p, setugid, block)，block 返回派生出的凭据；
 *     LAZY 语义 = 不置 P_SUGID，凭据变了就 set_security_token。
 *   - suser() 不记 p_acflag；MAC 钩子宿主没有，略。
 *   - 默认会话就是宿主内核里的 audit_default_se（aia 后跟 refcnt/procnt，布局相同）。
 * 全部可变状态放在 G 里（链接到 __DATA 段尾空闲区，开机内容不保证；启动钩子里按 magic 判断首次，
 * 把整个可写区——包括其它文件的 .bss——一起清零）。
 */
typedef unsigned char uint8_t;
typedef unsigned short uint16_t;
typedef unsigned int uint32_t;
typedef unsigned long uint64_t;
typedef long int64_t;
typedef int int32_t;
typedef unsigned long size_t;
typedef uint64_t user_addr_t;
typedef int au_asid_t;
typedef uint32_t au_id_t;
typedef int pid_t;
typedef int dev_t;
typedef uint32_t mach_port_name_t;
typedef int kern_return_t;
typedef struct proc *proc_t;
typedef struct ucred *kauth_cred_t;
typedef struct ipc_port *ipc_port_t;
typedef void *task_t;
typedef void *ipc_space_t;
typedef void *lck_mtx_t;
typedef void *lck_rw_t;
typedef _Bool bool;
#define NULL ((void *)0)
#define true 1
#define false 0

/* ---- 宿主布局（J81 iPadOS 15.8.8 19H422，由 build.py 核对） ---- */
#define CRED_SIZE       0x90
#define CRED_AUDIT      0x80
#define PROC_TASK       0x10
#define TASK_ITK_SPACE  0x308
#define PORT_KOBJECT    0x48
#define IO_BITS_ACTIVE  0x80000000u
#define IO_BITS_KOTYPE  0x000003ffu
#define IKOT_AU_SESSIONPORT 33

/* ---- 常量 ---- */
#define EPERM 1
#define ESRCH 3
#define EINTR 4
#define ENXIO 6
#define ENOMEM 12
#define EBUSY 16
#define EINVAL 22
#define ENOTTY 25
#define EAGAIN 35
#define ENOSYS 78
#define KERN_SUCCESS 0
#define KERN_INVALID_CAPABILITY 20
#define MACH_PORT_NULL 0u
#define MACH_PORT_DEAD 0xffffffffu
#define MACH_PORT_VALID(n) ((n) != MACH_PORT_NULL && (n) != MACH_PORT_DEAD)
#define MACH_MSG_TYPE_MOVE_SEND 17
#define MACH_MSG_TYPE_COPY_SEND 19
#define IPC_OBJECT_COPYIN_FLAGS_ALLOW_IMMOVABLE_SEND 0x1
#define IP_NULL ((ipc_port_t)0)
#define IP_DEAD ((ipc_port_t)~0ul)
#define IP_VALID(p) ((p) != IP_NULL && (p) != IP_DEAD)
#define Z_WAITOK 0x0000
#define Z_NOWAIT 0x0001
#define Z_ZERO 0x0004
#define Z_NOFAIL 0x8000
#define PSOCK 24
#define PCATCH 0x100
#define THREAD_UNINT 0
#define THREAD_INTERRUPTIBLE 1
#define THREAD_AWAKENED 0
#define LCK_SLEEP_DEFAULT 0
#define PID_MAX 99999
#define AU_DEFAUDITID ((au_id_t)-1)
#define AU_DEFAUDITSID 0
#define AU_ASSIGN_ASID (-1)
#define AU_IPv4 4
#define AU_IPv6 16
#define ASSIGNED_ASID_MIN (PID_MAX + 1)
#define ASSIGNED_ASID_MAX (0xFFFFFFFFu - 1)
#define PRIV_AUDIT_SESSION_PORT 1017
#define AU_SESSION_FLAG_HAS_GRAPHIC_ACCESS 0x0010
#define AU_SESSION_FLAG_HAS_CONSOLE_ACCESS 0x2000
#define AU_SESSION_FLAG_HAS_AUTHENTICATED  0x4000
#define MAXAUDITDATA (0x8000 - 1)
#define POLLIN 0x0001
#define POLLRDNORM 0x0040
#define DEVFS_CHAR 0
#define DEVFS_CLONE_ALLOC 1
#define UID_ROOT 0
#define GID_WHEEL 0
#define minor(d) ((int)((d) & 0xffffff))
#define makedev(x, y) ((dev_t)(((x) << 24) | (y)))

#define IOC_OUT 0x40000000u
#define IOC_IN 0x80000000u
#define IOC_VOID 0x20000000u
#define _IOC(inout, g, n, len) ((inout) | (((len) & 0x1fff) << 16) | ((g) << 8) | (n))
#define _IO(g, n) _IOC(IOC_VOID, (g), (n), 0)
#define _IOR(g, n, t) _IOC(IOC_OUT, (g), (n), sizeof(t))
#define _IOW(g, n, t) _IOC(IOC_IN, (g), (n), sizeof(t))
#define FIONBIO _IOW('f', 126, int)
#define FIONREAD _IOR('f', 127, int)
#define AUDITSDEV_IOBASE 'S'
#define AUDITSDEV_GET_QLEN        _IOR(AUDITSDEV_IOBASE, 1, uint32_t)
#define AUDITSDEV_GET_QLIMIT      _IOR(AUDITSDEV_IOBASE, 2, uint32_t)
#define AUDITSDEV_SET_QLIMIT      _IOW(AUDITSDEV_IOBASE, 3, uint32_t)
#define AUDITSDEV_GET_QLIMIT_MIN  _IOR(AUDITSDEV_IOBASE, 4, uint32_t)
#define AUDITSDEV_GET_QLIMIT_MAX  _IOR(AUDITSDEV_IOBASE, 5, uint32_t)
#define AUDITSDEV_FLUSH           _IO(AUDITSDEV_IOBASE, 6)
#define AUDITSDEV_GET_MAXDATA     _IOR(AUDITSDEV_IOBASE, 7, uint32_t)
#define AUDITSDEV_GET_ALLSESSIONS _IOR(AUDITSDEV_IOBASE, 100, uint32_t)
#define AUDITSDEV_SET_ALLSESSIONS _IOW(AUDITSDEV_IOBASE, 101, uint32_t)
#define AUDITSDEV_GET_INSERTS     _IOR(AUDITSDEV_IOBASE, 200, uint64_t)
#define AUDITSDEV_GET_READS       _IOR(AUDITSDEV_IOBASE, 201, uint64_t)
#define AUDITSDEV_GET_DROPS       _IOR(AUDITSDEV_IOBASE, 202, uint64_t)

/* ---- 用户 ABI ---- */
struct au_mask { uint32_t am_success, am_failure; };
struct au_tid_addr { uint32_t at_port; uint32_t at_type; uint32_t at_addr[4]; };
typedef struct auditinfo_addr {
	au_id_t ai_auid;
	struct au_mask ai_mask;
	struct au_tid_addr ai_termid;
	au_asid_t ai_asid;
	uint64_t ai_flags;
} auditinfo_addr_t;
struct au_session { auditinfo_addr_t *as_aia_p; struct au_mask as_mask; };
_Static_assert(sizeof(auditinfo_addr_t) == 0x30, "auditinfo_addr");
_Static_assert(sizeof(struct au_session) == 0x10, "au_session");

/* ---- 宿主内核接口（地址由链接符号表给出） ---- */
extern char audit_default_se[];
extern void *memcpy(void *, const void *, size_t);
extern void *memset(void *, int, size_t);
extern int memcmp(const void *, const void *, size_t);
extern int bcmp(const void *, const void *, size_t);
extern int copyin(user_addr_t, void *, size_t);
extern int copyout(const void *, user_addr_t, size_t);
extern void *kalloc_data(size_t, int);
extern void kfree_data(void *, size_t);
extern void *lck_grp_alloc_init(const char *, void *);
extern lck_mtx_t *lck_mtx_alloc_init(void *, void *);
extern void lck_mtx_free(lck_mtx_t *, void *);
extern void lck_mtx_lock(lck_mtx_t *);
extern void lck_mtx_unlock(lck_mtx_t *);
extern int lck_mtx_sleep(lck_mtx_t *, int, void *, int);
extern lck_rw_t *lck_rw_alloc_init(void *, void *);
extern void lck_rw_lock_shared(lck_rw_t *);
extern void lck_rw_unlock_shared(lck_rw_t *);
extern void lck_rw_lock_exclusive(lck_rw_t *);
extern void lck_rw_unlock_exclusive(lck_rw_t *);
extern int msleep(void *, lck_mtx_t *, int, const char *, void *);
extern void wakeup(void *);
extern kauth_cred_t kauth_cred_proc_ref(proc_t);
extern void kauth_cred_unref(kauth_cred_t *);
extern int kauth_cred_issuser(kauth_cred_t);
extern int suser(kauth_cred_t, uint16_t *);
extern int priv_check_cred(kauth_cred_t, int, int);
extern kauth_cred_t proc_ucred(proc_t);
extern proc_t get_bsdtask_info(task_t);
extern kauth_cred_t kauth_cred_update(kauth_cred_t, kauth_cred_t, int);
extern int kauth_cred_proc_update(proc_t, int, void *);
extern void set_security_token(proc_t, task_t);
extern int cdevsw_add(int, void *);
extern void *devfs_make_node_clone(dev_t, int, uint32_t, uint32_t, int, int (*)(dev_t, int), const char *, ...);
extern int enodev(void);
extern int enodev_strat(void);
extern void selrecord(proc_t, void *, void *);
extern void selwakeup(void *);
extern int uiomove(const char *, int, void *);
extern int64_t uio_resid(void *);
extern void clock_get_calendar_microtime(uint64_t *, uint32_t *);
extern kern_return_t ipc_object_copyin(ipc_space_t, mach_port_name_t, int, ipc_port_t *, uint64_t, void *, uint32_t);
extern kern_return_t ipc_object_copyout(ipc_space_t, ipc_port_t, int, uint32_t, void *, void *, mach_port_name_t *);
extern void ipc_port_release_send(ipc_port_t);
extern bool ipc_kobject_make_send_lazy_alloc_port(ipc_port_t *, void *, int, int);
extern void ipc_port_lock(ipc_port_t);
extern void ipc_kobject_dealloc_port_and_unlock(ipc_port_t, uint32_t, int);
extern void ipc_kobject_register_startup(void *);

/* ---- 小工具 ---- */
#define LIST_ENTRY(type) struct { struct type *le_next; struct type **le_prev; }
#define TAILQ_ENTRY(type) struct { struct type *tqe_next; struct type **tqe_prev; }
#define MIN(a, b) ((a) < (b) ? (a) : (b))

static inline task_t proc_task(proc_t p) { return *(task_t *)((char *)p + PROC_TASK); }
static inline ipc_space_t get_task_ipcspace(task_t t) { return *(ipc_space_t *)((char *)t + TASK_ITK_SPACE); }
static inline struct au_session *cred_audit(kauth_cred_t c) { return (struct au_session *)((char *)c + CRED_AUDIT); }
static inline long atomic_add_long(long v, long *p) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }

/* ---- 会话 ---- */
typedef struct au_sentry {
	auditinfo_addr_t se_auinfo;
#define se_asid  se_auinfo.ai_asid
#define se_auid  se_auinfo.ai_auid
#define se_mask  se_auinfo.ai_mask
#define se_termid se_auinfo.ai_termid
#define se_flags se_auinfo.ai_flags
	long se_refcnt;
	long se_procnt;
	ipc_port_t se_port;
	LIST_ENTRY(au_sentry) se_link;
} au_sentry_t;
_Static_assert(__builtin_offsetof(au_sentry_t, se_refcnt) == 0x30, "sentry");

#define AU_SENTRY_PTR(aia_p) ((au_sentry_t *)(aia_p))
#define audit_default_aia_p ((auditinfo_addr_t *)audit_default_se)
#define IS_VALID_SESSION(a) ((a) != NULL && (a) != audit_default_aia_p)
#define HASH_TABLE_SIZE 97
#define HASH_ASID(asid) (audit_session_hash(asid) % HASH_TABLE_SIZE)

struct au_sentry_head { au_sentry_t *lh_first; };

/* ---- /dev/auditsessions ---- */
#define AUDIT_SDEV_QLIMIT_DEFAULT 128
#define AUDIT_SDEV_QLIMIT_MIN 1
#define AUDIT_SDEV_QLIMIT_MAX 1024
#define AUDIT_SDEV_ASYNC 0x00000001
#define AUDIT_SDEV_NBIO 0x00000002
#define AUDIT_SDEV_ALLSESSIONS 0x00010000
#define MAX_AUDIT_SDEVS 32
#define SELINFO_SIZE 0x100            /* 宿主 struct selinfo 的上限；selrecord 首次使用时初始化 */

struct cv { const char *cv_description; int cv_waiters; };
struct slck { lck_mtx_t *sl_mtx; int sl_locked; int sl_waiting; };

struct audit_sdev_entry {
	void *ase_record;
	uint32_t ase_record_len;
	TAILQ_ENTRY(audit_sdev_entry) ase_queue;
};

struct audit_sdev {
	int asdev_open;
	uint32_t asdev_flags;
	uint64_t asdev_selinfo[SELINFO_SIZE / 8];
	pid_t asdev_sigio;
	au_id_t asdev_auid;
	au_asid_t asdev_asid;
	lck_mtx_t *asdev_mtx;
	struct slck asdev_sx;
	struct cv asdev_cv;
	uint32_t asdev_qlen;
	uint32_t asdev_qlimit;
	uint32_t asdev_qbyteslen;
	uint32_t asdev_qoffset;
	uint64_t asdev_inserts;
	uint64_t asdev_reads;
	uint64_t asdev_drops;
	struct { struct audit_sdev_entry *tqh_first; struct audit_sdev_entry **tqh_last; } asdev_queue;
	TAILQ_ENTRY(audit_sdev) asdev_list;
};

struct cdevsw {
	void *d_open, *d_close, *d_read, *d_write, *d_ioctl, *d_stop, *d_reset;
	void *d_ttys;
	void *d_select, *d_mmap, *d_strategy, *d_reserved_1, *d_reserved_2;
	int d_type;
};

/* 宿主 ipc_kobject_ops：type, bits(stable=1,permanent=2), name, no_senders, destroy */
struct ikops {
	uint32_t type;
	uint32_t bits;
	const char *name;
	void (*no_senders)(ipc_port_t, uint32_t);
	void (*destroy)(ipc_port_t);
};

#define STATE_MAGIC 0x52454652414354ul      /* "REFRACT" */
static struct {
	uint64_t magic;
	int init_state;                        /* 0 未初始化，1 初始化中，2 完成 */
	void *grp;
	lck_rw_t *se_entry_lck;
	struct au_sentry_head *bucket;
	uint32_t next_asid;
	lck_mtx_t *audit_mtx;                  /* 代替 proc->p_audit_mlock */
	int sdev_major;
	void *devnode;
	struct { struct audit_sdev *tqh_first; struct audit_sdev **tqh_last; } sdev_list;
	lck_rw_t *sdev_lock;
	struct audit_sdev *sdev_dtab[MAX_AUDIT_SDEVS];
	int sdev_count;
	uint64_t sdev_ever, sdev_records, sdev_drops;
} G;

#define AUDIT_SENTRY_RLOCK()   lck_rw_lock_shared(G.se_entry_lck)
#define AUDIT_SENTRY_RUNLOCK() lck_rw_unlock_shared(G.se_entry_lck)
#define AUDIT_SENTRY_WLOCK()   lck_rw_lock_exclusive(G.se_entry_lck)
#define AUDIT_SENTRY_WUNLOCK() lck_rw_unlock_exclusive(G.se_entry_lck)

static const uint64_t audit_session_superuser_set_sflags_mask = AU_SESSION_FLAG_HAS_GRAPHIC_ACCESS | AU_SESSION_FLAG_HAS_CONSOLE_ACCESS | AU_SESSION_FLAG_HAS_AUTHENTICATED;
static const uint64_t audit_session_superuser_clear_sflags_mask = AU_SESSION_FLAG_HAS_GRAPHIC_ACCESS | AU_SESSION_FLAG_HAS_CONSOLE_ACCESS | AU_SESSION_FLAG_HAS_AUTHENTICATED;
static const uint64_t audit_session_member_set_sflags_mask = 0;
static const uint64_t audit_session_member_clear_sflags_mask = AU_SESSION_FLAG_HAS_AUTHENTICATED;

static void audit_ref_session(au_sentry_t *se);
static void audit_unref_session(au_sentry_t *se);
static void audit_session_portdestroy(ipc_port_t *sessionport);
static int audit_sdev_init(void);

#define AUE_SESSION_START 44901
#define AUE_SESSION_UPDATE 44902
#define AUE_SESSION_END 44903
#define AUE_SESSION_CLOSE 44904
static void audit_session_event(int event, auditinfo_addr_t *aia_p);
static void audit_sdev_submit(au_id_t auid, au_asid_t asid, void *record, uint32_t record_len);

/* ---- 宿主 IPC 小件（照 8020/10002 源码） ---- */
static mach_port_name_t ipc_port_copyout_send(ipc_port_t sright, ipc_space_t space)
{
	mach_port_name_t name;
	if (IP_VALID(sright)) {
		kern_return_t kr = ipc_object_copyout(space, sright, MACH_MSG_TYPE_MOVE_SEND, 0, NULL, NULL, &name);
		if (kr != KERN_SUCCESS) {
			name = (kr == KERN_INVALID_CAPABILITY) ? MACH_PORT_DEAD : MACH_PORT_NULL;
		}
	} else {
		name = (mach_port_name_t)(unsigned long)sright;
	}
	return name;
}

static void *ipc_kobject_get_stable(ipc_port_t port, uint32_t type)
{
	uint32_t bits = __atomic_load_n((uint32_t *)port, __ATOMIC_RELAXED);
	if ((bits & (IO_BITS_ACTIVE | IO_BITS_KOTYPE)) == (IO_BITS_ACTIVE | type)) {
		return *(void **)((char *)port + PORT_KOBJECT);
	}
	return NULL;
}

static void ipc_kobject_dealloc_port(ipc_port_t port, uint32_t mscount, int type)
{
	ipc_port_lock(port);
	ipc_kobject_dealloc_port_and_unlock(port, mscount, type);
}

/* 宿主没导出 mach_port_deallocate：取出一个 send right 再释放，效果相同 */
static void mach_port_deallocate(ipc_space_t space, mach_port_name_t name)
{
	ipc_port_t port = IP_NULL;
	if (ipc_object_copyin(space, name, MACH_MSG_TYPE_MOVE_SEND, &port, 0, NULL, 0) == KERN_SUCCESS && IP_VALID(port)) {
		ipc_port_release_send(port);
	}
}

/* ---- 会话表 ---- */
static inline uint32_t audit_session_hash(au_asid_t asid)
{
	uint32_t a = (uint32_t)asid;
	a = (a - (a << 6)) ^ (a >> 17);
	a = (a - (a << 9)) ^ (a << 4);
	a = (a - (a << 3)) ^ (a << 10);
	a = a ^ (a >> 15);
	return a;
}

/*
 * 只给还活着的会话加引用：计数已降到 0 的会话正等写锁被 audit_session_remove 摘除，
 * 不能被 find 从 0 复活（否则复活者再降到 0 会第二次进 remove，第一次已经 kfree：UAF）。
 * 这样 1->0 只发生一次，remove 只有一个调用者。
 */
static bool audit_ref_session_live(au_sentry_t *se)
{
	long n = __atomic_load_n(&se->se_refcnt, __ATOMIC_RELAXED);
	do {
		if (n <= 0) {
			return false;
		}
	} while (!__atomic_compare_exchange_n(&se->se_refcnt, &n, n + 1, true, __ATOMIC_SEQ_CST, __ATOMIC_RELAXED));
	return true;
}

static au_sentry_t *audit_session_find(au_asid_t asid)
{
	au_sentry_t *found_se;
	for (found_se = G.bucket[HASH_ASID(asid)].lh_first; found_se; found_se = found_se->se_link.le_next) {
		if (found_se->se_asid == asid && audit_ref_session_live(found_se)) {
			return found_se;
		}
	}
	return NULL;
}

/* 表里是否已有这个 asid（含正在摘除的）；不加引用，调用方持读锁或写锁 */
static bool audit_session_asid_in_use(au_asid_t asid)
{
	au_sentry_t *found_se;
	for (found_se = G.bucket[HASH_ASID(asid)].lh_first; found_se; found_se = found_se->se_link.le_next) {
		if (found_se->se_asid == asid) {
			return true;
		}
	}
	return false;
}

static void audit_session_remove(au_sentry_t *se)
{
	au_sentry_t *found_se;
	uint32_t hkey = HASH_ASID(se->se_asid);

	AUDIT_SENTRY_WLOCK();
	if (se->se_refcnt != 0) {
		AUDIT_SENTRY_WUNLOCK();
		return;
	}
	audit_session_portdestroy(&se->se_port);
	for (found_se = G.bucket[hkey].lh_first; found_se; found_se = found_se->se_link.le_next) {
		if (found_se == se) {
			audit_session_event(AUE_SESSION_CLOSE, &found_se->se_auinfo);
			if (se->se_link.le_next) {
				se->se_link.le_next->se_link.le_prev = se->se_link.le_prev;
			}
			*se->se_link.le_prev = se->se_link.le_next;
			AUDIT_SENTRY_WUNLOCK();
			kfree_data(found_se, sizeof(*found_se));
			return;
		}
	}
	AUDIT_SENTRY_WUNLOCK();
}

static void audit_ref_session(au_sentry_t *se)
{
	if (se == NULL || se == AU_SENTRY_PTR(audit_default_aia_p)) {
		return;
	}
	atomic_add_long(1, &se->se_refcnt);
}

static void audit_unref_session(au_sentry_t *se)
{
	if (se == NULL || se == AU_SENTRY_PTR(audit_default_aia_p)) {
		return;
	}
	if (atomic_add_long(-1, &se->se_refcnt) == 1) {
		audit_session_remove(se);
	}
}

static void audit_inc_procount(au_sentry_t *se)
{
	if (se == NULL || se == AU_SENTRY_PTR(audit_default_aia_p)) {
		return;
	}
	atomic_add_long(1, &se->se_procnt);
}

static void audit_dec_procount(au_sentry_t *se)
{
	if (se == NULL || se == AU_SENTRY_PTR(audit_default_aia_p)) {
		return;
	}
	if (atomic_add_long(-1, &se->se_procnt) == 1) {
		audit_session_event(AUE_SESSION_END, &se->se_auinfo);
	}
}

static int audit_update_sentry(au_sentry_t *se, auditinfo_addr_t *new_aia)
{
	auditinfo_addr_t *aia = &se->se_auinfo;
	int update = (aia->ai_auid != new_aia->ai_auid ||
	    bcmp(&aia->ai_termid, &new_aia->ai_termid, sizeof(new_aia->ai_termid)) ||
	    aia->ai_flags != new_aia->ai_flags);
	if (update) {
		memcpy(aia, new_aia, sizeof(*aia));
	}
	return update;
}

static uint32_t audit_session_nextid(void)
{
	if (G.next_asid > ASSIGNED_ASID_MAX || G.next_asid < ASSIGNED_ASID_MIN) {
		G.next_asid = ASSIGNED_ASID_MIN;
	}
	return G.next_asid++;
}

static auditinfo_addr_t *audit_session_new(auditinfo_addr_t *new_aia_p, auditinfo_addr_t *old_aia_p)
{
	au_asid_t new_asid = new_aia_p->ai_asid;
	au_sentry_t *se, *found_se;
	auditinfo_addr_t *aia;
	struct au_sentry_head *head;

	se = kalloc_data(sizeof(*se), Z_WAITOK | Z_ZERO | Z_NOFAIL);
	AUDIT_SENTRY_WLOCK();
	if (new_asid == AU_ASSIGN_ASID) {
		/* 不能 find + unref：持写锁时 unref 降到 0 会进 audit_session_remove 再拿写锁，自锁 */
		do {
			new_asid = (au_asid_t)audit_session_nextid();
		} while (audit_session_asid_in_use(new_asid));
	} else if ((found_se = audit_session_find(new_asid)) != NULL) {
		int updated = audit_update_sentry(found_se, new_aia_p);
		AUDIT_SENTRY_WUNLOCK();
		kfree_data(se, sizeof(*se));
		if (new_aia_p != old_aia_p) {
			audit_inc_procount(found_se);
		}
		if (updated) {
			audit_session_event(AUE_SESSION_UPDATE, &found_se->se_auinfo);
		}
		return &found_se->se_auinfo;
	}

	se->se_refcnt = se->se_procnt = 1;
	se->se_port = IP_NULL;
	aia = &se->se_auinfo;
	aia->ai_asid = new_asid;
	aia->ai_auid = new_aia_p->ai_auid;
	memset(&new_aia_p->ai_mask, 0, sizeof(new_aia_p->ai_mask));
	memcpy(&aia->ai_termid, &new_aia_p->ai_termid, sizeof(aia->ai_termid));
	aia->ai_flags = new_aia_p->ai_flags;
	head = &G.bucket[HASH_ASID(new_asid)];
	se->se_link.le_next = head->lh_first;
	if (head->lh_first) {
		head->lh_first->se_link.le_prev = &se->se_link.le_next;
	}
	head->lh_first = se;
	se->se_link.le_prev = &head->lh_first;
	AUDIT_SENTRY_WUNLOCK();
	audit_session_event(AUE_SESSION_START, aia);
	return aia;
}

static int audit_session_lookup(au_asid_t asid, auditinfo_addr_t *ret_aia)
{
	au_sentry_t *se;
	if ((uint32_t)asid > ASSIGNED_ASID_MAX) {
		return -1;
	}
	AUDIT_SENTRY_RLOCK();
	if ((se = audit_session_find(asid)) == NULL) {
		AUDIT_SENTRY_RUNLOCK();
		return 1;
	}
	AUDIT_SENTRY_RUNLOCK();
	if (ret_aia != NULL) {
		memcpy(ret_aia, &se->se_auinfo, sizeof(*ret_aia));
	}
	audit_unref_session(se);
	return 0;
}

static void audit_session_aiaref(auditinfo_addr_t *aia_p) { audit_ref_session(AU_SENTRY_PTR(aia_p)); }
static void audit_session_aiaunref(auditinfo_addr_t *aia_p) { audit_unref_session(AU_SENTRY_PTR(aia_p)); }

/* ---- 会话端口（audit_sessionport.c） ---- */
static ipc_port_t audit_session_mksend(auditinfo_addr_t *aia_p, ipc_port_t *sessionport)
{
	audit_session_aiaref(aia_p);
	if (!ipc_kobject_make_send_lazy_alloc_port(sessionport, aia_p, IKOT_AU_SESSIONPORT, 0)) {
		audit_session_aiaunref(aia_p);
	}
	return *sessionport;
}

static auditinfo_addr_t *audit_session_porttoaia(ipc_port_t port)
{
	return IP_VALID(port) ? ipc_kobject_get_stable(port, IKOT_AU_SESSIONPORT) : NULL;
}

static void audit_session_no_senders(ipc_port_t port, uint32_t mscount)
{
	(void)mscount;
	audit_session_aiaunref(ipc_kobject_get_stable(port, IKOT_AU_SESSIONPORT));
}

static void audit_session_portdestroy(ipc_port_t *sessionport)
{
	ipc_port_t port = *sessionport;
	if (IP_VALID(port)) {
		ipc_kobject_dealloc_port(port, 0, IKOT_AU_SESSIONPORT);
	}
}

/* ---- 初始化 ---- */
static void audit_session_init(void)
{
	G.grp = lck_grp_alloc_init("audit_session", NULL);
	G.se_entry_lck = lck_rw_alloc_init(G.grp, NULL);
	G.audit_mtx = lck_mtx_alloc_init(G.grp, NULL);
	G.bucket = kalloc_data(sizeof(struct au_sentry_head) * HASH_TABLE_SIZE, Z_WAITOK | Z_ZERO | Z_NOFAIL);
	G.next_asid = ASSIGNED_ASID_MIN;
	(void)audit_sdev_init();
}

static void ensure_init(void)
{
	int expect = 0;
	if (__atomic_load_n(&G.init_state, __ATOMIC_ACQUIRE) == 2) {
		return;
	}
	if (__atomic_compare_exchange_n(&G.init_state, &expect, 1, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
		audit_session_init();
		__atomic_store_n(&G.init_state, 2, __ATOMIC_RELEASE);
		return;
	}
	while (__atomic_load_n(&G.init_state, __ATOMIC_ACQUIRE) != 2) {
		__asm__ volatile ("yield");
	}
}

/* ---- 凭据更新（宿主回移的 kauth_cred_proc_update，block 返回派生出的凭据） ---- */
struct cred_block {
	void *isa;
	int flags;
	int reserved;
	kauth_cred_t (*invoke)(struct cred_block *, kauth_cred_t);
	const void *descriptor;
	struct au_session *asp;
	auditinfo_addr_t *new_aia_p;
	auditinfo_addr_t *old_aia_p;
};

/* 逐字段赋值：常量聚合初值会被编成带绝对函数指针的 .rodata 模板，随 KASLR 失效 */
static void cred_block_init(struct cred_block *b, kauth_cred_t (*invoke)(struct cred_block *, kauth_cred_t))
{
	memset(b, 0, sizeof(*b));
	b->invoke = invoke;
}

static kauth_cred_t derive_with_audit(kauth_cred_t cur, const struct au_session *as)
{
	uint64_t model[CRED_SIZE / 8];
	memcpy(model, cur, CRED_SIZE);
	struct au_session *m = cred_audit((kauth_cred_t)model);
	if (memcmp(m, as, sizeof(*m)) == 0) {          /* kauth_cred_model_setauditinfo 返回 false */
		return cur;
	}
	*m = *as;
	return kauth_cred_update(cur, (kauth_cred_t)model, 0);
}

static kauth_cred_t setaia_invoke(struct cred_block *b, kauth_cred_t cur)
{
	return derive_with_audit(cur, b->asp);
}

static kauth_cred_t join_invoke(struct cred_block *b, kauth_cred_t cur)
{
	struct au_session new_as;
	b->old_aia_p = cred_audit(cur)->as_aia_p;
	if (b->old_aia_p->ai_asid == b->new_aia_p->ai_asid) {
		return cur;
	}
	memcpy(&new_as.as_mask, &b->new_aia_p->ai_mask, sizeof(new_as.as_mask));
	new_as.as_aia_p = b->new_aia_p;
	return derive_with_audit(cur, &new_as);
}

static void proc_update_lazy(proc_t p, struct cred_block *b)
{
	if (kauth_cred_proc_update(p, false, b)) {     /* PROC_SETTOKEN_LAZY */
		set_security_token(p, proc_task(p));
	}
}

/* ---- 进程/凭据生命周期（从宿主挂钩点调入） ---- */
void refract_audit_cred_ref(auditinfo_addr_t *aia_p) { audit_session_aiaref(aia_p); }
void refract_audit_cred_unref(kauth_cred_t cred) { audit_session_aiaunref(cred_audit(cred)->as_aia_p); }
void refract_audit_procnew(proc_t p) { audit_inc_procount(AU_SENTRY_PTR(cred_audit(proc_ucred(p))->as_aia_p)); }
void refract_audit_procexit(proc_t p) { audit_dec_procount(AU_SENTRY_PTR(cred_audit(proc_ucred(p))->as_aia_p)); }

/* ---- setaia / update_check ---- */
static int audit_session_update_check(kauth_cred_t cred, auditinfo_addr_t *old, auditinfo_addr_t *new)
{
	uint64_t n;
	if (old->ai_auid != AU_DEFAUDITID && old->ai_auid != new->ai_auid) {
		return EINVAL;
	}
	if ((old->ai_termid.at_type != AU_IPv4 || old->ai_termid.at_port != 0 || old->ai_termid.at_addr[0] != 0) &&
	    (old->ai_termid.at_port != new->ai_termid.at_port || old->ai_termid.at_type != new->ai_termid.at_type ||
	    0 != bcmp(&old->ai_termid.at_addr, &new->ai_termid.at_addr, sizeof(old->ai_termid.at_addr)))) {
		return EINVAL;
	}
	n = ~old->ai_flags & new->ai_flags;
	if (0 != n && !((n == (audit_session_superuser_set_sflags_mask & n) && kauth_cred_issuser(cred)) ||
	    (n == (audit_session_member_set_sflags_mask & n) && old->ai_asid == new->ai_asid))) {
		return EINVAL;
	}
	n = ~new->ai_flags & old->ai_flags;
	if (0 != n && !((n == (audit_session_superuser_clear_sflags_mask & n) && kauth_cred_issuser(cred)) ||
	    (n == (audit_session_member_clear_sflags_mask & n) && old->ai_asid == new->ai_asid))) {
		return EINVAL;
	}
	return 0;
}

static int audit_session_setaia(proc_t p, auditinfo_addr_t *new_aia_p)
{
	kauth_cred_t my_cred;
	struct au_session as;
	auditinfo_addr_t caia, *old_aia_p;
	struct cred_block blk;
	int ret;

	cred_block_init(&blk, setaia_invoke);
	blk.asp = &as;

	lck_mtx_lock(G.audit_mtx);
	my_cred = kauth_cred_proc_ref(p);
	if (audit_session_lookup(new_aia_p->ai_asid, &caia) == 0) {
		ret = audit_session_update_check(my_cred, &caia, new_aia_p);
		if (ret) {
			lck_mtx_unlock(G.audit_mtx);
			kauth_cred_unref(&my_cred);
			return ret;
		}
	}
	memcpy(&as.as_mask, &new_aia_p->ai_mask, sizeof(as.as_mask));
	old_aia_p = cred_audit(my_cred)->as_aia_p;
	as.as_aia_p = audit_session_new(new_aia_p, old_aia_p);
	proc_update_lazy(p, &blk);
	lck_mtx_unlock(G.audit_mtx);
	kauth_cred_unref(&my_cred);
	if (old_aia_p != new_aia_p) {
		audit_dec_procount(AU_SENTRY_PTR(old_aia_p));
	}
	audit_unref_session(AU_SENTRY_PTR(as.as_aia_p));
	return 0;
}

/* ---- 系统调用：BSD 约定 (proc, uap, retval)，uap 每个参数占 8 字节 ---- */
struct audit_session_port_args { int64_t asid; user_addr_t portnamep; };
struct audit_session_join_args { uint64_t port; };
struct getauid_args { user_addr_t auid; };
struct setauid_args { user_addr_t auid; };
struct audit_addr_args { user_addr_t auditinfo_addr; int64_t length; };
struct auditon_args { int64_t cmd; user_addr_t data; int64_t length; };

int refract_audit_session_self(proc_t p, void *uap, mach_port_name_t *ret_port)
{
	ipc_port_t sendport;
	kauth_cred_t cred;
	auditinfo_addr_t *aia_p;
	au_sentry_t *se;
	int err = 0;

	(void)uap;
	ensure_init();
	cred = kauth_cred_proc_ref(p);
	if (cred == NULL) {
		err = ESRCH;
		goto done;
	}
	aia_p = cred_audit(cred)->as_aia_p;
	if (!IS_VALID_SESSION(aia_p)) {
		err = EINVAL;
		goto done;
	}
	se = AU_SENTRY_PTR(aia_p);
	if (se->se_port == IP_NULL) {
		memcpy(&se->se_mask, &cred_audit(cred)->as_mask, sizeof(se->se_mask));
	}
	sendport = audit_session_mksend(aia_p, &se->se_port);
	*ret_port = ipc_port_copyout_send(sendport, get_task_ipcspace(proc_task(p)));
done:
	if (cred != NULL) {
		kauth_cred_unref(&cred);
	}
	if (err != 0) {
		*ret_port = MACH_PORT_NULL;
	}
	return err;
}

int refract_audit_session_port(proc_t p, struct audit_session_port_args *uap, int *retval)
{
	ipc_port_t sendport;
	mach_port_name_t portname = MACH_PORT_NULL;
	kauth_cred_t cred = NULL;
	auditinfo_addr_t *aia_p;
	au_sentry_t *se = NULL;
	au_asid_t asid = (au_asid_t)uap->asid;
	int err = 0;

	(void)retval;
	ensure_init();
	if (asid != -1 && (uint32_t)asid > ASSIGNED_ASID_MAX) {
		err = EINVAL;
		goto done;
	}
	cred = kauth_cred_proc_ref(p);
	if (cred == NULL) {
		err = ESRCH;
		goto done;
	}
	aia_p = cred_audit(cred)->as_aia_p;
	if (asid == (au_asid_t)-1 || asid == aia_p->ai_asid) {
		if (!IS_VALID_SESSION(aia_p)) {
			err = EINVAL;
			goto done;
		}
		se = AU_SENTRY_PTR(aia_p);
		audit_ref_session(se);
	} else {
		err = priv_check_cred(cred, PRIV_AUDIT_SESSION_PORT, 0);
		if (err != 0) {
			goto done;
		}
		AUDIT_SENTRY_RLOCK();
		se = audit_session_find(asid);
		AUDIT_SENTRY_RUNLOCK();
		if (se == NULL) {
			err = EINVAL;
			goto done;
		}
		aia_p = &se->se_auinfo;
	}
	if (se->se_port == IP_NULL) {
		memcpy(&se->se_mask, &cred_audit(cred)->as_mask, sizeof(se->se_mask));
	}
	sendport = audit_session_mksend(aia_p, &se->se_port);
	portname = ipc_port_copyout_send(sendport, get_task_ipcspace(proc_task(p)));
	if (!MACH_PORT_VALID(portname)) {
		err = EINVAL;
		goto done;
	}
	err = copyout(&portname, uap->portnamep, sizeof(mach_port_name_t));
done:
	if (cred != NULL) {
		kauth_cred_unref(&cred);
	}
	if (se != NULL) {
		audit_unref_session(se);
	}
	if (MACH_PORT_VALID(portname) && err != 0) {
		mach_port_deallocate(get_task_ipcspace(proc_task(p)), portname);
	}
	return err;
}

static int audit_session_join_internal(proc_t p, ipc_port_t port, au_asid_t *new_asid)
{
	struct cred_block blk;
	auditinfo_addr_t *new_aia_p;
	int err = 0;

	cred_block_init(&blk, join_invoke);

	if ((new_aia_p = audit_session_porttoaia(port)) == NULL) {
		err = EINVAL;
		*new_asid = AU_DEFAUDITSID;
		goto done;
	}
	audit_inc_procount(AU_SENTRY_PTR(new_aia_p));
	blk.new_aia_p = new_aia_p;
	lck_mtx_lock(G.audit_mtx);
	proc_update_lazy(p, &blk);
	lck_mtx_unlock(G.audit_mtx);
	audit_dec_procount(AU_SENTRY_PTR(blk.old_aia_p));
	*new_asid = new_aia_p->ai_asid;
done:
	if (port != IP_NULL) {
		ipc_port_release_send(port);
	}
	return err;
}

/* posix_spawn 的 PSPA_AU_SESSION：task 是新线程的 task，port 已 copyin，由这里消耗 */
int refract_audit_spawnjoin(task_t task, ipc_port_t port)
{
	au_asid_t new_asid;
	ensure_init();
	return audit_session_join_internal(get_bsdtask_info(task), port, &new_asid);
}

int refract_audit_session_join(proc_t p, struct audit_session_join_args *uap, au_asid_t *ret_asid)
{
	ipc_port_t port = IP_NULL;
	ensure_init();
	if (ipc_object_copyin(get_task_ipcspace(proc_task(p)), (mach_port_name_t)uap->port, MACH_MSG_TYPE_COPY_SEND,
	    &port, 0, NULL, IPC_OBJECT_COPYIN_FLAGS_ALLOW_IMMOVABLE_SEND) != KERN_SUCCESS) {
		*ret_asid = AU_DEFAUDITSID;
		return EINVAL;
	}
	return audit_session_join_internal(p, port, ret_asid);
}

int refract_audit_getauid(proc_t p, struct getauid_args *uap, int32_t *retval)
{
	au_id_t id;
	kauth_cred_t scred;
	(void)retval;
	scred = kauth_cred_proc_ref(p);
	id = cred_audit(scred)->as_aia_p->ai_auid;
	kauth_cred_unref(&scred);
	return copyout(&id, uap->auid, sizeof(id));
}

int refract_audit_setauid(proc_t p, struct setauid_args *uap, int32_t *retval)
{
	int error;
	au_id_t id;
	kauth_cred_t scred;
	auditinfo_addr_t aia;

	(void)retval;
	ensure_init();
	error = copyin(uap->auid, &id, sizeof(id));
	if (error) {
		return error;
	}
	scred = kauth_cred_proc_ref(p);
	error = suser(scred, NULL);
	if (error) {
		kauth_cred_unref(&scred);
		return error;
	}
	memcpy(&aia, cred_audit(scred)->as_aia_p, sizeof(aia));
	if (aia.ai_asid == AU_DEFAUDITSID) {
		aia.ai_asid = AU_ASSIGN_ASID;
	}
	memcpy(&aia.ai_mask, &cred_audit(scred)->as_mask, sizeof(aia.ai_mask));
	kauth_cred_unref(&scred);
	aia.ai_auid = id;
	return audit_session_setaia(p, &aia);
}

static int getaudit_addr_internal(proc_t p, user_addr_t user_addr, size_t length)
{
	kauth_cred_t scred;
	auditinfo_addr_t aia;

	scred = kauth_cred_proc_ref(p);
	memcpy(&aia, cred_audit(scred)->as_aia_p, sizeof(aia));
	if (suser(scred, NULL)) {
		aia.ai_mask.am_success = ~0u;
		aia.ai_mask.am_failure = ~0u;
	} else {
		memcpy(&aia.ai_mask, &cred_audit(scred)->as_mask, sizeof(aia.ai_mask));
	}
	kauth_cred_unref(&scred);
	return copyout(&aia, user_addr, MIN(sizeof(aia), length));
}

int refract_audit_getaudit_addr(proc_t p, struct audit_addr_args *uap, int32_t *retval)
{
	(void)retval;
	return getaudit_addr_internal(p, uap->auditinfo_addr, (size_t)(int)uap->length);
}

int refract_audit_setaudit_addr(proc_t p, struct audit_addr_args *uap, int32_t *retval)
{
	auditinfo_addr_t aia;
	kauth_cred_t scred;
	int error;
	size_t length = (size_t)(int)uap->length;

	(void)retval;
	ensure_init();
	memset(&aia, 0, sizeof(aia));
	error = copyin(uap->auditinfo_addr, &aia, MIN(sizeof(aia), length));
	if (error) {
		return error;
	}
	if (aia.ai_termid.at_type != AU_IPv6 && aia.ai_termid.at_type != AU_IPv4) {
		return EINVAL;
	}
	if (aia.ai_asid != AU_ASSIGN_ASID && (uint32_t)aia.ai_asid > ASSIGNED_ASID_MAX) {
		return EINVAL;
	}
	scred = kauth_cred_proc_ref(p);
	error = suser(scred, NULL);
	kauth_cred_unref(&scred);
	if (error) {
		return error;
	}
	if (aia.ai_asid == AU_DEFAUDITSID) {
		aia.ai_asid = AU_ASSIGN_ASID;
	}
	error = audit_session_setaia(p, &aia);
	if (error) {
		return error;
	}
	if (aia.ai_asid == AU_ASSIGN_ASID) {
		error = getaudit_addr_internal(p, uap->auditinfo_addr, length);
	}
	return error;
}

#define A_OLDGETCOND    20
#define A_GETSINFO_ADDR 32
#define A_GETCOND       37
#define AUC_NOAUDIT     2

/* auditon：按 asid 查会话（securityd 按客户端会话建 Session、launchd 查会话信息），
 * 以及查审计状态——答"未在审计"：libbsm 遇 ENOSYS 不会当成关闭，照样去 audit() 写记录，
 * 失败后 loginwindow 登录 _mbsetupuser 时报 "Failed setting audit session information" 直接退出。
 * 没有审计流水线，其余命令照旧 ENOSYS。 */
int refract_audit_auditon(proc_t p, struct auditon_args *uap, int32_t *retval)
{
	auditinfo_addr_t aia;
	kauth_cred_t scred;
	int error;
	(void)retval;
	if ((int)uap->cmd == A_GETCOND || (int)uap->cmd == A_OLDGETCOND) {
		int64_t cond64 = AUC_NOAUDIT;
		int cond = AUC_NOAUDIT;
		if ((int)uap->length == (int)sizeof(cond64)) {
			return copyout(&cond64, uap->data, sizeof(cond64));
		}
		if ((int)uap->length != (int)sizeof(cond)) {
			return EINVAL;
		}
		return copyout(&cond, uap->data, sizeof(cond));
	}
	if ((int)uap->cmd != A_GETSINFO_ADDR) {
		return ENOSYS;
	}
	if ((int)uap->length != (int)sizeof(aia)) {
		return EINVAL;
	}
	ensure_init();
	error = copyin(uap->data, &aia, sizeof(aia));
	if (error) {
		return error;
	}
	if (audit_session_lookup(aia.ai_asid, &aia) != 0) {
		return EINVAL;
	}
	scred = kauth_cred_proc_ref(p);
	if (!kauth_cred_issuser(scred)) {
		aia.ai_mask.am_success = ~0u;
		aia.ai_mask.am_failure = ~0u;
	}
	kauth_cred_unref(&scred);
	return copyout(&aia, uap->data, sizeof(aia));
}

/* ---- audit_bsd.c：条件变量与可中断睡眠锁 ---- */
static void cv_init(struct cv *cvp, const char *desc) { cvp->cv_description = desc; cvp->cv_waiters = 0; }
static void cv_broadcast(struct cv *cvp)
{
	if (cvp->cv_waiters > 0) {
		wakeup(cvp);
		cvp->cv_waiters = 0;
	}
}
static int cv_wait_sig(struct cv *cvp, lck_mtx_t *mp)
{
	cvp->cv_waiters++;
	return msleep(cvp, mp, PSOCK | PCATCH, cvp->cv_description, NULL);
}
static void slck_init(struct slck *lp)
{
	lp->sl_mtx = lck_mtx_alloc_init(G.grp, NULL);
	lp->sl_locked = 0;
	lp->sl_waiting = 0;
}
static void slck_destroy(struct slck *lp) { lck_mtx_free(lp->sl_mtx, G.grp); }
static int slck_lock_sig(struct slck *lp)       /* != 0：被信号打断 */
{
	int res = THREAD_AWAKENED;
	lck_mtx_lock(lp->sl_mtx);
	while (lp->sl_locked && res == THREAD_AWAKENED) {
		lp->sl_waiting = 1;
		res = lck_mtx_sleep(lp->sl_mtx, LCK_SLEEP_DEFAULT, lp, THREAD_INTERRUPTIBLE);
	}
	if (res == THREAD_AWAKENED) {
		lp->sl_locked = 1;
	}
	lck_mtx_unlock(lp->sl_mtx);
	return res != THREAD_AWAKENED;
}
static void slck_unlock(struct slck *lp)
{
	lck_mtx_lock(lp->sl_mtx);
	lp->sl_locked = 0;
	if (lp->sl_waiting) {
		lp->sl_waiting = 0;
		wakeup(lp);
	}
	lck_mtx_unlock(lp->sl_mtx);
}

/* ---- /dev/auditsessions ---- */
#define TQ_INIT(h) do { (h)->tqh_first = NULL; (h)->tqh_last = &(h)->tqh_first; } while (0)
#define TQ_INSERT_TAIL(h, e, f) do { (e)->f.tqe_next = NULL; (e)->f.tqe_prev = (h)->tqh_last; \
	*(h)->tqh_last = (e); (h)->tqh_last = &(e)->f.tqe_next; } while (0)
#define TQ_INSERT_HEAD(h, e, f) do { if (((e)->f.tqe_next = (h)->tqh_first) != NULL) \
	(h)->tqh_first->f.tqe_prev = &(e)->f.tqe_next; else (h)->tqh_last = &(e)->f.tqe_next; \
	(h)->tqh_first = (e); (e)->f.tqe_prev = &(h)->tqh_first; } while (0)
#define TQ_REMOVE(h, e, f) do { if ((e)->f.tqe_next != NULL) (e)->f.tqe_next->f.tqe_prev = (e)->f.tqe_prev; \
	else (h)->tqh_last = (e)->f.tqe_prev; *(e)->f.tqe_prev = (e)->f.tqe_next; } while (0)

static void audit_sdev_entry_free(struct audit_sdev_entry *ase)
{
	kfree_data(ase->ase_record, ase->ase_record_len);
	kfree_data(ase, sizeof(*ase));
}

static void audit_sdev_append(struct audit_sdev *asdev, void *record, uint32_t record_len)
{
	struct audit_sdev_entry *ase;
	if (asdev->asdev_qlen >= asdev->asdev_qlimit) {
		asdev->asdev_drops++;
		G.sdev_drops++;
		return;
	}
	ase = kalloc_data(sizeof(*ase), Z_NOWAIT | Z_ZERO);
	if (ase == NULL) {
		asdev->asdev_drops++;
		G.sdev_drops++;
		return;
	}
	ase->ase_record = kalloc_data(record_len, Z_NOWAIT);
	if (ase->ase_record == NULL) {
		kfree_data(ase, sizeof(*ase));
		asdev->asdev_drops++;
		G.sdev_drops++;
		return;
	}
	memcpy(ase->ase_record, record, record_len);
	ase->ase_record_len = record_len;
	TQ_INSERT_TAIL(&asdev->asdev_queue, ase, ase_queue);
	asdev->asdev_inserts++;
	asdev->asdev_qlen++;
	asdev->asdev_qbyteslen += ase->ase_record_len;
	selwakeup(asdev->asdev_selinfo);
	cv_broadcast(&asdev->asdev_cv);                /* AUDIT_SDEV_ASYNC 的 pgsigio 宿主未导出，略 */
}

static void audit_sdev_submit(au_id_t auid, au_asid_t asid, void *record, uint32_t record_len)
{
	struct audit_sdev *asdev;
	(void)auid;
	if (G.init_state != 2 || G.sdev_list.tqh_first == NULL) {
		return;
	}
	lck_rw_lock_shared(G.sdev_lock);
	for (asdev = G.sdev_list.tqh_first; asdev; asdev = asdev->asdev_list.tqe_next) {
		lck_mtx_lock(asdev->asdev_mtx);
		if (asid == asdev->asdev_asid || (asdev->asdev_flags & AUDIT_SDEV_ALLSESSIONS) != 0) {
			audit_sdev_append(asdev, record, record_len);
		}
		lck_mtx_unlock(asdev->asdev_mtx);
	}
	lck_rw_unlock_shared(G.sdev_lock);
	G.sdev_records++;
}

static struct audit_sdev *audit_sdev_alloc(void)
{
	struct audit_sdev *asdev = kalloc_data(sizeof(*asdev), Z_ZERO | Z_WAITOK | Z_NOFAIL);
	asdev->asdev_qlimit = AUDIT_SDEV_QLIMIT_DEFAULT;
	TQ_INIT(&asdev->asdev_queue);
	asdev->asdev_mtx = lck_mtx_alloc_init(G.grp, NULL);
	slck_init(&asdev->asdev_sx);
	cv_init(&asdev->asdev_cv, "audit_sdev_cv");
	TQ_INSERT_HEAD(&G.sdev_list, asdev, asdev_list);
	G.sdev_count++;
	G.sdev_ever++;
	return asdev;
}

static void audit_sdev_flush(struct audit_sdev *asdev)
{
	struct audit_sdev_entry *ase;
	while ((ase = asdev->asdev_queue.tqh_first) != NULL) {
		TQ_REMOVE(&asdev->asdev_queue, ase, ase_queue);
		asdev->asdev_qbyteslen -= ase->ase_record_len;
		audit_sdev_entry_free(ase);
		asdev->asdev_qlen--;
	}
	asdev->asdev_qoffset = 0;
}

static void audit_sdev_free(struct audit_sdev *asdev)
{
	audit_sdev_flush(asdev);
	slck_destroy(&asdev->asdev_sx);
	lck_mtx_unlock(asdev->asdev_mtx);
	lck_mtx_free(asdev->asdev_mtx, G.grp);
	TQ_REMOVE(&G.sdev_list, asdev, asdev_list);
	kfree_data(asdev, sizeof(*asdev));
	G.sdev_count--;
}

static int audit_sdev_get_aia(proc_t p, auditinfo_addr_t *aia_p)
{
	int error;
	kauth_cred_t scred = kauth_cred_proc_ref(p);
	error = suser(scred, NULL);
	if (aia_p != NULL) {
		memcpy(aia_p, cred_audit(scred)->as_aia_p, sizeof(*aia_p));
	}
	kauth_cred_unref(&scred);
	return error;
}

static int audit_sdev_open(dev_t dev, int flags, int devtype, proc_t p)
{
	struct audit_sdev *asdev;
	auditinfo_addr_t aia;
	int u = minor(dev);

	(void)flags;
	(void)devtype;
	if (u < 0 || u >= MAX_AUDIT_SDEVS) {
		return ENXIO;
	}
	(void)audit_sdev_get_aia(p, &aia);
	lck_rw_lock_exclusive(G.sdev_lock);
	asdev = G.sdev_dtab[u];
	if (asdev == NULL) {
		asdev = audit_sdev_alloc();
		G.sdev_dtab[u] = asdev;
	} else {
		lck_rw_unlock_exclusive(G.sdev_lock);
		return EBUSY;
	}
	asdev->asdev_open = 1;
	asdev->asdev_auid = aia.ai_auid;
	asdev->asdev_asid = aia.ai_asid;
	asdev->asdev_flags = 0;
	lck_rw_unlock_exclusive(G.sdev_lock);
	return 0;
}

static int audit_sdev_close(dev_t dev, int flags, int devtype, proc_t p)
{
	int u = minor(dev);
	struct audit_sdev *asdev = G.sdev_dtab[u];

	(void)flags;
	(void)devtype;
	(void)p;
	lck_rw_lock_exclusive(G.sdev_lock);
	lck_mtx_lock(asdev->asdev_mtx);
	asdev->asdev_open = 0;
	audit_sdev_free(asdev);
	G.sdev_dtab[u] = NULL;
	lck_rw_unlock_exclusive(G.sdev_lock);
	return 0;
}

static int audit_sdev_ioctl(dev_t dev, unsigned long cmd, char *data, int flag, proc_t p)
{
	struct audit_sdev *asdev = G.sdev_dtab[minor(dev)];
	int error = 0;

	(void)flag;
	switch ((uint32_t)cmd) {
	case FIONBIO:
		lck_mtx_lock(asdev->asdev_mtx);
		if (*(int *)data) {
			asdev->asdev_flags |= AUDIT_SDEV_NBIO;
		} else {
			asdev->asdev_flags &= ~AUDIT_SDEV_NBIO;
		}
		lck_mtx_unlock(asdev->asdev_mtx);
		break;
	case FIONREAD:
		lck_mtx_lock(asdev->asdev_mtx);
		*(int *)data = (int)(asdev->asdev_qbyteslen - asdev->asdev_qoffset);
		lck_mtx_unlock(asdev->asdev_mtx);
		break;
	case AUDITSDEV_GET_QLEN:
		*(uint32_t *)data = asdev->asdev_qlen;
		break;
	case AUDITSDEV_GET_QLIMIT:
		*(uint32_t *)data = asdev->asdev_qlimit;
		break;
	case AUDITSDEV_SET_QLIMIT:
		/* 上游这里写成 ||（恒真），任何能打开设备的进程都能把队列上限设成 2^32-1 吃光内核内存；按本意用 && */
		if (*(uint32_t *)data >= AUDIT_SDEV_QLIMIT_MIN && *(uint32_t *)data <= AUDIT_SDEV_QLIMIT_MAX) {
			asdev->asdev_qlimit = *(uint32_t *)data;
		} else {
			error = EINVAL;
		}
		break;
	case AUDITSDEV_GET_QLIMIT_MIN:
		*(uint32_t *)data = AUDIT_SDEV_QLIMIT_MIN;
		break;
	case AUDITSDEV_GET_QLIMIT_MAX:
		*(uint32_t *)data = AUDIT_SDEV_QLIMIT_MAX;
		break;
	case AUDITSDEV_FLUSH:
		if (slck_lock_sig(&asdev->asdev_sx) != 0) {
			return EINTR;
		}
		lck_mtx_lock(asdev->asdev_mtx);
		audit_sdev_flush(asdev);
		lck_mtx_unlock(asdev->asdev_mtx);
		slck_unlock(&asdev->asdev_sx);
		break;
	case AUDITSDEV_GET_MAXDATA:
		*(uint32_t *)data = MAXAUDITDATA;
		break;
	case AUDITSDEV_GET_INSERTS:
		*(uint32_t *)data = (uint32_t)asdev->asdev_inserts;
		break;
	case AUDITSDEV_GET_READS:
		*(uint32_t *)data = (uint32_t)asdev->asdev_reads;
		break;
	case AUDITSDEV_GET_DROPS:
		*(uint32_t *)data = (uint32_t)asdev->asdev_drops;
		break;
	case AUDITSDEV_GET_ALLSESSIONS:
		error = audit_sdev_get_aia(p, NULL);
		if (error) {
			break;
		}
		*(uint32_t *)data = (asdev->asdev_flags & AUDIT_SDEV_ALLSESSIONS) ? 1 : 0;
		break;
	case AUDITSDEV_SET_ALLSESSIONS:
		error = audit_sdev_get_aia(p, NULL);
		if (error) {
			break;
		}
		lck_mtx_lock(asdev->asdev_mtx);
		if (*(int *)data) {
			asdev->asdev_flags |= AUDIT_SDEV_ALLSESSIONS;
		} else {
			asdev->asdev_flags &= ~AUDIT_SDEV_ALLSESSIONS;
		}
		lck_mtx_unlock(asdev->asdev_mtx);
		break;
	default:
		error = ENOTTY;
	}
	return error;
}

static int audit_sdev_read(dev_t dev, void *uio, int flag)
{
	struct audit_sdev_entry *ase;
	struct audit_sdev *asdev = G.sdev_dtab[minor(dev)];
	uint32_t toread;
	int error;

	(void)flag;
	if (slck_lock_sig(&asdev->asdev_sx) != 0) {
		return EINTR;
	}
	lck_mtx_lock(asdev->asdev_mtx);
	while (asdev->asdev_queue.tqh_first == NULL) {
		if (asdev->asdev_flags & AUDIT_SDEV_NBIO) {
			lck_mtx_unlock(asdev->asdev_mtx);
			slck_unlock(&asdev->asdev_sx);
			return EAGAIN;
		}
		error = cv_wait_sig(&asdev->asdev_cv, asdev->asdev_mtx);
		if (error) {
			lck_mtx_unlock(asdev->asdev_mtx);
			slck_unlock(&asdev->asdev_sx);
			return error;
		}
	}
	asdev->asdev_reads++;
	while ((ase = asdev->asdev_queue.tqh_first) != NULL && uio_resid(uio) > 0) {
		toread = (uint32_t)MIN((int64_t)(ase->ase_record_len - asdev->asdev_qoffset), uio_resid(uio));
		lck_mtx_unlock(asdev->asdev_mtx);
		error = uiomove((char *)ase->ase_record + asdev->asdev_qoffset, (int)toread, uio);
		if (error) {
			slck_unlock(&asdev->asdev_sx);
			return error;
		}
		lck_mtx_lock(asdev->asdev_mtx);
		asdev->asdev_qoffset += toread;
		if (asdev->asdev_qoffset == ase->ase_record_len) {
			TQ_REMOVE(&asdev->asdev_queue, ase, ase_queue);
			asdev->asdev_qbyteslen -= ase->ase_record_len;
			audit_sdev_entry_free(ase);
			asdev->asdev_qlen--;
			asdev->asdev_qoffset = 0;
		}
	}
	lck_mtx_unlock(asdev->asdev_mtx);
	slck_unlock(&asdev->asdev_sx);
	return 0;
}

static int audit_sdev_poll(dev_t dev, int events, void *wql, proc_t p)
{
	struct audit_sdev *asdev = G.sdev_dtab[minor(dev)];
	int revents = 0;

	if (events & (POLLIN | POLLRDNORM)) {
		lck_mtx_lock(asdev->asdev_mtx);
		if (asdev->asdev_queue.tqh_first != NULL) {
			revents |= events & (POLLIN | POLLRDNORM);
		} else {
			selrecord(p, asdev->asdev_selinfo, wql);
		}
		lck_mtx_unlock(asdev->asdev_mtx);
	}
	return revents;
}

static int audit_sdev_clone(dev_t dev, int action)
{
	(void)dev;
	if (action == DEVFS_CLONE_ALLOC) {
		for (int i = 0; i < MAX_AUDIT_SDEVS; i++) {
			if (G.sdev_dtab[i] == NULL) {
				return i;
			}
		}
		return 0;
	}
	return -1;
}

static int audit_sdev_init(void)
{
	struct cdevsw sw;

	TQ_INIT(&G.sdev_list);
	G.sdev_lock = lck_rw_alloc_init(G.grp, NULL);
	memset(&sw, 0, sizeof(sw));
	sw.d_open = (void *)audit_sdev_open;
	sw.d_close = (void *)audit_sdev_close;
	sw.d_read = (void *)audit_sdev_read;
	sw.d_write = (void *)enodev;
	sw.d_ioctl = (void *)audit_sdev_ioctl;
	sw.d_stop = (void *)enodev;
	sw.d_reset = (void *)enodev;
	sw.d_select = (void *)audit_sdev_poll;
	sw.d_mmap = (void *)enodev;
	sw.d_strategy = (void *)enodev_strat;
	G.sdev_major = cdevsw_add(-1, &sw);
	if (G.sdev_major < 0) {
		return -1;
	}
	G.devnode = devfs_make_node_clone(makedev(G.sdev_major, 0), DEVFS_CHAR, UID_ROOT, GID_WHEEL, 0644,
	    audit_sdev_clone, "auditsessions");
	return G.devnode == NULL ? -1 : 0;
}

/* ---- 会话事件的 BSM 记录（audit_session_event + kaudit_to_bsm + kau_close + audit_bsm_token.c）----
 * macOS 经审计工作线程异步送进 /dev/auditsessions；宿主没有这条流水线，这里同步编码并投递。
 * 记录：header32 | arg64 sflags | arg32 am_success | arg32 am_failure | subject32[_ex] | return32 | trailer
 * 主体 ruid/rgid/egid/pid/euid 为 0（audit_new(event, PROC_NULL, NULL)），宿主 kinfo 取默认（IPv4 0）→ header32。 */
#define AUT_HEADER32 0x14
#define AUT_TRAILER 0x13
#define AUT_TRAILER_MAGIC 0xb105
#define AUT_ARG32 0x2d
#define AUT_ARG64 0x71
#define AUT_SUBJECT32 0x24
#define AUT_SUBJECT32_EX 0x7a
#define AUT_RETURN32 0x27
#define AUDIT_HEADER_VERSION_OPENBSM 11
#define AUDIT_HEADER_SIZE 18
#define AUDIT_TRAILER_SIZE 7

static uint8_t *put8(uint8_t *d, uint8_t v) { *d = v; return d + 1; }
static uint8_t *put16(uint8_t *d, uint16_t v) { d[0] = v >> 8; d[1] = v; return d + 2; }
static uint8_t *put32(uint8_t *d, uint32_t v) { d[0] = v >> 24; d[1] = v >> 16; d[2] = v >> 8; d[3] = v; return d + 4; }
static uint8_t *put64(uint8_t *d, uint64_t v) { return put32(put32(d, (uint32_t)(v >> 32)), (uint32_t)v); }
static uint8_t *putmem(uint8_t *d, const void *s, size_t n) { memcpy(d, s, n); return d + n; }

static uint8_t *au_to_arg(uint8_t *d, uint8_t tok, uint8_t n, const char *text, uint64_t v)
{
	uint16_t textlen = 0;
	while (text[textlen]) {
		textlen++;
	}
	textlen++;
	d = put8(d, tok);
	d = put8(d, n);
	d = (tok == AUT_ARG64) ? put64(d, v) : put32(d, (uint32_t)v);
	d = put16(d, textlen);
	return putmem(d, text, textlen);
}

static void audit_session_event(int event, auditinfo_addr_t *aia_p)
{
	uint8_t rec[256], *d;
	uint64_t sec;
	uint32_t usec;
	uint32_t len;
	struct au_tid_addr *tid;

	if (aia_p == NULL || G.sdev_list.tqh_first == NULL) {
		return;                                    /* 没有监听者：记录只会被丢弃 */
	}
	d = rec + AUDIT_HEADER_SIZE;
	d = au_to_arg(d, AUT_ARG64, 1, "sflags", aia_p->ai_flags);
	d = au_to_arg(d, AUT_ARG32, 2, "am_success", aia_p->ai_mask.am_success);
	d = au_to_arg(d, AUT_ARG32, 3, "am_failure", aia_p->ai_mask.am_failure);
	tid = &aia_p->ai_termid;
	if (tid->at_type == AU_IPv6) {
		d = put8(d, AUT_SUBJECT32_EX);
	} else {
		d = put8(d, AUT_SUBJECT32);
	}
	d = put32(d, aia_p->ai_auid);
	d = put32(d, 0);                               /* euid */
	d = put32(d, 0);                               /* egid */
	d = put32(d, 0);                               /* ruid */
	d = put32(d, 0);                               /* rgid */
	d = put32(d, 0);                               /* pid */
	d = put32(d, (uint32_t)aia_p->ai_asid);
	if (tid->at_type == AU_IPv6) {
		d = put32(d, tid->at_port);
		d = put32(d, tid->at_type);
		d = putmem(d, &tid->at_addr[0], 4 * sizeof(uint32_t));
	} else if (tid->at_type == AU_IPv4) {
		d = put32(d, tid->at_port);
		d = putmem(d, &tid->at_addr[0], sizeof(uint32_t));
	} else {
		d = put32(d, 0);
		d = put32(d, 0);
	}
	d = put8(d, AUT_RETURN32);
	d = put8(d, 0);
	d = put32(d, 0);
	len = (uint32_t)(d - rec) + AUDIT_TRAILER_SIZE;

	clock_get_calendar_microtime(&sec, &usec);
	d = rec;
	d = put8(d, AUT_HEADER32);
	d = put32(d, len);
	d = put8(d, AUDIT_HEADER_VERSION_OPENBSM);
	d = put16(d, (uint16_t)event);
	d = put16(d, 0);
	d = put32(d, (uint32_t)sec);
	d = put32(d, usec / 1000);
	d = rec + len - AUDIT_TRAILER_SIZE;
	d = put8(d, AUT_TRAILER);
	d = put16(d, AUT_TRAILER_MAGIC);
	put32(d, len);
	audit_sdev_submit(aia_p->ai_auid, aia_p->ai_asid, rec, len);
}

/* ---- 启动：ipc_kobject_register_startup 首次被调时清空状态、登记会话端口类型；顺带注册补的 sysctl ---- */
extern void refract_sysctl_startup(void);
extern void refract_sysv_startup(void);
extern void refract_iogpu_startup(void);
/* 整个可写区（各 .c 的 .bss，链接到 __DATA 段尾）的起止，由 build.py 按链接结果给出 */
extern char refract_data_start[], refract_data_end[];
void refract_audit_startup(void)
{
	struct ikops ops;

	if (G.magic == STATE_MAGIC) {
		return;
	}
	/* __DATA 段尾开机内容不保证为零：其它文件的 .bss（refract_sysv、sem/msg/shm/sysctl/bootstate/
	 * identitysvc/iogpu 的状态指针等）都靠“为零 = 未初始化”判断，这里在一切子系统启动之前整体清零。
	 * 本函数是第一个碰可写区的入口（ipc_kobject_register_startup，早于 BSD 初始化，单线程）。 */
	memset(refract_data_start, 0, (size_t)((unsigned long)refract_data_end - (unsigned long)refract_data_start));
	memset(&G, 0, sizeof(G));
	G.magic = STATE_MAGIC;
	memset(&ops, 0, sizeof(ops));
	ops.type = IKOT_AU_SESSIONPORT;
	ops.bits = 1;                                  /* iko_op_stable */
	ops.name = "IKOT_AU_SESSIONPORT";
	ops.no_senders = audit_session_no_senders;
	ipc_kobject_register_startup(&ops);
	refract_sysctl_startup();
	refract_sysv_startup();
	refract_iogpu_startup();
}
