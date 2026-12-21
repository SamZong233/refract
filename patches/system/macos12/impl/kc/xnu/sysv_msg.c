/*
 * SysV 消息队列（系统调用 252 msgsys、258 msgctl、259 msgget、260 msgsnd、261 msgrcv、418 msgsnd_nocancel、
 * 419 msgrcv_nocancel）：iOS 内核没编 SYSV_MSG，这几项是 nosys。按 xnu-8020 bsd/kern/sysv_msg.c 实现：
 * 固定大小的消息池（MSGSSZ 字节一段 × MSGSEG 段）、MSGTQL 个消息头、MSGMNI 个队列，取值同 macOS 默认；
 * 发送/接收在资源不足或无消息时可中断睡眠（PCATCH），IPC_NOWAIT 返回 EAGAIN/ENOMSG，MSG_NOERROR 截断，
 * msgtyp 的 0/正/负三种选取，msgctl 的 IPC_STAT/IPC_SET/IPC_RMID，以及 kern.sysv.ipcs.msg。
 * 与 xnu 的差异：无 MAC 钩子与审计参数；只有 64 位用户结构；池在启动时一次分配（xnu 首次使用时分配，
 * 大小相同）；IPC_STAT 在锁内取快照再拷出（xnu 解锁后直接读队列结构）；IPC_SET 抬高 msg_qbytes 的
 * suser 检查不记 p_acflag 的 ASU 标志。
 * 状态块挂在 refract_sysv->msg 下，启动钩子里分配（本文件没有可写全局）。
 */
#include "sysv_ipc.h"

#define MSG_NOERROR 010000
#define MSGSSZ 8
#define MSGSEG 2048
#define MSGMAX (MSGSSZ * MSGSEG)
#define MSGMNB 2048
#define MSGMNI 40
#define MSGTQL 40
#define MSG_LOCKED 01000

struct msg {
	struct msg *msg_next;
	long msg_type;
	unsigned short msg_ts;
	short msg_spot;
};

struct msgmap {
	short next;
};

/* 内核内部的 msqid_ds（xnu user_msqid_ds；MAC label 不要） */
struct msqid_kernel {
	struct ipc_perm msg_perm;
	struct msg *msg_first;
	struct msg *msg_last;
	uint64_t msg_cbytes;
	uint64_t msg_qnum;
	uint64_t msg_qbytes;
	pid_t msg_lspid;
	pid_t msg_lrpid;
	long msg_stime;
	long msg_rtime;
	long msg_ctime;
};

struct user64_msqid_ds {
	struct ipc_perm msg_perm;
	int32_t msg_first;
	int32_t msg_last;
	uint64_t msg_cbytes;
	uint64_t msg_qnum;
	uint64_t msg_qbytes;
	pid_t msg_lspid;
	pid_t msg_lrpid;
	int64_t msg_stime;
	int32_t msg_pad1;
	int64_t msg_rtime;
	int32_t msg_pad2;
	int64_t msg_ctime;
	int32_t msg_pad3;
	int32_t msg_pad4[4];
} __attribute__((__packed__));
_Static_assert(sizeof(struct user64_msqid_ds) == 116, "user64_msqid_ds");

struct msginfo {
	int msgmax, msgmni, msgmnb, msgtql, msgssz, msgseg;
};

struct msg_state {
	lck_mtx_t *mtx;
	struct msginfo info;
	int nfree_msgmaps;
	short free_msgmaps;
	struct msg *free_msghdrs;       /* 也是“等消息头/段”的睡眠通道（取其地址） */
	char *msgpool;
	struct msgmap *msgmaps;
	struct msg *msghdrs;
	struct msqid_kernel *msqids;
	struct sysctl_oid oid_ipcs;
};
#define M (refract_sysv->msg)

#define MSG_LOCK()   lck_mtx_lock(M->mtx)
#define MSG_UNLOCK() lck_mtx_unlock(M->mtx)

static void msqid_ds_kerneltouser64(struct msqid_kernel *in, struct user64_msqid_ds *out)
{
	bzero(out, sizeof(*out));
	out->msg_perm = in->msg_perm;
	out->msg_qnum = in->msg_qnum;
	out->msg_cbytes = in->msg_cbytes;
	out->msg_qbytes = in->msg_qbytes;
	out->msg_lspid = in->msg_lspid;
	out->msg_lrpid = in->msg_lrpid;
	out->msg_stime = in->msg_stime;
	out->msg_rtime = in->msg_rtime;
	out->msg_ctime = in->msg_ctime;
}

static void msg_freehdr(struct msg *msghdr)
{
	while (msghdr->msg_ts > 0) {
		short next;
		if (msghdr->msg_spot < 0 || msghdr->msg_spot >= M->info.msgseg) {
			panic("msghdr->msg_spot out of range");
		}
		next = M->msgmaps[msghdr->msg_spot].next;
		M->msgmaps[msghdr->msg_spot].next = M->free_msgmaps;
		M->free_msgmaps = msghdr->msg_spot;
		M->nfree_msgmaps++;
		msghdr->msg_spot = next;
		if (msghdr->msg_ts >= M->info.msgssz) {
			msghdr->msg_ts -= M->info.msgssz;
		} else {
			msghdr->msg_ts = 0;
		}
	}
	if (msghdr->msg_spot != -1) {
		panic("msghdr->msg_spot != -1");
	}
	msghdr->msg_next = M->free_msghdrs;
	M->free_msghdrs = msghdr;
	wakeup(&M->free_msghdrs);
}

/* ---- 系统调用 ---- */

struct msgctl_args {
	int msqid;
	char msqid_pad[4];
	int cmd;
	char cmd_pad[4];
	user_addr_t buf;
};

int refract_msgctl(proc_t p, struct msgctl_args *uap, int32_t *retval)
{
	int msqid = uap->msqid;
	int cmd = uap->cmd;
	kauth_cred_t cred = kauth_cred_get();
	int eval = 0;
	struct msqid_kernel *q;
	(void)p;

	MSG_LOCK();
	msqid = IPCID_TO_IX(msqid);
	if (msqid < 0 || msqid >= M->info.msgmni) {
		eval = EINVAL;
		goto out;
	}
	q = &M->msqids[msqid];
	if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
		eval = EINVAL;
		goto out;
	}
	if (cmd == IPC_RMID) {
		struct msg *h;
		if ((eval = refract_ipcperm(cred, &q->msg_perm, IPC_M))) {
			goto out;
		}
		h = q->msg_first;
		while (h != NULL) {
			struct msg *t = h;
			q->msg_cbytes -= h->msg_ts;
			q->msg_qnum--;
			h = h->msg_next;
			msg_freehdr(t);
		}
		if (q->msg_cbytes != 0) {
			panic("msg_cbytes is messed up");
		}
		if (q->msg_qnum != 0) {
			panic("msg_qnum is messed up");
		}
		q->msg_qbytes = 0;      /* 标记空闲 */
		wakeup(q);
	} else if (cmd == IPC_SET) {
		struct user64_msqid_ds ds;
		if ((eval = refract_ipcperm(cred, &q->msg_perm, IPC_M))) {
			goto out;
		}
		MSG_UNLOCK();
		if ((eval = copyin(uap->buf, &ds, sizeof(ds))) != 0) {
			return eval;
		}
		MSG_LOCK();
		/* copyin 期间放了锁：队列可能已被删掉、槽位被别人重建（_seq 变了），或属主/权限被改，全部重查 */
		if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
			eval = EINVAL;
			goto out;
		}
		if ((eval = refract_ipcperm(cred, &q->msg_perm, IPC_M))) {
			goto out;
		}
		if (ds.msg_qbytes > q->msg_qbytes && (eval = suser(cred, NULL)) != 0) {
			goto out;
		}
		if (ds.msg_qbytes > (uint64_t)M->info.msgmnb) {
			ds.msg_qbytes = M->info.msgmnb;     /* 静默压到系统上限 */
		}
		if (ds.msg_qbytes == 0) {
			eval = EINVAL;
			goto out;
		}
		q->msg_perm.uid = ds.msg_perm.uid;
		q->msg_perm.gid = ds.msg_perm.gid;
		q->msg_perm.mode = (q->msg_perm.mode & ~0777) | (ds.msg_perm.mode & 0777);
		q->msg_qbytes = ds.msg_qbytes;
		q->msg_ctime = sysv_time();
	} else if (cmd == IPC_STAT) {
		struct user64_msqid_ds ds;
		if ((eval = refract_ipcperm(cred, &q->msg_perm, IPC_R))) {
			goto out;
		}
		msqid_ds_kerneltouser64(q, &ds);
		MSG_UNLOCK();
		eval = copyout(&ds, uap->buf, sizeof(ds));
		MSG_LOCK();
	} else {
		eval = EINVAL;
		goto out;
	}
	if (eval == 0) {
		*retval = 0;
	}
out:
	MSG_UNLOCK();
	return eval;
}

struct msgget_args {
	key_t key;
	char key_pad[4];
	int msgflg;
	char msgflg_pad[4];
};

int refract_msgget(proc_t p, struct msgget_args *uap, int32_t *retval)
{
	int msqid, eval;
	int key = uap->key;
	int msgflg = uap->msgflg;
	kauth_cred_t cred = kauth_cred_get();
	struct msqid_kernel *q = NULL;
	(void)p;

	MSG_LOCK();
	if (key != IPC_PRIVATE) {
		for (msqid = 0; msqid < M->info.msgmni; msqid++) {
			q = &M->msqids[msqid];
			if (q->msg_qbytes != 0 && q->msg_perm._key == key) {
				break;
			}
		}
		if (msqid < M->info.msgmni) {
			if ((msgflg & IPC_CREAT) && (msgflg & IPC_EXCL)) {
				eval = EEXIST;
				goto out;
			}
			if ((eval = refract_ipcperm(cred, &q->msg_perm, msgflg & 0700))) {
				goto out;
			}
			goto found;
		}
	}
	if (key == IPC_PRIVATE || (msgflg & IPC_CREAT)) {
		for (msqid = 0; msqid < M->info.msgmni; msqid++) {
			q = &M->msqids[msqid];
			if (q->msg_qbytes == 0 && (q->msg_perm.mode & MSG_LOCKED) == 0) {
				break;
			}
		}
		if (msqid == M->info.msgmni) {
			eval = ENOSPC;
			goto out;
		}
		q->msg_perm._key = key;
		q->msg_perm.cuid = kauth_cred_getuid(cred);
		q->msg_perm.uid = kauth_cred_getuid(cred);
		q->msg_perm.cgid = kauth_cred_getgid(cred);
		q->msg_perm.gid = kauth_cred_getgid(cred);
		q->msg_perm.mode = (msgflg & 0777);
		q->msg_perm._seq++;
		q->msg_first = NULL;
		q->msg_last = NULL;
		q->msg_cbytes = 0;
		q->msg_qnum = 0;
		q->msg_qbytes = M->info.msgmnb;
		q->msg_lspid = 0;
		q->msg_lrpid = 0;
		q->msg_stime = 0;
		q->msg_rtime = 0;
		q->msg_ctime = sysv_time();
	} else {
		eval = ENOENT;
		goto out;
	}
found:
	*retval = IXSEQ_TO_IPCID(msqid, q->msg_perm);
	eval = 0;
out:
	MSG_UNLOCK();
	return eval;
}

struct msgsnd_args {
	int msqid;
	char msqid_pad[4];
	user_addr_t msgp;
	uint64_t msgsz;
	int msgflg;
	char msgflg_pad[4];
};

int refract_msgsnd_nocancel(proc_t p, struct msgsnd_args *uap, int32_t *retval)
{
	int msqid = uap->msqid;
	user_addr_t user_msgp = uap->msgp;
	size_t msgsz = (size_t)uap->msgsz;
	int msgflg = uap->msgflg;
	int segs_needed, eval;
	struct msqid_kernel *q;
	struct msg *msghdr;
	short next;
	int64_t msgtype;

	MSG_LOCK();
	msqid = IPCID_TO_IX(msqid);
	if (msqid < 0 || msqid >= M->info.msgmni) {
		eval = EINVAL;
		goto out;
	}
	q = &M->msqids[msqid];
	if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
		eval = EINVAL;
		goto out;
	}
	if ((eval = refract_ipcperm(kauth_cred_get(), &q->msg_perm, IPC_W))) {
		goto out;
	}
	segs_needed = (int)((msgsz + M->info.msgssz - 1) / M->info.msgssz);
	for (;;) {
		void *blocking = NULL;
		if (msgsz > q->msg_qbytes) {
			eval = EINVAL;
			goto out;
		}
		if (q->msg_perm.mode & MSG_LOCKED) {
			blocking = q;
		}
		if (msgsz + q->msg_cbytes > q->msg_qbytes) {
			blocking = q;
		}
		if (segs_needed > M->nfree_msgmaps) {
			blocking = &M->free_msghdrs;
		}
		if (M->free_msghdrs == NULL) {
			blocking = &M->free_msghdrs;
		}
		if (blocking == NULL) {
			break;
		}
		{
			int we_own_it;
			if (msgflg & IPC_NOWAIT) {
				eval = EAGAIN;
				goto out;
			}
			if (q->msg_perm.mode & MSG_LOCKED) {
				we_own_it = 0;
			} else {
				q->msg_perm.mode |= MSG_LOCKED;
				we_own_it = 1;
			}
			eval = msleep(blocking, M->mtx, (PZERO - 4) | PCATCH, "msgwait", NULL);
			if (we_own_it) {
				q->msg_perm.mode &= ~MSG_LOCKED;
			}
			if (eval != 0) {
				eval = EINTR;
				goto out;
			}
			/* 睡眠期间队列可能被删后同槽位重建：_seq 不符就当已删除，不能往别人的新队列里写 */
			if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
				eval = EIDRM;
				goto out;
			}
		}
	}
	if (q->msg_perm.mode & MSG_LOCKED) {
		panic("msg_perm.mode & MSG_LOCKED");
	}
	if (segs_needed > M->nfree_msgmaps) {
		panic("segs_needed > nfree_msgmaps");
	}
	if (msgsz + q->msg_cbytes > q->msg_qbytes) {
		panic("msgsz + msg_cbytes > msg_qbytes");
	}
	if (M->free_msghdrs == NULL) {
		panic("no more msghdrs");
	}

	/* 锁住队列，取消息头与所需的段 */
	q->msg_perm.mode |= MSG_LOCKED;
	msghdr = M->free_msghdrs;
	M->free_msghdrs = msghdr->msg_next;
	msghdr->msg_spot = -1;
	msghdr->msg_ts = (unsigned short)msgsz;
	while (segs_needed > 0) {
		if (M->nfree_msgmaps <= 0) {
			panic("not enough msgmaps");
		}
		if (M->free_msgmaps == -1) {
			panic("nil free_msgmaps");
		}
		next = M->free_msgmaps;
		if (next <= -1) {
			panic("next too low #1");
		}
		if (next >= M->info.msgseg) {
			panic("next out of range #1");
		}
		M->free_msgmaps = M->msgmaps[next].next;
		M->nfree_msgmaps--;
		M->msgmaps[next].next = msghdr->msg_spot;
		msghdr->msg_spot = next;
		segs_needed--;
	}

	MSG_UNLOCK();
	eval = copyin(user_msgp, &msgtype, sizeof(msgtype));
	MSG_LOCK();
	msghdr->msg_type = (long)msgtype;
	user_msgp += sizeof(msgtype);
	if (eval != 0) {
		msg_freehdr(msghdr);
		q->msg_perm.mode &= ~MSG_LOCKED;
		wakeup(q);
		goto out;
	}
	if (msghdr->msg_type < 1) {
		msg_freehdr(msghdr);
		q->msg_perm.mode &= ~MSG_LOCKED;
		wakeup(q);
		eval = EINVAL;
		goto out;
	}

	next = msghdr->msg_spot;
	while (msgsz > 0) {
		size_t tlen = msgsz > (size_t)M->info.msgssz ? (size_t)M->info.msgssz : msgsz;
		if (next <= -1) {
			panic("next too low #2");
		}
		if (next >= M->info.msgseg) {
			panic("next out of range #2");
		}
		MSG_UNLOCK();
		eval = copyin(user_msgp, &M->msgpool[next * M->info.msgssz], tlen);
		MSG_LOCK();
		if (eval != 0) {
			msg_freehdr(msghdr);
			q->msg_perm.mode &= ~MSG_LOCKED;
			wakeup(q);
			goto out;
		}
		msgsz -= tlen;
		user_msgp += tlen;
		next = M->msgmaps[next].next;
	}
	if (next != -1) {
		panic("didn't use all the msg segments");
	}
	q->msg_perm.mode &= ~MSG_LOCKED;
	if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {       /* 拷贝期间队列被删了 */
		msg_freehdr(msghdr);
		wakeup(q);
		eval = EIDRM;
		goto out;
	}
	if (q->msg_first == NULL) {
		q->msg_first = msghdr;
		q->msg_last = msghdr;
	} else {
		q->msg_last->msg_next = msghdr;
		q->msg_last = msghdr;
	}
	q->msg_last->msg_next = NULL;
	q->msg_cbytes += msghdr->msg_ts;
	q->msg_qnum++;
	q->msg_lspid = proc_pid(p);
	q->msg_stime = sysv_time();
	wakeup(q);
	*retval = 0;
	eval = 0;
out:
	MSG_UNLOCK();
	return eval;
}

int refract_msgsnd(proc_t p, struct msgsnd_args *uap, int32_t *retval)
{
	sysv_testcancel();
	return refract_msgsnd_nocancel(p, uap, retval);
}

struct msgrcv_args {
	int msqid;
	char msqid_pad[4];
	user_addr_t msgp;
	uint64_t msgsz;
	int64_t msgtyp;
	int msgflg;
	char msgflg_pad[4];
};

/* 返回 ssize_t：sysent 的 sy_return_type 应为 _SYSCALL_RET_SSIZE_T；这里按 64 位写 uu_rval，INT_T 下低 32 位也对 */
int refract_msgrcv_nocancel(proc_t p, struct msgrcv_args *uap, int32_t *retval)
{
	int msqid = uap->msqid;
	user_addr_t user_msgp = uap->msgp;
	size_t msgsz = (size_t)uap->msgsz;
	long msgtyp = (long)uap->msgtyp;
	int msgflg = uap->msgflg;
	size_t len;
	struct msqid_kernel *q;
	struct msg *msghdr;
	int eval;
	short next;
	int64_t msgtype;

	MSG_LOCK();
	msqid = IPCID_TO_IX(msqid);
	if (msqid < 0 || msqid >= M->info.msgmni) {
		eval = EINVAL;
		goto out;
	}
	q = &M->msqids[msqid];
	if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
		eval = EINVAL;
		goto out;
	}
	if ((eval = refract_ipcperm(kauth_cred_get(), &q->msg_perm, IPC_R))) {
		goto out;
	}

	msghdr = NULL;
	while (msghdr == NULL) {
		if (msgtyp == 0) {
			msghdr = q->msg_first;
			if (msghdr != NULL) {
				if (msgsz < msghdr->msg_ts && (msgflg & MSG_NOERROR) == 0) {
					eval = E2BIG;
					goto out;
				}
				if (q->msg_first == q->msg_last) {
					q->msg_first = NULL;
					q->msg_last = NULL;
				} else {
					q->msg_first = msghdr->msg_next;
					if (q->msg_first == NULL) {
						panic("msg_first/last messed up #1");
					}
				}
			}
		} else {
			struct msg *previous = NULL;
			struct msg **prev = &q->msg_first;
			while ((msghdr = *prev) != NULL) {
				/* msgtyp > 0：取该类型的第一条；msgtyp < 0：取类型 <= |msgtyp| 的第一条（同 xnu） */
				if (msgtyp == msghdr->msg_type || msghdr->msg_type <= -msgtyp) {
					if (msgsz < msghdr->msg_ts && (msgflg & MSG_NOERROR) == 0) {
						eval = E2BIG;
						goto out;
					}
					*prev = msghdr->msg_next;
					if (msghdr == q->msg_last) {
						if (previous == NULL) {
							if (prev != &q->msg_first) {
								panic("msg_first/last messed up #2");
							}
							q->msg_first = NULL;
							q->msg_last = NULL;
						} else {
							if (prev == &q->msg_first) {
								panic("msg_first/last messed up #3");
							}
							q->msg_last = previous;
						}
					}
					break;
				}
				previous = msghdr;
				prev = &msghdr->msg_next;
			}
		}
		if (msghdr != NULL) {
			break;
		}
		if (msgflg & IPC_NOWAIT) {
			eval = ENOMSG;
			goto out;
		}
		eval = msleep(q, M->mtx, (PZERO - 4) | PCATCH, "msgwait", NULL);
		if (eval != 0) {
			eval = EINTR;
			goto out;
		}
		if (q->msg_qbytes == 0 || q->msg_perm._seq != IPCID_TO_SEQ(uap->msqid)) {
			eval = EIDRM;
			goto out;
		}
	}

	q->msg_cbytes -= msghdr->msg_ts;
	q->msg_qnum--;
	q->msg_lrpid = proc_pid(p);
	q->msg_rtime = sysv_time();
	if (msgsz > msghdr->msg_ts) {
		msgsz = msghdr->msg_ts;
	}
	msgtype = msghdr->msg_type;
	MSG_UNLOCK();
	eval = copyout(&msgtype, user_msgp, sizeof(msgtype));
	MSG_LOCK();
	user_msgp += sizeof(msgtype);
	if (eval != 0) {
		msg_freehdr(msghdr);
		wakeup(q);
		goto out;
	}
	next = msghdr->msg_spot;
	for (len = 0; len < msgsz; len += M->info.msgssz) {
		size_t tlen = msgsz - len < (size_t)M->info.msgssz ? msgsz - len : (size_t)M->info.msgssz;
		if (next <= -1) {
			panic("next too low #3");
		}
		if (next >= M->info.msgseg) {
			panic("next out of range #3");
		}
		MSG_UNLOCK();
		eval = copyout(&M->msgpool[next * M->info.msgssz], user_msgp, tlen);
		MSG_LOCK();
		if (eval != 0) {
			msg_freehdr(msghdr);
			wakeup(q);
			goto out;
		}
		user_msgp += tlen;
		next = M->msgmaps[next].next;
	}
	msg_freehdr(msghdr);
	wakeup(q);
	*(int64_t *)retval = (int64_t)msgsz;
	eval = 0;
out:
	MSG_UNLOCK();
	return eval;
}

int refract_msgrcv(proc_t p, struct msgrcv_args *uap, int32_t *retval)
{
	sysv_testcancel();
	return refract_msgrcv_nocancel(p, uap, retval);
}

struct msgsys_args {
	uint32_t which;
	char which_pad[4];
	int a2;                 /* 其后各参数与 msgctl/msgget/msgsnd/msgrcv 的参数槽一一对应 */
};

int refract_msgsys(proc_t p, struct msgsys_args *uap, int32_t *retval)
{
	void *args = &uap->a2;
	if (uap->which == 0) {
		return refract_msgctl(p, args, retval);
	}
	if (uap->which == 1) {
		return refract_msgget(p, args, retval);
	}
	if (uap->which == 2) {
		return refract_msgsnd(p, args, retval);
	}
	if (uap->which == 3) {
		return refract_msgrcv(p, args, retval);
	}
	return EINVAL;
}

/* ---- kern.sysv.ipcs.msg ---- */

static int IPCS_msg_sysctl(struct sysctl_oid *oidp, void *arg1, int arg2, struct sysctl_req *req)
{
	int error, cursor;
	struct user_IPCS_command ipcs;
	struct user64_msqid_ds ds;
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
	if (ipcs.ipcs_op == IPCS_MSG_CONF) {
		if (ipcs.ipcs_datalen != sizeof(struct msginfo)) {
			return ERANGE;
		}
		if (ipcs.ipcs_cursor != 0) {
			return EINVAL;
		}
		return copyout(&M->info, ipcs.ipcs_data, ipcs.ipcs_datalen);
	}
	if (ipcs.ipcs_op != IPCS_MSG_ITER) {
		return EINVAL;
	}
	MSG_LOCK();
	cursor = ipcs.ipcs_cursor;
	if (cursor < 0 || cursor >= M->info.msgmni) {
		error = ERANGE;
		goto out;
	}
	if (ipcs.ipcs_datalen != (int)sizeof(ds)) {
		error = EINVAL;
		goto out;
	}
	for (; cursor < M->info.msgmni; cursor++) {
		if (M->msqids[cursor].msg_qbytes != 0) {
			break;
		}
	}
	if (cursor == M->info.msgmni) {
		error = ENOENT;
		goto out;
	}
	msqid_ds_kerneltouser64(&M->msqids[cursor], &ds);
	MSG_UNLOCK();
	error = copyout(&ds, ipcs.ipcs_data, ipcs.ipcs_datalen);
	if (!error) {
		ipcs.ipcs_cursor = cursor + 1;
		error = SYSCTL_OUT(req, &ipcs, sizeof(ipcs));
	}
	return error;
out:
	MSG_UNLOCK();
	return error;
}

/* xnu msginit：一次建好消息池、段链、消息头链、队列表 */
void refract_msg_startup(void)
{
	int i;
	M = kalloc_data(sizeof(*M), Z_WAITOK | Z_ZERO | Z_NOFAIL);
	M->mtx = lck_mtx_alloc_init(lck_grp_alloc_init("sysv_msg_subsys_lock", NULL), NULL);
	M->info = (struct msginfo){ MSGMAX, MSGMNI, MSGMNB, MSGTQL, MSGSSZ, MSGSEG };
	M->msgpool = kalloc_data(M->info.msgmax, Z_WAITOK | Z_NOFAIL);
	M->msgmaps = kalloc_data(sizeof(struct msgmap) * M->info.msgseg, Z_WAITOK | Z_NOFAIL);
	M->msghdrs = kalloc_data(sizeof(struct msg) * M->info.msgtql, Z_WAITOK | Z_ZERO | Z_NOFAIL);
	M->msqids = kalloc_data(sizeof(struct msqid_kernel) * M->info.msgmni, Z_WAITOK | Z_ZERO | Z_NOFAIL);
	for (i = 0; i < M->info.msgseg; i++) {
		if (i > 0) {
			M->msgmaps[i - 1].next = (short)i;
		}
		M->msgmaps[i].next = -1;
	}
	M->free_msgmaps = 0;
	M->nfree_msgmaps = M->info.msgseg;
	for (i = 0; i < M->info.msgtql; i++) {
		M->msghdrs[i].msg_type = 0;
		if (i > 0) {
			M->msghdrs[i - 1].msg_next = &M->msghdrs[i];
		}
		M->msghdrs[i].msg_next = NULL;
	}
	M->free_msghdrs = &M->msghdrs[0];
	/* msqids 清零即 msg_qbytes == 0（空闲）、_seq/mode 为 0 */
	refract_sysv_add_oid(&M->oid_ipcs, refract_sysv_ipcs_children(), "msg",
	    CTLFLAG_RW | CTLFLAG_ANYBODY | CTLFLAG_LOCKED, NULL, IPCS_msg_sysctl,
	    "S,IPCS_msg_command", "ipcs msg command interface");
}
