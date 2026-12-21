/*
 * macOS 12 内核有、iOS 内核（embedded 配置）没编的 sysctl 节点（逐项对比两边 sysctl_oid 表得出）。
 * 这里补的是 macOS 用户态会读写、语义可在 iOS 内核上如实给出的那部分，定义照 xnu-8020 源码：
 *   kern.osproductversioncompat   bsd/kern/kern_sysctl.c：launchd 开机写一次 SystemVersionCompat 的版本
 *   kern.ds_supgroups_supported   bsd/kern/kern_credential.c：目录服务声明支持外部补充组（opendirectoryd 写）
 *   kern.hv_support               kern_sysctl.c：Hypervisor.framework 支持与否；A8X 没有 EL2 虚拟化 → 0
 *   kern.coredump / sugid_coredump / corefile   kern_sysctl.c：core dump 开关与路径（ReportCrash/launchd 读）
 *   kern.progressmeterenable / progressmeter    kern_sysctl.c：开机进度条
 *   kern.hibernatemode / hibernatefile          IOKit IOHibernateIO.cpp：powerd 读写；本机不支持休眠镜像，存值即可
 *   sysctl.proc_translated        kern_sysctl.c：当前进程是否 Rosetta 转译；arm64 原生 → 0
 *   vm.cs_process_enforcement / cs_system_enforcement / cs_library_validation / cs_enforcement_panic
 *                                 bsd/kern/kern_cs.c：macOS 默认 0 / 1 / 0 / 0
 *   vm.enforce_shared_cache_dir   bsd/vm/vm_unix.c：默认 0
 * 未补（对应功能整块不在这台机器上，用户态按"没有该 sysctl"处理即可）：kern.sysv.*（随 sysv_* 移植一起补）、
 * x86 的 hw.optional.*、Rosetta 的 *arch_affinity、kern.hv.*、NFS/autofs/apfs fusion、net.smb、dtrace、
 * macOS AMFI 的 security.mac.amfi.*、debug.* 的 Mac 硬件驱动统计。
 * oid 结构按 xnu-8020 sysctl.h（80 字节）；指针只能运行时写（链接器不登记绝对指针），由启动钩子注册。
 */
typedef unsigned int uint32_t;
typedef unsigned long size_t;
typedef struct proc *proc_t;

struct sysctl_req;
struct sysctl_oid_list;
struct sysctl_oid {
	struct sysctl_oid_list *oid_parent;
	void *oid_link;
	int oid_number;
	int oid_kind;
	void *oid_arg1;
	int oid_arg2;
	const char *oid_name;
	int (*oid_handler)(struct sysctl_oid *, void *, int, struct sysctl_req *);
	const char *oid_fmt;
	const char *oid_descr;
	int oid_version;
	int oid_refcnt;
};

#define CTLTYPE_INT     2
#define CTLTYPE_STRING  3
#define CTLFLAG_RD      0x80000000u
#define CTLFLAG_WR      0x40000000u
#define CTLFLAG_RW      (CTLFLAG_RD | CTLFLAG_WR)
#define CTLFLAG_ANYBODY 0x10000000u
#define CTLFLAG_KERN    0x01000000u
#define CTLFLAG_LOCKED  0x00800000u
#define CTLFLAG_OID2    0x00400000u
#define OID_AUTO        (-1)
#define SYSCTL_OID_VERSION 1
#define EPERM 1

extern struct sysctl_oid_list sysctl__kern_children;
extern struct sysctl_oid_list sysctl__vm_children;
extern struct sysctl_oid_list sysctl__sysctl_children;
extern void sysctl_register_oid(struct sysctl_oid *);
extern int sysctl_handle_int(struct sysctl_oid *, void *, int, struct sysctl_req *);
extern int sysctl_handle_string(struct sysctl_oid *, void *, int, struct sysctl_req *);
extern int proc_selfpid(void);

/* sysctl_req 里 newptr 非 0 表示写（xnu-8020 struct sysctl_req：p, lock, oldptr, oldlen, oldidx, oldfunc, newptr…） */
struct sysctl_req_head {
	proc_t p;
	int lock;
	unsigned long long oldptr;
	size_t oldlen;
	size_t oldidx;
	void *oldfunc;
	unsigned long long newptr;
};

#define NOIDS 16
/* 可写段空间很小：状态整体运行时分配，.bss 里只留一个指针 */
struct compat_state {
	struct sysctl_oid oid[NOIDS];
	int n;
	char osproductversioncompat[48];
	char corefile[1024];
	char hibernatefile[1024];
	int ds_supgroups_supported, hv_support, coredump, sugid_coredump, progressmeterenable, progressmeter;
	int hibernatemode, proc_translated;
	int cs_process_enforcement, cs_system_enforcement, cs_library_validation, cs_enforcement_panic;
	int enforce_shared_cache_dir;
};
static struct compat_state *SP;
#define S (*SP)
extern void *kalloc_data(size_t, int);
#define Z_WAITOK_ZERO 4

/* 只有 launchd 能写，且只写一次（xnu _already_set_or_not_launchd） */
static int handle_osproductversioncompat(struct sysctl_oid *oidp, void *arg1, int arg2, struct sysctl_req *req)
{
	if (((struct sysctl_req_head *)req)->newptr != 0 &&
	    (S.osproductversioncompat[0] != '\0' || proc_selfpid() != 1)) {
		return EPERM;
	}
	return sysctl_handle_string(oidp, arg1, arg2, req);
}

static void add(struct sysctl_oid_list *parent, const char *name, uint32_t kind, void *arg1, int arg2,
    int (*handler)(struct sysctl_oid *, void *, int, struct sysctl_req *), const char *fmt)
{
	struct sysctl_oid *o = &S.oid[S.n++];
	o->oid_parent = parent;
	o->oid_number = OID_AUTO;
	o->oid_kind = (int)(kind | CTLFLAG_OID2 | CTLFLAG_LOCKED);
	o->oid_arg1 = arg1;
	o->oid_arg2 = arg2;
	o->oid_name = name;
	o->oid_handler = handler;
	o->oid_fmt = fmt;
	o->oid_descr = "";
	o->oid_version = SYSCTL_OID_VERSION;
	sysctl_register_oid(o);
}

static void copy_str(char *dst, const char *src)
{
	while ((*dst++ = *src++) != '\0') {
	}
}

extern void refract_bootstate_startup(void);

void refract_sysctl_startup(void)
{
	if (SP != 0) {
		return;
	}
	refract_bootstate_startup();
	SP = kalloc_data(sizeof(struct compat_state), Z_WAITOK_ZERO);
	if (SP == 0) {
		return;
	}
	S.coredump = 1;
	S.cs_system_enforcement = 1;
	copy_str(S.corefile, "/cores/core.%P");
	add(&sysctl__kern_children, "osproductversioncompat", CTLTYPE_STRING | CTLFLAG_RW | CTLFLAG_KERN,
	    S.osproductversioncompat, sizeof(S.osproductversioncompat), handle_osproductversioncompat, "A");
	add(&sysctl__kern_children, "ds_supgroups_supported", CTLTYPE_INT | CTLFLAG_RW,
	    &S.ds_supgroups_supported, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "hv_support", CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_KERN,
	    &S.hv_support, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "coredump", CTLTYPE_INT | CTLFLAG_RW,
	    &S.coredump, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "sugid_coredump", CTLTYPE_INT | CTLFLAG_RW,
	    &S.sugid_coredump, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "corefile", CTLTYPE_STRING | CTLFLAG_RW,
	    S.corefile, sizeof(S.corefile), sysctl_handle_string, "A");
	add(&sysctl__kern_children, "progressmeterenable", CTLTYPE_INT | CTLFLAG_RW,
	    &S.progressmeterenable, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "progressmeter", CTLTYPE_INT | CTLFLAG_RW,
	    &S.progressmeter, 0, sysctl_handle_int, "I");
	/* 只有 root 能写（powerd/pmset 都是 root）；原来带 CTLFLAG_ANYBODY，任何进程都能改 */
	add(&sysctl__kern_children, "hibernatemode", CTLTYPE_INT | CTLFLAG_RW,
	    &S.hibernatemode, 0, sysctl_handle_int, "I");
	add(&sysctl__kern_children, "hibernatefile", CTLTYPE_STRING | CTLFLAG_RW,
	    S.hibernatefile, sizeof(S.hibernatefile), sysctl_handle_string, "A");
	add(&sysctl__sysctl_children, "proc_translated", CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_ANYBODY,
	    &S.proc_translated, 0, sysctl_handle_int, "I");
	add(&sysctl__vm_children, "cs_process_enforcement", CTLTYPE_INT | CTLFLAG_RW,
	    &S.cs_process_enforcement, 0, sysctl_handle_int, "I");
	add(&sysctl__vm_children, "cs_system_enforcement", CTLTYPE_INT | CTLFLAG_RD,
	    &S.cs_system_enforcement, 0, sysctl_handle_int, "I");
	add(&sysctl__vm_children, "cs_library_validation", CTLTYPE_INT | CTLFLAG_RD,
	    &S.cs_library_validation, 0, sysctl_handle_int, "I");
	add(&sysctl__vm_children, "cs_enforcement_panic", CTLTYPE_INT | CTLFLAG_RW,
	    &S.cs_enforcement_panic, 0, sysctl_handle_int, "I");
	add(&sysctl__vm_children, "enforce_shared_cache_dir", CTLTYPE_INT | CTLFLAG_RW,
	    &S.enforce_shared_cache_dir, 0, sysctl_handle_int, "I");
}
