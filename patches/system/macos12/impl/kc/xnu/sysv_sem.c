/*
 * SysV 信号量（系统调用 251 semsys、254 semctl、255 semget、256 semop）：iOS 内核没编 SYSV_SEM，这几项是
 * nosys。按 xnu-8020 bsd/kern/sysv_sem.c 实现：ipcperm 权限、IPC_PRIVATE/IPC_CREAT/IPC_EXCL、semop 的
 * 全有或全无语义与可中断睡眠（PCATCH）、IPC_NOWAIT、SEM_UNDO（进程退出时 refract_sem_exit 回滚，挂在
 * proc_exit 里 xnu 调 semexit 的位置）、semctl 全部命令；semid 表、信号量池、undo 表按 xnu 的方式随用随扩，
 * 上限即 macOS 默认的 kern.sysv.sem*（可在首次分配前改写，同 xnu）。
 * 与 xnu 的差异：无 MAC 钩子与审计参数；只有 64 位用户结构（arm64 iOS 内核不跑 32 位进程）；
 * 内部表一律 kalloc_data（xnu 部分用 kalloc_type/zalloc_permanent），semid 块不回收，同 xnu。
 * 状态块挂在 refract_sysv->sem 下，启动钩子里分配（本文件没有可写全局）。
 */
#include "sysv_ipc.h"

#define GETNCNT 3
#define GETPID  4
#define GETVAL  5
#define GETALL  6
#define GETZCNT 7
#define SETVAL  8
#define SETALL  9
#define SEM_UNDO 010000

struct sem {
	unsigned short semval;
	pid_t sempid;
	unsigned short semncnt;
	unsigned short semzcnt;
};

struct sembuf {
	unsigned short sem_num;
	short sem_op;
	short sem_flg;
};

/* 内核内部的 semid_ds（xnu user_semid_ds；MAC label 不要） */
struct semid_kernel {
	struct ipc_perm sem_perm;
	struct sem *sem_base;
	unsigned short sem_nsems;
	long sem_otime;
	long sem_ctime;
};

#pragma pack(4)
struct user64_semid_ds {
	struct ipc_perm sem_perm;
	int32_t sem_base;
	unsigned short sem_nsems;
	int64_t sem_otime;
	int32_t sem_pad1;
	int64_t sem_ctime;
	int32_t sem_pad2;
	int32_t sem_pad3[4];
};
#pragma pack()
_Static_assert(sizeof(struct user64_semid_ds) == 72, "user64_semid_ds");

struct undo {
	short une_adjval;
	short une_num;
	int une_id;
	struct undo *une_next;
};

struct sem_undo {
	int un_next_idx;
	proc_t un_proc;
	short un_cnt;
	struct undo *un_ent;
};

struct seminfo {
	int semmap, semmni, semmns, semmnu, semmsl, semopm, semume, semusz, semvmx, semaem;
};

#define SEMVMX  32767
#define SEMAEM  16384
#define SEMMNS  (1048576 / sizeof(struct sem))
#define SEMMNI  SEMMNS
#define SEMUME  10
#define SEMMNU  SEMMNS
#define SEMMAP  30
#define SEMMSL  SEMMNS
#define SEMOPM  5
#define SEMUSZ  sizeof(struct sem_undo)
#define SEM_ALLOC  01000
#define SEMMNI_INC 32
#define SEMMNS_INC 64
#define SEMMNU_INC 32
#define MIN(a, b) ((a) < (b) ? (a) : (b))

enum { OID_SEMMNI, OID_SEMMNS, OID_SEMMNU, OID_SEMMSL, OID_SEMUME, OID_IPCS_SEM, NOIDS };

struct sem_state {
	lck_mtx_t *mtx;
	struct seminfo limit;           /* xnu limitseminfo：硬上限（kern.sysv.sem*） */
	struct seminfo info;            /* xnu seminfo：当前已分配 */
	int semtot;                     /* 已用信号量数 */
	struct semid_kernel **semas;    /* semid 块表，每块 SEMMNI_INC 个，块地址不变（睡眠者以它为等待通道） */
	struct sem *sem_pool;
	int semu_list_idx;              /* 活动 undo 结构链 */
	struct sem_undo *semu;
	struct sysctl_oid oid[NOIDS];
};
#define S (refract_sysv->sem)

#define SEM_LOCK()   lck_mtx_lock(S->mtx)
#define SEM_UNLOCK() lck_mtx_unlock(S->mtx)
#define SEMU(ix)     (&S->semu[ix])

static void *sem_realloc(void *old, size_t oldsz, size_t newsz)
{
	void *p = kalloc_data(newsz, Z_WAITOK | Z_ZERO);
	if (p != NULL && old != NULL) {
		memcpy(p, old, oldsz);
		kfree_data(old, oldsz);
	}
	return p;
}

static inline struct semid_kernel *sema_get_by_id(int i)
{
	return &S->semas[i / SEMMNI_INC][i % SEMMNI_INC];
}

static int grow_semu_array(void)
{
	int old_size = S->info.semmnu;
	int new_size;
	struct sem_undo *n;
	if (old_size >= S->limit.semmnu) {
		return 0;
	}
	new_size = MIN((old_size + 1 + SEMMNU_INC - 1) / SEMMNU_INC * SEMMNU_INC, S->limit.semmnu);
	n = sem_realloc(S->semu, sizeof(struct sem_undo) * old_size, sizeof(struct sem_undo) * new_size);
	if (n == NULL) {
		return 0;
	}
	S->semu = n;
	S->info.semmnu = new_size;
	return 1;
}

static int grow_sema_array(void)
{
	int old_size = S->info.semmni;
	struct semid_kernel **arr, *chunk;
	if (old_size >= S->limit.semmni) {
		return 0;
	}
	arr = sem_realloc(S->semas, sizeof(*arr) * (old_size / SEMMNI_INC),
	    sizeof(*arr) * (old_size / SEMMNI_INC + 1));
	if (arr == NULL) {
		return 0;
	}
	S->semas = arr;
	chunk = kalloc_data(sizeof(struct semid_kernel) * SEMMNI_INC, Z_WAITOK | Z_ZERO | Z_NOFAIL);
	arr[old_size / SEMMNI_INC] = chunk;     /* 清零即 sem_base/mode 为 0：未使用 */
	S->info.semmni += SEMMNI_INC;
	return 1;
}

static int grow_sem_pool(int new_pool_size)
{
	struct sem *n;
	int i;
	if (new_pool_size < S->semtot || new_pool_size > S->limit.semmns) {
		return 0;
	}
	new_pool_size = (new_pool_size / SEMMNS_INC + 1) * SEMMNS_INC;
	new_pool_size = new_pool_size > S->limit.semmns ? S->limit.semmns : new_pool_size;
	n = sem_realloc(S->sem_pool, sizeof(struct sem) * S->info.semmns, sizeof(struct sem) * new_pool_size);
	if (n == NULL) {
		return 0;
	}
	for (i = 0; i < S->info.semmni; i++) {
		struct semid_kernel *k = sema_get_by_id(i);
		if (k->sem_perm.mode & SEM_ALLOC) {
			k->sem_base = n + (k->sem_base - S->sem_pool);
		}
	}
	S->sem_pool = n;
	S->info.semmns = new_pool_size;
	return 1;
}

static int semu_alloc(proc_t p)
{
	int i, attempt;
	struct sem_undo *suptr;
	int *supidx;
	for (attempt = 0; attempt < 2; attempt++) {
		for (i = 0; i < S->info.semmnu; i++) {
			suptr = SEMU(i);
			if (suptr->un_proc == NULL) {
				suptr->un_next_idx = S->semu_list_idx;
				S->semu_list_idx = i;
				suptr->un_cnt = 0;
				suptr->un_ent = NULL;
				suptr->un_proc = p;
				return i;
			}
		}
		if (attempt == 0) {
			int did_something = 0;
			supidx = &S->semu_list_idx;
			while (*supidx != -1) {
				suptr = SEMU(*supidx);
				if (suptr->un_cnt == 0) {
					suptr->un_proc = NULL;
					*supidx = suptr->un_next_idx;
					did_something = 1;
				} else {
					supidx = &suptr->un_next_idx;
				}
			}
			if (!did_something && !grow_semu_array()) {
				return -1;
			}
		} else {
			panic("semu_alloc - second attempt failed");
		}
	}
	return -1;
}

static int semundo_adjust(proc_t p, int *supidx, int semid, int semnum, int adjval)
{
	struct sem_undo *suptr = NULL;
	int suidx, i;
	struct undo *sueptr, **suepptr, *n;

	suidx = *supidx;
	if (suidx == -1) {
		for (suidx = S->semu_list_idx; suidx != -1; suidx = suptr->un_next_idx) {
			suptr = SEMU(suidx);
			if (suptr->un_proc == p) {
				*supidx = suidx;
				break;
			}
		}
		if (suidx == -1) {
			if (adjval == 0) {
				return 0;
			}
			suidx = semu_alloc(p);
			if (suidx == -1) {
				return ENOSPC;
			}
			*supidx = suidx;
		}
	}
	suptr = SEMU(suidx);
	for (i = 0, suepptr = &suptr->un_ent, sueptr = suptr->un_ent; i < suptr->un_cnt;
	    i++, suepptr = &sueptr->une_next, sueptr = sueptr->une_next) {
		if (sueptr->une_id != semid || sueptr->une_num != semnum) {
			continue;
		}
		if (adjval == 0) {
			sueptr->une_adjval = 0;
		} else {
			sueptr->une_adjval += adjval;
		}
		if (sueptr->une_adjval == 0) {
			suptr->un_cnt--;
			*suepptr = sueptr->une_next;
			kfree_data(sueptr, sizeof(*sueptr));
		}
		return 0;
	}
	if (adjval == 0) {
		return 0;
	}
	if (suptr->un_cnt == S->limit.semume) {
		return EINVAL;
	}
	n = kalloc_data(sizeof(*n), Z_WAITOK | Z_NOFAIL);
	n->une_next = suptr->un_ent;
	suptr->un_ent = n;
	suptr->un_cnt++;
	n->une_adjval = (short)adjval;
	n->une_id = semid;
	n->une_num = (short)semnum;
	return 0;
}

static void semundo_clear(int semid, int semnum)
{
	struct sem_undo *suptr;
	int suidx;
	for (suidx = S->semu_list_idx; suidx != -1; suidx = suptr->un_next_idx) {
		struct undo *sueptr, **suepptr;
		int i = 0;
		suptr = SEMU(suidx);
		sueptr = suptr->un_ent;
		suepptr = &suptr->un_ent;
		while (i < suptr->un_cnt) {
			if (sueptr->une_id == semid) {
				if (semnum == -1 || sueptr->une_num == semnum) {
					suptr->un_cnt--;
					*suepptr = sueptr->une_next;
					kfree_data(sueptr, sizeof(*sueptr));
					sueptr = *suepptr;
					continue;
				}
				if (semnum != -1) {
					break;
				}
			}
			i++;
			suepptr = &sueptr->une_next;
			sueptr = sueptr->une_next;
		}
	}
}

static void semid_ds_kernelto64(struct semid_kernel *in, struct user64_semid_ds *out)
{
	bzero(out, sizeof(*out));
	out->sem_perm = in->sem_perm;
	out->sem_base = 0;              /* 上游给的是内核堆指针低 32 位，用户态用不上，只会泄漏 KASLR 信息 */
	out->sem_nsems = in->sem_nsems;
	out->sem_otime = in->sem_otime;
	out->sem_ctime = in->sem_ctime;
}

/* ---- 系统调用 ---- */

struct semctl_args {
	int semid;
	char semid_pad[4];
	int semnum;
	char semnum_pad[4];
	int cmd;
	char cmd_pad[4];
	user_addr_t arg;        /* semun：buf/array 指针，或 SETVAL 时低 32 位是值 */
};

int refract_semctl(proc_t p, struct semctl_args *uap, int32_t *retval)
{
	int semid = uap->semid;
	int semnum = uap->semnum;
	int cmd = uap->cmd;
	user_addr_t user_arg = uap->arg;
	kauth_cred_t cred = kauth_cred_get();
	int i, rval = 0, eval = 0;
	struct semid_kernel *k;

	SEM_LOCK();
	semid = IPCID_TO_IX(semid);
	if (semid < 0 || semid >= S->info.semmni) {
		eval = EINVAL;
		goto out;
	}
	k = sema_get_by_id(semid);
	if ((k->sem_perm.mode & SEM_ALLOC) == 0 || k->sem_perm._seq != IPCID_TO_SEQ(uap->semid)) {
		eval = EINVAL;
		goto out;
	}

	if (cmd == IPC_RMID) {
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_M))) {
			goto out;
		}
		k->sem_perm.cuid = kauth_cred_getuid(cred);
		k->sem_perm.uid = kauth_cred_getuid(cred);
		S->semtot -= k->sem_nsems;
		for (i = (int)(k->sem_base - S->sem_pool); i < S->semtot; i++) {
			S->sem_pool[i] = S->sem_pool[i + k->sem_nsems];
		}
		for (i = 0; i < S->info.semmni; i++) {
			struct semid_kernel *k2 = sema_get_by_id(i);
			if ((k2->sem_perm.mode & SEM_ALLOC) && k2->sem_base > k->sem_base) {
				k2->sem_base -= k->sem_nsems;
			}
		}
		k->sem_perm.mode = 0;
		semundo_clear(semid, -1);
		wakeup(k);
	} else if (cmd == IPC_SET) {
		struct user64_semid_ds ds;
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_M))) {
			goto out;
		}
		if ((eval = copyin(user_arg, &ds, sizeof(ds))) != 0) {
			goto out;
		}
		k->sem_perm.uid = ds.sem_perm.uid;
		k->sem_perm.gid = ds.sem_perm.gid;
		k->sem_perm.mode = (k->sem_perm.mode & ~0777) | (ds.sem_perm.mode & 0777);
		k->sem_ctime = sysv_time();
	} else if (cmd == IPC_STAT) {
		struct user64_semid_ds ds;
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_R))) {
			goto out;
		}
		semid_ds_kernelto64(k, &ds);
		eval = copyout(&ds, user_arg, sizeof(ds));
	} else if (cmd == GETNCNT || cmd == GETPID || cmd == GETVAL || cmd == GETZCNT) {
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_R))) {
			goto out;
		}
		if (semnum < 0 || semnum >= k->sem_nsems) {
			eval = EINVAL;
			goto out;
		}
		if (cmd == GETNCNT) {
			rval = k->sem_base[semnum].semncnt;
		} else if (cmd == GETPID) {
			rval = k->sem_base[semnum].sempid;
		} else if (cmd == GETVAL) {
			rval = k->sem_base[semnum].semval;
		} else {
			rval = k->sem_base[semnum].semzcnt;
		}
	} else if (cmd == GETALL) {
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_R))) {
			goto out;
		}
		for (i = 0; i < k->sem_nsems; i++) {
			eval = copyout(&k->sem_base[i].semval, user_arg + i * sizeof(unsigned short),
			    sizeof(unsigned short));
			if (eval != 0) {
				break;
			}
		}
	} else if (cmd == SETVAL) {
		uint32_t newsemval;
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_W))) {
			goto out;
		}
		if (semnum < 0 || semnum >= k->sem_nsems) {
			eval = EINVAL;
			goto out;
		}
		newsemval = (uint32_t)user_arg;
		if (newsemval > (uint32_t)S->info.semvmx) {
			eval = ERANGE;
			goto out;
		}
		k->sem_base[semnum].semval = (unsigned short)newsemval;
		k->sem_base[semnum].sempid = proc_pid(p);
		semundo_clear(semid, semnum);
		wakeup(k);
	} else if (cmd == SETALL) {
		if ((eval = refract_ipcperm(cred, &k->sem_perm, IPC_W))) {
			goto out;
		}
		for (i = 0; i < k->sem_nsems; i++) {
			eval = copyin(user_arg + i * sizeof(unsigned short), &k->sem_base[i].semval,
			    sizeof(unsigned short));
			if (eval != 0) {
				break;
			}
			k->sem_base[i].sempid = proc_pid(p);
		}
		semundo_clear(semid, -1);
		wakeup(k);
	} else {
		eval = EINVAL;
		goto out;
	}
	if (eval == 0) {
		*retval = rval;
	}
out:
	SEM_UNLOCK();
	return eval;
}

struct semget_args {
	key_t key;
	char key_pad[4];
	int nsems;
	char nsems_pad[4];
	int semflg;
	char semflg_pad[4];
};

int refract_semget(proc_t p, struct semget_args *uap, int32_t *retval)
{
	int semid, eval;
	int key = uap->key;
	int nsems = uap->nsems;
	int semflg = uap->semflg;
	kauth_cred_t cred = kauth_cred_get();
	struct semid_kernel *k = NULL;
	(void)p;

	SEM_LOCK();
	if (key != IPC_PRIVATE) {
		for (semid = 0; semid < S->info.semmni; semid++) {
			k = sema_get_by_id(semid);
			if ((k->sem_perm.mode & SEM_ALLOC) && k->sem_perm._key == key) {
				break;
			}
		}
		if (semid < S->info.semmni) {
			if ((eval = refract_ipcperm(cred, &k->sem_perm, semflg & 0700))) {
				goto out;
			}
			if (nsems < 0 || k->sem_nsems < nsems) {
				eval = EINVAL;
				goto out;
			}
			if ((semflg & IPC_CREAT) && (semflg & IPC_EXCL)) {
				eval = EEXIST;
				goto out;
			}
			goto found;
		}
	}
	if (key == IPC_PRIVATE || (semflg & IPC_CREAT)) {
		/* sem_nsems 只有 16 位：semmsl 被 sysctl 调大后 nsems 截断，semtot 却按全值累加，池会被白白吃光 */
		if (nsems <= 0 || nsems > S->limit.semmsl || nsems > 0xffff) {
			eval = EINVAL;
			goto out;
		}
		if (nsems > S->info.semmns - S->semtot && !grow_sem_pool(S->semtot + nsems)) {
			eval = ENOSPC;
			goto out;
		}
		for (semid = 0; semid < S->info.semmni; semid++) {
			if ((sema_get_by_id(semid)->sem_perm.mode & SEM_ALLOC) == 0) {
				break;
			}
		}
		if (semid == S->info.semmni && !grow_sema_array()) {
			eval = ENOSPC;
			goto out;
		}
		k = sema_get_by_id(semid);
		k->sem_perm._key = key;
		k->sem_perm.cuid = kauth_cred_getuid(cred);
		k->sem_perm.uid = kauth_cred_getuid(cred);
		k->sem_perm.cgid = kauth_cred_getgid(cred);
		k->sem_perm.gid = kauth_cred_getgid(cred);
		k->sem_perm.mode = (semflg & 0777) | SEM_ALLOC;
		k->sem_perm._seq = (k->sem_perm._seq + 1) & 0x7fff;
		k->sem_nsems = (unsigned short)nsems;
		k->sem_otime = 0;
		k->sem_ctime = sysv_time();
		k->sem_base = &S->sem_pool[S->semtot];
		S->semtot += nsems;
		bzero(k->sem_base, sizeof(k->sem_base[0]) * nsems);
	} else {
		eval = ENOENT;
		goto out;
	}
found:
	*retval = IXSEQ_TO_IPCID(semid, k->sem_perm);
	eval = 0;
out:
	SEM_UNLOCK();
	return eval;
}

struct semop_args {
	int semid;
	char semid_pad[4];
	user_addr_t sops;
	int nsops;
	char nsops_pad[4];
};

int refract_semop(proc_t p, struct semop_args *uap, int32_t *retval)
{
	int semid = uap->semid;
	int nsops = uap->nsops;
	struct sembuf sops[SEMOPM];
	struct semid_kernel *k;
	struct sembuf *sopptr = NULL;
	struct sem *semptr = NULL;
	int supidx = -1;
	int i, j, eval;
	int do_wakeup, do_undos;

	SEM_LOCK();
	semid = IPCID_TO_IX(semid);
	if (semid < 0 || semid >= S->info.semmni) {
		eval = EINVAL;
		goto out;
	}
	k = sema_get_by_id(semid);
	if ((k->sem_perm.mode & SEM_ALLOC) == 0 || k->sem_perm._seq != IPCID_TO_SEQ(uap->semid)) {
		eval = EINVAL;
		goto out;
	}
	if ((eval = refract_ipcperm(kauth_cred_get(), &k->sem_perm, IPC_W))) {
		goto out;
	}
	if (nsops < 0 || nsops > S->info.semopm) {
		eval = E2BIG;
		goto out;
	}
	if ((eval = copyin(uap->sops, sops, nsops * sizeof(struct sembuf))) != 0) {
		goto out;
	}

	/* 整组操作要么全做要么不做：做不了就回滚、睡下、醒来重来 */
	do_undos = 0;
	for (;;) {
		do_wakeup = 0;
		for (i = 0; i < nsops; i++) {
			sopptr = &sops[i];
			if (sopptr->sem_num >= k->sem_nsems) {
				eval = EFBIG;
				goto out;
			}
			semptr = &k->sem_base[sopptr->sem_num];
			if (sopptr->sem_op < 0) {
				if (semptr->semval + sopptr->sem_op < 0) {
					break;
				}
				semptr->semval += sopptr->sem_op;
				if (semptr->semval == 0 && semptr->semzcnt > 0) {
					do_wakeup = 1;
				}
				if (sopptr->sem_flg & SEM_UNDO) {
					do_undos = 1;
				}
			} else if (sopptr->sem_op == 0) {
				if (semptr->semval > 0) {
					break;
				}
			} else {
				if (semptr->semncnt > 0) {
					do_wakeup = 1;
				}
				semptr->semval += sopptr->sem_op;
				if (sopptr->sem_flg & SEM_UNDO) {
					do_undos = 1;
				}
			}
		}
		if (i >= nsops) {
			goto done;
		}
		for (j = 0; j < i; j++) {
			k->sem_base[sops[j].sem_num].semval -= sops[j].sem_op;
		}
		if (sopptr->sem_flg & IPC_NOWAIT) {
			eval = EAGAIN;
			goto out;
		}
		if (sopptr->sem_op == 0) {
			semptr->semzcnt++;
		} else {
			semptr->semncnt++;
		}
		eval = msleep(k, S->mtx, (PZERO - 4) | PCATCH, "semwait", NULL);
		if (eval != 0) {
			eval = EINTR;
		}
		/* 睡眠期间信号量池可能被扩容搬走：重新取 sem_base 并确认信号量组还在 */
		semptr = NULL;
		if ((k->sem_perm.mode & SEM_ALLOC) == 0 || k->sem_perm._seq != IPCID_TO_SEQ(uap->semid) ||
		    sopptr->sem_num >= k->sem_nsems) {
			if (eval != EINTR) {
				eval = EIDRM;
			}
			goto out;
		}
		semptr = &k->sem_base[sopptr->sem_num];
		if (sopptr->sem_op == 0) {
			semptr->semzcnt--;
		} else {
			semptr->semncnt--;
		}
		if (eval != 0) {
			goto out;
		}
	}

done:
	if (do_undos) {
		for (i = 0; i < nsops; i++) {
			int adjval;
			if ((sops[i].sem_flg & SEM_UNDO) == 0) {
				continue;
			}
			adjval = sops[i].sem_op;
			if (adjval == 0) {
				continue;
			}
			eval = semundo_adjust(p, &supidx, semid, sops[i].sem_num, -adjval);
			if (eval == 0) {
				continue;
			}
			/* undo 空间不够：按相反顺序撤回已记的 undo，再撤回信号量增减 */
			for (j = i - 1; j >= 0; j--) {
				if ((sops[j].sem_flg & SEM_UNDO) == 0) {
					continue;
				}
				adjval = sops[j].sem_op;
				if (adjval == 0) {
					continue;
				}
				if (semundo_adjust(p, &supidx, semid, sops[j].sem_num, adjval) != 0) {
					panic("semop - can't undo undos");
				}
			}
			for (j = 0; j < nsops; j++) {
				k->sem_base[sops[j].sem_num].semval -= sops[j].sem_op;
			}
			goto out;
		}
	}
	for (i = 0; i < nsops; i++) {
		k->sem_base[sops[i].sem_num].sempid = proc_pid(p);
	}
	k->sem_otime = sysv_time();
	if (do_wakeup) {
		wakeup(k);
	}
	*retval = 0;
	eval = 0;
out:
	SEM_UNLOCK();
	return eval;
}

struct semsys_args {
	uint32_t which;
	char which_pad[4];
	int a2;                 /* 其后各参数与 semctl/semget/semop 的参数槽一一对应 */
};

int refract_semsys(proc_t p, struct semsys_args *uap, int32_t *retval)
{
	void *args = &uap->a2;
	if (uap->which == 0) {
		return refract_semctl(p, args, retval);
	}
	if (uap->which == 1) {
		return refract_semget(p, args, retval);
	}
	if (uap->which == 2) {
		return refract_semop(p, args, retval);
	}
	return EINVAL;
}

/* xnu semexit：proc_exit 里调用，按本进程的 undo 记录回滚信号量 */
void refract_sem_exit(proc_t p)
{
	struct sem_undo *suptr = NULL;
	int suidx;
	int *supidx;

	SEM_LOCK();
	if (S->sem_pool == NULL) {
		goto unlock;
	}
	for (supidx = &S->semu_list_idx; (suidx = *supidx) != -1; supidx = &suptr->un_next_idx) {
		suptr = SEMU(suidx);
		if (suptr->un_proc == p) {
			break;
		}
	}
	if (suidx == -1) {
		goto unlock;
	}
	while (suptr->un_cnt > 0 && suptr->un_ent != NULL) {   /* xnu：un_cnt > 0 时逐项处理直到链空 */
		struct undo *sueptr = suptr->un_ent;
		int semid = sueptr->une_id;
		int semnum = sueptr->une_num;
		int adjval = sueptr->une_adjval;
		struct semid_kernel *k = sema_get_by_id(semid);
		struct sem *sp;
		if ((k->sem_perm.mode & SEM_ALLOC) == 0) {
			panic("semexit - semid not allocated");
		}
		if (semnum >= k->sem_nsems) {
			panic("semexit - semnum out of range");
		}
		sp = &k->sem_base[semnum];
		if (adjval < 0 && sp->semval < -adjval) {
			sp->semval = 0;
		} else {
			sp->semval += adjval;
		}
		wakeup(k);
		suptr->un_cnt--;
		suptr->un_ent = sueptr->une_next;
		kfree_data(sueptr, sizeof(*sueptr));
	}
	suptr->un_proc = NULL;
	*supidx = suptr->un_next_idx;
unlock:
	SEM_UNLOCK();
}

/* ---- sysctl：kern.sysv.sem{mni,mns,mnu,msl,ume}（只在还没分配过任何东西时可写）与 kern.sysv.ipcs.sem ---- */

static int sysctl_seminfo(struct sysctl_oid *oidp, void *arg1, int arg2, struct sysctl_req *req)
{
	int error;
	(void)oidp;
	(void)arg2;
	error = SYSCTL_OUT(req, arg1, sizeof(int));
	if (error || req->newptr == 0) {
		return error;
	}
	SEM_LOCK();
	if (S->sem_pool == NULL && S->semas == NULL && S->semu == NULL && S->semu_list_idx == -1) {
		error = SYSCTL_IN(req, arg1, sizeof(int));
	} else {
		error = EINVAL;
	}
	SEM_UNLOCK();
	return error;
}

static int IPCS_sem_sysctl(struct sysctl_oid *oidp, void *arg1, int arg2, struct sysctl_req *req)
{
	int error, cursor;
	struct user_IPCS_command ipcs;
	struct user64_semid_ds ds;
	(void)oidp;
	(void)arg1;
	(void)arg2;

	bzero(&ipcs, sizeof(ipcs));
	if ((error = SYSCTL_IN(req, &ipcs, sizeof(ipcs))) != 0) {
		return error;
	}
	if (ipcs.ipcs_magic != IPCS_MAGIC) {
		return EINVAL;
	}
	SEM_LOCK();
	if (ipcs.ipcs_op == IPCS_SEM_CONF) {
		if (ipcs.ipcs_datalen != sizeof(struct seminfo)) {
			error = ERANGE;
		} else if (ipcs.ipcs_cursor != 0) {
			error = EINVAL;
		} else {
			error = copyout(&S->info, ipcs.ipcs_data, ipcs.ipcs_datalen);
		}
	} else if (ipcs.ipcs_op == IPCS_SEM_ITER) {
		cursor = ipcs.ipcs_cursor;
		if (cursor < 0 || cursor >= S->info.semmni) {
			error = ERANGE;
			goto out;
		}
		if (ipcs.ipcs_datalen != (int)sizeof(ds)) {
			error = EINVAL;
			goto out;
		}
		for (; cursor < S->info.semmni; cursor++) {
			if (sema_get_by_id(cursor)->sem_perm.mode & SEM_ALLOC) {
				break;
			}
		}
		if (cursor == S->info.semmni) {
			error = ENOENT;
			goto out;
		}
		semid_ds_kernelto64(sema_get_by_id(cursor), &ds);
		error = copyout(&ds, ipcs.ipcs_data, ipcs.ipcs_datalen);
		if (!error) {
			ipcs.ipcs_cursor = cursor + 1;
			error = SYSCTL_OUT(req, &ipcs, sizeof(ipcs));
		}
	} else {
		error = EINVAL;
	}
out:
	SEM_UNLOCK();
	return error;
}

void refract_sem_startup(void)
{
	struct sysctl_oid_list *sysv = refract_sysv_children();
	uint32_t rw = CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_LOCKED;

	S = kalloc_data(sizeof(*S), Z_WAITOK | Z_ZERO | Z_NOFAIL);
	S->mtx = lck_mtx_alloc_init(lck_grp_alloc_init("sysv_sem_subsys_lock", NULL), NULL);
	S->limit = (struct seminfo){ SEMMAP, SEMMNI, SEMMNS, SEMMNU, SEMMSL, SEMOPM, SEMUME, SEMUSZ, SEMVMX, SEMAEM };
	S->info = (struct seminfo){ SEMMAP, 0, 0, 0, SEMMSL, SEMOPM, SEMUME, SEMUSZ, SEMVMX, SEMAEM };
	S->semu_list_idx = -1;
	refract_sysv_add_oid(&S->oid[OID_SEMMNI], sysv, "semmni", rw, &S->limit.semmni, sysctl_seminfo, "I", "semmni");
	refract_sysv_add_oid(&S->oid[OID_SEMMNS], sysv, "semmns", rw, &S->limit.semmns, sysctl_seminfo, "I", "semmns");
	refract_sysv_add_oid(&S->oid[OID_SEMMNU], sysv, "semmnu", rw, &S->limit.semmnu, sysctl_seminfo, "I", "semmnu");
	refract_sysv_add_oid(&S->oid[OID_SEMMSL], sysv, "semmsl", rw, &S->limit.semmsl, sysctl_seminfo, "I", "semmsl");
	refract_sysv_add_oid(&S->oid[OID_SEMUME], sysv, "semume", rw, &S->limit.semume, sysctl_seminfo, "I", "semume");
	refract_sysv_add_oid(&S->oid[OID_IPCS_SEM], refract_sysv_ipcs_children(), "sem",
	    CTLFLAG_RW | CTLFLAG_ANYBODY | CTLFLAG_LOCKED, NULL, IPCS_sem_sysctl,
	    "S,IPCS_sem_command", "ipcs sem command interface");
}
