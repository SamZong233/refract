// APFS 挂载末尾"识别根卷组的 Data"：照 macOS 12.6（21G115）apfs handle_mount 0xfffffe000a4115f8–0x41174c 移植。
// 跳板见 apfs_volume_group_data.S，打补丁与地址核对见 apfs_volume_group_data.py。
// 偏移都是 J81 19H422 的（与 mac 不同的已标出），每项在 .py 里用原指令核对。
#include <stdint.h>

struct mount;
struct vnode;

extern uint64_t vfs_flags(struct mount *mp);
extern void vfs_setflags(struct mount *mp, uint64_t flags);
extern char *vfs_statfs(struct mount *mp);           // struct vfsstatfs *（mount+0x84）
extern void *vfs_fsprivate(struct mount *mp);
extern struct vnode *vfs_rootvnode(void);             // 带 iocount，用完 vnode_put
extern struct mount *vnode_mount(struct vnode *vp);
extern int vnode_put(struct vnode *vp);
extern int uuid_is_null(const void *uu);
extern int uuid_compare(const void *a, const void *b);
extern void lck_mtx_lock(void *lck);
extern void lck_mtx_unlock(void *lck);
extern int strcmp(const char *a, const char *b);
extern void vfs_setmntsystem(struct mount *mp);       // MNTK_SYSTEM 0x40
extern void vfs_setmntsystemdata(struct mount *mp);   // MNTK_SYSTEMDATA 0x8000000
extern void vfs_setmntswap(struct mount *mp);         // MNTK_SYSTEM | MNTK_SWAP_MOUNT

#define AT(p, off, T) (*(T *)((char *)(p) + (off)))

// apfs 的 fs（vfs_fsprivate）
#define FS_SB           0xc0     // 内存中的卷超级块 apfs_superblock_t *
#define FS_FLAGS        0x120    // u64 状态位；bit26 = 卷组互联（J81 读者 0x...672fb5c / 0x...67674f4）
#define FS_PARENT       0x138    // 非空时不是普通卷挂载（mac 与 J81 的 Data 卷组判断都先要求它为空）
#define FS_MP           0x240    // handle_mount 开头 str x21, [x20, #0x240]
#define FS_LOCK         0x19e0   // 护 FS_FLAGS 的锁（mac 0x1d60）
#define FS_NOFIRMLINKS  0x1c1c   // u8，挂载选项"mount no firmlinks"（mac 0x1fac）
#define FS_VG_LINKED    (1ull << 26)

// apfs_superblock_t（磁盘格式，两边相同）
#define SB_FEATURES     0x28
#define SB_ROLE         0x3c4
#define SB_VGID         0x3f0
#define FEAT_VOLGRP_SYSTEM_INO_SPACE 0x10

// struct vfsstatfs
#define ST_FSTYPENAME   0x50
#define ST_MNTONNAME    0x60
#define ST_MNTFROMNAME  0x460    // f_mntfromname，紧跟 f_mntonname[MAXPATHLEN]
#define MAXPATHLEN      1024

#define ROLE_SYSTEM 0x1
#define ROLE_VM     0x8
#define ROLE_DATA   0x40
#define ROLE_XART   0x100

#define MNT_NOEXEC      0x4
#define MNT_ROOTFS      0x4000
#define MNT_DONTBROWSE  0x100000
#define MNT_NOATIME     0x10000000

// 挂载来源去掉快照前缀（"快照名@/dev/disk0s1s1" 取 @ 之后），再去掉 "/dev/" 前缀，
// 这样 "disk1s2" 与 "/dev/disk1s1" 两种写法能直接比较
static const char *mnt_dev(const char *from)
{
    const char *dev = from;
    for (int i = 0; i < MAXPATHLEN && from[i]; i++)
        if (from[i] == '@')
            dev = from + i + 1;
    if (dev[0] == '/' && dev[1] == 'd' && dev[2] == 'e' && dev[3] == 'v' && dev[4] == '/')
        dev += 5;
    return dev;
}

// APFS 卷设备 "diskNs…sK" 去掉最后一段 "sK" 就是容器设备；返回容器设备名长度，不是这种形式返回 0
static int container_len(const char *dev)
{
    int n = 0, k;
    while (n < MAXPATHLEN && dev[n])
        n++;
    if (n >= MAXPATHLEN)
        return 0;
    k = n;
    while (k > 0 && dev[k - 1] >= '0' && dev[k - 1] <= '9')
        k--;
    if (k == n || k < 2 || dev[k - 1] != 's' || dev[k - 2] < '0' || dev[k - 2] > '9')
        return 0;
    return k - 1;
}

// 卷组 UUID 写在卷超级块里，外接镜像可以照抄；再要求 Data 与根卷在同一个 APFS 容器（设备名同前缀）。
// 故意"认不出就放行"（fail-open）：两边任何一个来源认不出（不是 [/dev/]disk…s…）都没法判断，
// 保持移植前的行为照常关联。这里拒绝的代价是 Data 不关联 → firmlink 全部失效 → 无法登录，
// 比放过一个照抄卷组 UUID 的外接镜像严重得多；只有两边都认得出且容器不同时才拒绝。
static int same_container(const char *st, const char *rst)
{
    const char *a = mnt_dev(st + ST_MNTFROMNAME), *b = mnt_dev(rst + ST_MNTFROMNAME);
    int la = container_len(a), lb = container_len(b);
    if (!la || !lb)
        return 1;
    if (la != lb)
        return 0;
    for (int i = 0; i < la; i++)
        if (a[i] != b[i])
            return 0;
    return 1;
}

static void link_fs(char *fs)
{
    void *lck = fs + FS_LOCK;
    lck_mtx_lock(lck);
    AT(fs, FS_FLAGS, uint64_t) |= FS_VG_LINKED;
    lck_mtx_unlock(lck);
}

// 在 nx_volume_group_update 成功之后调用（与 mac 同位置）；不改变挂载结果。
void refract_vg_data(char *fs)
{
    struct mount *mp = AT(fs, FS_MP, struct mount *);
    char *sb = AT(fs, FS_SB, char *);
    uint16_t role = AT(sb, SB_ROLE, uint16_t);
    char *st = vfs_statfs(mp);

    // mac 用 [sp+0x9f]：本卷是 Data、有卷组 UUID、卷组里查得到（0x...40eec4）。
    // J81 那段查找的结果只留在寄存器里，这里改成等价条件：Data + 有卷组 UUID，
    // 下面再要求根卷是同一卷组的 System，覆盖"卷组里有 System"这一点。
    if (role == ROLE_DATA && AT(fs, FS_PARENT, void *) == 0 && !uuid_is_null(sb + SB_VGID) &&
        !(vfs_flags(mp) & MNT_ROOTFS)) {
        struct vnode *rvp = vfs_rootvnode();
        if (rvp) {
            struct mount *rmp = vnode_mount(rvp);
            char *rst = vfs_statfs(rmp);
            if (rst && strcmp(rst + ST_FSTYPENAME, "apfs") == 0) {
                char *rfs = vfs_fsprivate(rmp);
                char *rsb = AT(rfs, FS_SB, char *);
                if (AT(rsb, SB_ROLE, uint16_t) == ROLE_SYSTEM && !uuid_is_null(rsb + SB_VGID) &&
                    uuid_compare(sb + SB_VGID, rsb + SB_VGID) == 0 && same_container(st, rst) &&
                    (AT(rsb, SB_FEATURES, uint8_t) & FEAT_VOLGRP_SYSTEM_INO_SPACE)) {
                    link_fs(fs);
                    link_fs(rfs);
                    if ((!AT(rfs, FS_NOFIRMLINKS, uint8_t) && !AT(fs, FS_NOFIRMLINKS, uint8_t)) ||
                        strcmp("/System/Volumes/Data", st + ST_MNTONNAME) == 0)
                        vfs_setmntsystem(mp);
                    vfs_setmntsystemdata(mp);
                }
            }
            vnode_put(rvp);
        }
    }

    if (role == ROLE_XART || role == ROLE_VM) {
        if (role == ROLE_VM && strcmp(st + ST_MNTONNAME, "/System/Volumes/VM") == 0)
            vfs_setmntswap(mp);
        vfs_setflags(mp, MNT_NOEXEC | MNT_DONTBROWSE | MNT_NOATIME);
    }
}
