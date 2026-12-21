// 软件 SecureToken：APFS 解锁记录 selector + AppleKeyStore FileVault verifier selector（打补丁见 kc/securetoken.py）。
//
// iOS 内核两处都在入口拒绝：apfs user client 分发表 0x0d–0x16、0x37 是空项（EINVAL）；AKS 门控把
// 0x4a–0x4e、0x54、0x55 落到 default（e00002c2）。这里补最小实现，协议照 macOS（PlistFile 内置 libaks FV 客户端、
// APFS.framework、mac apfs.kext / AppleKeyStore.kext）：
// - 解锁记录（tag 3）= verifier blob，按 (卷序号, 用户 UUID) 存在 Data 卷 root-only 文件里，不碰卷 keybag；
// - verifier = 盐 + PBKDF2-HMAC-SHA256(口令)，不绑定真卷密钥（Data 卷密钥由 SEP 按 iOS 数据保护管理）。
//   SecureToken 因此只是"能验证口令的记录"：opendirectoryd/sysadminctl/diskutil 看到正常状态，做不了 FileVault。
// - 0x54（ownership）回 e00002e6：PlistFile 判为 "Ownership not supported"，跳过 Apple Silicon 的 LocalPolicy 段。
#include <stddef.h>
#include <stdint.h>

typedef int IOReturn;

struct args {                                    // IOExternalMethodArguments（xnu-8020）
    uint32_t version, selector;
    uint32_t async_wake_port, _p0;
    void *async_reference;
    uint32_t async_reference_count, _p1;
    const uint64_t *scalar_input;                // +0x20
    uint32_t scalar_input_count, _p2;
    const void *struct_input;                    // +0x30
    uint32_t struct_input_size, _p3;
    void *struct_input_descriptor;
    uint64_t *scalar_output;                     // +0x48
    uint32_t scalar_output_count, _p4;
    void *struct_output;                         // +0x58
    uint32_t struct_output_size, _p5;
};
_Static_assert(offsetof(struct args, scalar_input) == 0x20, "args");
_Static_assert(offsetof(struct args, struct_input) == 0x30, "args");
_Static_assert(offsetof(struct args, scalar_output) == 0x48, "args");
_Static_assert(offsetof(struct args, struct_output) == 0x58, "args");
_Static_assert(offsetof(struct args, struct_output_size) == 0x60, "args");

extern int copyin(uint64_t uaddr, void *kaddr, size_t len);
extern void *IOMallocData(size_t size);
extern void IOFreeData(void *p, size_t size);
extern void *IOLockAlloc(void);
extern void IOLockLock(void *lock);
extern void IOLockUnlock(void *lock);
extern int vnode_open(const char *path, int fmode, int cmode, int flags, void **vpp, void *ctx);
extern int vnode_close(void *vp, int flags, void *ctx);
extern int vn_rdwr(int rw, void *vp, void *base, int len, int64_t offset, int segflg, int ioflg,
                   void *cred, int *aresid, void *proc);
extern void *vfs_context_kernel(void);
extern void *vfs_context_ucred(void *ctx);
extern void *vfs_context_proc(void *ctx);
extern uint32_t kauth_getuid(void);
extern void read_random(void *buf, unsigned int n);
extern void SHA256_Init(void *ctx);
extern void SHA256_Update(void *ctx, const void *data, size_t len);
extern void SHA256_Final(uint8_t *digest, void *ctx);
extern void *memcpy(void *d, const void *s, size_t n);
extern void *memset(void *d, int c, size_t n);
extern int memcmp(const void *a, const void *b, size_t n);
extern int printf(const char *fmt, ...);

#define ENOENT 2
#define EIO 5
#define EINVAL 22
#define ENOSPC 28
#define ENOTSUP 45

#define kIOReturnBadArgument   0xe00002c2
#define kIOReturnNotPrivileged 0xe00002c1
#define kIOReturnNoMemory      0xe00002bd
#define kIOReturnUnsupportedMode 0xe00002e6
#define kAKSReturnBadPassword  0xe007c008
#define kAKSInvalidCredentials 0xe00002ce            // OD 验密（0x4b）把它当"口令不对"；0xe007c008 会被当策略错误

// ---------------------------------------------------------------- SHA256 / HMAC / PBKDF2
#define SHA_CTX_BYTES 256                        // libkern SHA256_CTX（ccdigest ctx）不到 0x80 字节，按上限留
typedef struct { uint64_t w[SHA_CTX_BYTES / 8]; } sha_ctx;

struct hmac { sha_ctx inner, outer; };

static void hmac_init(struct hmac *h, const uint8_t *key, size_t len)
{
    uint8_t block[64], digest[32];
    if (len > 64) {
        sha_ctx c;
        SHA256_Init(&c);
        SHA256_Update(&c, key, len);
        SHA256_Final(digest, &c);
        key = digest;
        len = 32;
    }
    for (int pad = 0; pad < 2; pad++) {
        memset(block, pad ? 0x5c : 0x36, 64);
        for (size_t i = 0; i < len; i++)
            block[i] ^= key[i];
        sha_ctx *c = pad ? &h->outer : &h->inner;
        SHA256_Init(c);
        SHA256_Update(c, block, 64);
    }
}

static void hmac_run(const struct hmac *h, const void *a, size_t alen, const void *b, size_t blen, uint8_t out[32])
{
    sha_ctx c = h->inner;
    SHA256_Update(&c, a, alen);
    if (blen)
        SHA256_Update(&c, b, blen);
    SHA256_Final(out, &c);
    c = h->outer;
    SHA256_Update(&c, out, 32);
    SHA256_Final(out, &c);
}

static void pbkdf2(const uint8_t *pw, size_t pwlen, const uint8_t *salt, size_t saltlen, uint32_t iter, uint8_t out[32])
{
    struct hmac h;
    uint8_t u[32];
    static const uint8_t one[4] = {0, 0, 0, 1};
    hmac_init(&h, pw, pwlen);
    hmac_run(&h, salt, saltlen, one, 4, u);
    memcpy(out, u, 32);
    for (uint32_t i = 1; i < iter; i++) {
        hmac_run(&h, u, 32, 0, 0, u);
        for (int j = 0; j < 32; j++)
            out[j] ^= u[j];
    }
}

static int same(const uint8_t *a, const uint8_t *b, size_t n)
{
    uint8_t d = 0;
    for (size_t i = 0; i < n; i++)
        d |= a[i] ^ b[i];
    return d == 0;
}

// ---------------------------------------------------------------- verifier / access token
#define ITERATIONS 10000
struct verifier {
    char magic[4];                               // "RFV1"
    uint32_t version;
    uint8_t uuid[16];
    uint32_t options;
    uint8_t salt[16];
    uint32_t iterations;
    uint8_t hash[32];
};
struct token {
    char magic[4];                               // "RFAT"
    uint32_t version;
    uint8_t host[16];
    uint8_t mac[32];
};

static void make_verifier(struct verifier *v, const uint8_t *uuid, uint32_t options,
                          const uint8_t *pw, size_t pwlen)
{
    memset(v, 0, sizeof(*v));
    memcpy(v->magic, "RFV1", 4);
    v->version = 1;
    memcpy(v->uuid, uuid, 16);
    v->options = options;
    read_random(v->salt, sizeof(v->salt));
    v->iterations = ITERATIONS;
    pbkdf2(pw, pwlen, v->salt, sizeof(v->salt), v->iterations, v->hash);
}

static int parse_verifier(const uint8_t *p, size_t n, struct verifier *v)
{
    if (n != sizeof(*v))
        return 0;
    memcpy(v, p, sizeof(*v));
    return !memcmp(v->magic, "RFV1", 4) && v->version == 1 && v->iterations && v->iterations <= 1000000;
}

static int check_password(const struct verifier *v, const uint8_t *pw, size_t pwlen)
{
    uint8_t hash[32];
    pbkdf2(pw, pwlen, v->salt, sizeof(v->salt), v->iterations, hash);
    return same(hash, v->hash, 32);
}

// ---------------------------------------------------------------- DER
struct span { const uint8_t *p; size_t n; };

static int der_tlv(const uint8_t **cur, const uint8_t *end, uint8_t *tag, struct span *body)
{
    const uint8_t *p = *cur;
    if (end - p < 2)
        return 0;
    *tag = *p++;
    size_t len = *p++;
    if (len & 0x80) {
        int k = len & 0x7f;
        if (k < 1 || k > 3 || end - p < k)
            return 0;
        len = 0;
        while (k--)
            len = (len << 8) | *p++;
    }
    if ((size_t)(end - p) < len)
        return 0;
    body->p = p;
    body->n = len;
    *cur = p + len;
    return 1;
}

// 外层 SEQUENCE 的各元素（都应是 OCTET STRING），返回个数
static int der_fields(const uint8_t *p, size_t n, struct span *f, int max)
{
    const uint8_t *cur = p, *end = p + n;
    uint8_t tag;
    struct span seq;
    if (!der_tlv(&cur, end, &tag, &seq) || tag != 0x30)
        return -1;
    cur = seq.p;
    end = seq.p + seq.n;
    int count = 0;
    while (cur < end && count < max) {
        if (!der_tlv(&cur, end, &tag, &f[count]) || tag != 0x04)
            return -1;
        count++;
    }
    return count;
}

static size_t der_len_size(size_t n) { return n < 0x80 ? 1 : n < 0x100 ? 2 : 3; }

static uint8_t *der_head(uint8_t *o, uint8_t tag, size_t n)
{
    *o++ = tag;
    if (n < 0x80) {
        *o++ = (uint8_t)n;
    } else if (n < 0x100) {
        *o++ = 0x81;
        *o++ = (uint8_t)n;
    } else {
        *o++ = 0x82;
        *o++ = (uint8_t)(n >> 8);
        *o++ = (uint8_t)n;
    }
    return o;
}

// SEQUENCE{ OCTET STRING(data) } 写到 struct 输出
static IOReturn out_octets(struct args *a, const void *data, size_t n)
{
    size_t inner = 1 + der_len_size(n) + n, total = 1 + der_len_size(inner) + inner;
    if (!a->struct_output || a->struct_output_size < total)
        return kIOReturnBadArgument;
    uint8_t *o = der_head(a->struct_output, 0x30, inner);
    o = der_head(o, 0x04, n);
    memcpy(o, data, n);
    a->struct_output_size = (uint32_t)total;
    return 0;
}

// ---------------------------------------------------------------- 解锁记录存储
#define STORE_PATH "/System/Volumes/Data/private/var/db/refract-unlockrecords"
#define STORE_MAGIC 0x52554652u                  // "RFUR"
#define MAX_RECORDS 64
#define RECORD_DATA 0x200                        // APFS 解锁记录上限（Get 输出 8 + 0x200）
#define TAG_UNLOCK 3

struct record {
    uint32_t index;                              // 容器内卷序号（APFS.framework 由 BSD 名算出）
    uint8_t uuid[16];
    uint16_t tag, len;
    uint8_t data[RECORD_DATA];
};
struct store {
    uint32_t magic, count;
    struct record r[MAX_RECORDS];
};

#define FREAD 0x1
#define FWRITE 0x2
#define O_CREAT 0x200
#define O_TRUNC 0x400
#define O_NOFOLLOW 0x100
#define UIO_READ 0
#define UIO_WRITE 1
#define UIO_SYSSPACE 2
#define IO_SYNC 0x4

static void *volatile store_lock;

static void *lock_get(void)
{
    void *lock = store_lock;
    if (lock)
        return lock;
    void *fresh = IOLockAlloc(), *prev;
    uint32_t fail;
    __asm__ volatile("1: ldaxr %0, [%2]\n"
                     "   cbnz %0, 2f\n"
                     "   stlxr %w1, %3, [%2]\n"
                     "   cbnz %w1, 1b\n"
                     "2:"
                     : "=&r"(prev), "=&r"(fail) : "r"(&store_lock), "r"(fresh) : "memory");
    return prev ? prev : fresh;                  // 竞争输了的那把锁不释放（只可能发生一次）
}

static size_t store_bytes(uint32_t count) { return 8 + (size_t)count * sizeof(struct record); }

static int store_load(struct store *s)
{
    void *ctx = vfs_context_kernel(), *vp = 0;
    memset(s, 0, 8);
    int err = vnode_open(STORE_PATH, FREAD | O_NOFOLLOW, 0, 0, &vp, ctx);
    if (err == ENOENT) {
        s->magic = STORE_MAGIC;
        return 0;
    }
    if (err)
        return err;
    int resid = 0;
    err = vn_rdwr(UIO_READ, vp, s, (int)sizeof(*s), 0, UIO_SYSSPACE, 0, vfs_context_ucred(ctx), &resid,
                  vfs_context_proc(ctx));
    vnode_close(vp, FREAD, ctx);
    if (err)
        return err;
    size_t got = sizeof(*s) - (size_t)resid;
    if (got < 8 || s->magic != STORE_MAGIC || s->count > MAX_RECORDS || got < store_bytes(s->count)) {
        printf("refract-securetoken: %s 损坏（%u 字节），不覆盖\n", STORE_PATH, (unsigned)got);
        return EIO;
    }
    return 0;
}

static int store_save(const struct store *s)
{
    void *ctx = vfs_context_kernel(), *vp = 0;
    int err = vnode_open(STORE_PATH, FWRITE | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600, 0, &vp, ctx);
    if (err)
        return err;
    int resid = 0;
    err = vn_rdwr(UIO_WRITE, vp, (void *)s, (int)store_bytes(s->count), 0, UIO_SYSSPACE, IO_SYNC,
                  vfs_context_ucred(ctx), &resid, vfs_context_proc(ctx));
    int cerr = vnode_close(vp, FWRITE, ctx);
    if (!err && resid)
        err = EIO;
    return err ? err : cerr;
}

static struct record *store_find(struct store *s, uint32_t index, const uint8_t *uuid, uint16_t tag)
{
    for (uint32_t i = 0; i < s->count; i++)
        if (s->r[i].index == index && s->r[i].tag == tag && !memcmp(s->r[i].uuid, uuid, 16))
            return &s->r[i];
    return 0;
}

static struct store *store_alloc(void) { return IOMallocData(sizeof(struct store)); }
static void store_free(struct store *s) { IOFreeData(s, sizeof(struct store)); }

// 读-改-写一条 tag 3 记录（data 为空表示删除）
static int store_put(uint32_t index, const uint8_t *uuid, const uint8_t *data, size_t len)
{
    struct store *s = store_alloc();
    if (!s)
        return ENOSPC;
    void *lock = lock_get();
    IOLockLock(lock);
    int err = store_load(s);
    if (!err) {
        struct record *r = store_find(s, index, uuid, TAG_UNLOCK);
        if (!data) {
            if (!r) {
                err = ENOENT;
            } else {
                uint32_t at = (uint32_t)(r - s->r);
                for (uint32_t i = at + 1; i < s->count; i++)
                    s->r[i - 1] = s->r[i];
                s->count--;
            }
        } else {
            if (!r) {
                if (s->count >= MAX_RECORDS) {
                    err = ENOSPC;
                } else {
                    r = &s->r[s->count++];
                    memset(r, 0, sizeof(*r));
                    r->index = index;
                    memcpy(r->uuid, uuid, 16);
                    r->tag = TAG_UNLOCK;
                }
            }
            if (r) {
                memset(r->data, 0, sizeof(r->data));
                memcpy(r->data, data, len);
                r->len = (uint16_t)len;
            }
        }
        if (!err)
            err = store_save(s);
    }
    IOLockUnlock(lock);
    store_free(s);
    if (err)
        printf("refract-securetoken: 写解锁记录失败 %d\n", err);
    return err;
}

static int store_read(struct store *s)
{
    void *lock = lock_get();
    IOLockLock(lock);
    int err = store_load(s);
    IOLockUnlock(lock);
    return err;
}

// ---------------------------------------------------------------- APFS user client selector
// 分发表项签名：IOReturn fn(OSObject *target, void *reference, IOExternalMethodArguments *args)
#define IN(a, off, T) (*(const T *)((const uint8_t *)(a)->struct_input + (off)))

// 0x0d/0x0e/0x37 只给 root：记录里是盐 + PBKDF2 verifier，任何能开 APFS user client 的进程都能拿去离线猜口令
// 拒绝时返回标准 IOReturn kIOReturnNotPrivileged，不用 errno（EPERM=1 在 IOKit 调用方看来不是合法错误码）
IOReturn refract_apfs_record_count(void *target, void *ref, struct args *a)        // 0x37  4 / 8
{
    if (kauth_getuid() != 0)
        return kIOReturnNotPrivileged;
    struct store *s = store_alloc();
    if (!s)
        return ENOSPC;
    int err = store_read(s);
    uint64_t n = 0;
    if (!err)
        for (uint32_t i = 0; i < s->count; i++)
            n += s->r[i].index == IN(a, 0, uint32_t) && s->r[i].tag == TAG_UNLOCK;
    store_free(s);
    if (err)
        return err;
    *(uint64_t *)a->struct_output = n;
    return 0;
}

IOReturn refract_apfs_record_list(void *target, void *ref, struct args *a)         // 0x0e  8 / 可变
{
    if (kauth_getuid() != 0)
        return kIOReturnNotPrivileged;
    uint32_t index = IN(a, 0, uint32_t), want = IN(a, 4, uint32_t);
    if (!a->struct_output || a->struct_output_size < 8)
        return EINVAL;
    uint32_t room = (a->struct_output_size - 8) / 16;
    struct store *s = store_alloc();
    if (!s)
        return ENOSPC;
    int err = store_read(s);
    uint64_t n = 0;
    uint8_t *out = (uint8_t *)a->struct_output + 8;
    if (!err)
        for (uint32_t i = 0; i < s->count && n < want && n < room; i++)
            if (s->r[i].index == index && s->r[i].tag == TAG_UNLOCK)
                memcpy(out + 16 * n++, s->r[i].uuid, 16);
    store_free(s);
    if (err)
        return err;
    *(uint64_t *)a->struct_output = n;
    a->struct_output_size = (uint32_t)(8 + 16 * n);
    return 0;
}

IOReturn refract_apfs_record_get(void *target, void *ref, struct args *a)          // 0x0d  0x18 / 可变
{
    if (kauth_getuid() != 0)
        return kIOReturnNotPrivileged;
    uint32_t index = IN(a, 0, uint32_t);
    const uint8_t *uuid = (const uint8_t *)a->struct_input + 4;
    if (IN(a, 0x14, uint16_t) != TAG_UNLOCK)     // tag 4（口令提示）不存
        return ENOENT;
    struct store *s = store_alloc();
    if (!s)
        return ENOSPC;
    int err = store_read(s);
    if (!err) {
        struct record *r = store_find(s, index, uuid, TAG_UNLOCK);
        if (!r)
            err = ENOENT;
        else if (!a->struct_output || a->struct_output_size < 8u + r->len)
            err = EINVAL;
        else {
            *(uint64_t *)a->struct_output = r->len;
            memcpy((uint8_t *)a->struct_output + 8, r->data, r->len);
            a->struct_output_size = 8 + r->len;
        }
    }
    store_free(s);
    return err;
}

static IOReturn put_from_user(uint32_t index, const uint8_t *uuid, uint64_t ptr, uint64_t len)
{
    static const uint8_t zero[16];
    if (kauth_getuid() != 0)                     // 写入类选择子同样返回 IOReturn，不用 errno（R-13）
        return kIOReturnNotPrivileged;
    if (!len || len > RECORD_DATA || !memcmp(uuid, zero, 16))
        return EINVAL;
    uint8_t buf[RECORD_DATA];
    if (copyin(ptr, buf, (size_t)len))
        return EINVAL;
    return store_put(index, uuid, buf, (size_t)len);
}

IOReturn refract_apfs_record_add(void *target, void *ref, struct args *a)          // 0x10  0x48 / 0
{
    uint32_t op = IN(a, 4, uint32_t);
    if (op != 1 && op != 5)
        return ENOTSUP;
    return put_from_user(IN(a, 0, uint32_t), (const uint8_t *)a->struct_input + 8,
                         IN(a, 0x18, uint64_t), IN(a, 0x20, uint64_t));
}

IOReturn refract_apfs_record_remove(void *target, void *ref, struct args *a)       // 0x11  0x18 / 0
{
    if (kauth_getuid() != 0)
        return kIOReturnNotPrivileged;
    if (IN(a, 0x14, uint16_t) != TAG_UNLOCK)
        return ENOENT;
    return store_put(IN(a, 0, uint32_t), (const uint8_t *)a->struct_input + 4, 0, 0);
}

IOReturn refract_apfs_bind_kek(void *target, void *ref, struct args *a)            // 0x16  0x40 / 0
{
    return put_from_user(IN(a, 0, uint32_t), (const uint8_t *)a->struct_input + 4,
                         IN(a, 0x18, uint64_t), IN(a, 0x20, uint64_t));
}

IOReturn refract_apfs_vek_state(void *target, void *ref, struct args *a)           // 0x13  4 / 2
{
    uint8_t *out = a->struct_output;
    out[0] = 0;                                  // VEKUserProtected：没有 FileVault
    out[1] = 1;                                  // VEKSystemProtected：卷已加密（iOS 数据保护）
    return 0;
}

IOReturn refract_apfs_user_protection(void *target, void *ref, struct args *a)     // 0x14  0x30 / 0
{
    return kauth_getuid() == 0 ? 0 : kIOReturnNotPrivileged;
}

IOReturn refract_apfs_crypto_progress(void *target, void *ref, struct args *a)     // 0x12  8 / 可变
{
    if (a->struct_output && a->struct_output_size) {
        uint32_t n = a->struct_output_size < 0x20 ? a->struct_output_size : 0x20;
        memset(a->struct_output, 0, n);
        a->struct_output_size = n;
    }
    return 0;
}

// ---------------------------------------------------------------- AppleKeyStore FileVault selector
#define MAX_DER 0x2000

static IOReturn copy_der(struct args *a, unsigned ptr_at, uint8_t **buf, size_t *len)
{
    if (a->scalar_input_count < ptr_at + 2)
        return kIOReturnBadArgument;
    uint64_t ptr = a->scalar_input[ptr_at], n = a->scalar_input[ptr_at + 1];
    if (!n || n > MAX_DER)
        return kIOReturnBadArgument;
    *buf = IOMallocData((size_t)n);
    if (!*buf)
        return kIOReturnNoMemory;
    if (copyin(ptr, *buf, (size_t)n)) {
        IOFreeData(*buf, (size_t)n);
        return kIOReturnBadArgument;
    }
    *len = (size_t)n;
    return 0;
}

static uint8_t *der_int_item(uint8_t *o, const char *key, uint32_t value)
{
    size_t klen = 0;
    while (key[klen])
        klen++;
    size_t inner = 2 + klen + 3;                 // UTF8String + INTEGER(1 字节)
    o = der_head(o, 0x30, inner);
    o = der_head(o, 0x0c, klen);
    memcpy(o, key, klen);
    o += klen;
    *o++ = 0x02;
    *o++ = 1;
    *o++ = (uint8_t)value;
    return o;
}

static uint8_t *der_oct_item(uint8_t *o, const char *key, const uint8_t *val, size_t vlen)
{
    size_t klen = 0;
    while (key[klen])
        klen++;
    o = der_head(o, 0x30, 2 + klen + 2 + vlen);
    o = der_head(o, 0x0c, klen);
    memcpy(o, key, klen);
    o += klen;
    o = der_head(o, 0x04, vlen);
    memcpy(o, val, vlen);
    return o + vlen;
}

// 0x55：OD 的 verifier 状态解析要求顶层 SET{SEQ{UTF8 键, 值}...}，且必须有 id(OCTET ≤16)、sr(OCTET ≤8)；
// authd 走 other 域，读 sfao/sbo。计数全 0 = 未锁定、无退避。
static IOReturn blob_state(struct args *a)
{
    struct span f[2];
    struct verifier v;
    int nf = der_fields(a->struct_input, a->struct_input_size, f, 2);
    if (!(nf == 2 && parse_verifier(f[1].p, f[1].n, &v)))
        return kIOReturnBadArgument;
    static const uint8_t zero8[8];
    uint8_t body[200], *o = body;
    o = der_int_item(o, "kt", 2);
    o = der_oct_item(o, "kid", v.uuid, 16);
    o = der_oct_item(o, "id", v.uuid, 16);
    o = der_int_item(o, "f", 0);
    o = der_int_item(o, "kv", 1);
    o = der_int_item(o, "sfa", 0);
    o = der_int_item(o, "sfao", 0);
    o = der_int_item(o, "mua", 0);
    o = der_int_item(o, "sb", 0);
    o = der_int_item(o, "sbo", 0);
    o = der_oct_item(o, "sr", zero8, 8);
    size_t n = (size_t)(o - body), total = 1 + der_len_size(n) + n;
    if (!a->struct_output || a->struct_output_size < total)
        return kIOReturnBadArgument;
    uint8_t *out = der_head(a->struct_output, 0x31, n);
    memcpy(out, body, n);
    a->struct_output_size = (uint32_t)total;
    return 0;
}

static void make_token(struct token *t, const uint8_t *host, const struct verifier *v, const uint8_t *pw, size_t pwlen)
{
    struct hmac h;
    memset(t, 0, sizeof(*t));
    memcpy(t->magic, "RFAT", 4);
    t->version = 1;
    memcpy(t->host, host, 16);
    hmac_init(&h, pw, pwlen);
    hmac_run(&h, host, 16, v->salt, sizeof(v->salt), t->mac);
}

static IOReturn fv_command(uint32_t sel, struct args *a)
{
    uint8_t *der = 0;
    size_t len = 0;
    struct span f[5];
    struct verifier v, nv;
    IOReturn ret;

    switch (sel) {
    case 0x4e:                                   // get_size：type 1 = access token，2 = verifier
        if (a->scalar_input_count < 1 || !a->scalar_output || a->scalar_output_count < 1)
            return kIOReturnBadArgument;
        if (a->scalar_input[0] == 1)
            a->scalar_output[0] = sizeof(struct token);
        else if (a->scalar_input[0] == 2)
            a->scalar_output[0] = sizeof(struct verifier);
        else
            return kIOReturnBadArgument;
        a->scalar_output_count = 1;
        return 0;
    case 0x54:                                   // set_protection（ownership）：不支持
        return kIOReturnUnsupportedMode;
    case 0x55:
        return blob_state(a);
    }

    ret = copy_der(a, sel == 0x4c ? 1 : 0, &der, &len);
    if (ret)
        return ret;
    int n = der_fields(der, len, f, 5);
    ret = kIOReturnBadArgument;
    switch (sel) {
    case 0x4c:                                   // new_kek（new_verifier）：SEQ{P, 口令, 用户 UUID}
        if (n == 3 && f[2].n == 16) {
            make_verifier(&v, f[2].p, (uint32_t)a->scalar_input[0], f[1].p, f[1].n);
            ret = out_octets(a, &v, sizeof(v));
        }
        break;
    case 0x4a:                                   // new_vek（access token）：SEQ{P, 口令, verifier, 主机 UUID}
        if (n == 4 && f[3].n == 16 && parse_verifier(f[2].p, f[2].n, &v)) {
            if (!check_password(&v, f[1].p, f[1].n)) {
                ret = kAKSReturnBadPassword;
            } else {
                struct token t;
                make_token(&t, f[3].p, &v, f[1].p, f[1].n);
                ret = out_octets(a, &t, sizeof(t));
            }
        }
        break;
    case 0x4b:                                   // unwrap_vek（验证）：SEQ{P, 口令, verifier, token, acm}
        {
            int pv = n >= 3 && parse_verifier(f[2].p, f[2].n, &v);
            int pw = pv && check_password(&v, f[1].p, f[1].n);
            if (pv) {
                if (!pw) {
                    ret = kAKSInvalidCredentials;   // 不记口令长度/字符类别：内核日志任何人可读，会缩小猜测空间
                } else {                         // 输出 SEQ{key}，验证流程不解析：给空 OCTET STRING
                    if (out_octets(a, v.hash, 0) && a->struct_output)
                        a->struct_output_size = 0;
                    ret = 0;
                }
            }
        }
        break;
    case 0x4d:                                   // rewrap_kek：SEQ{P, 旧口令, 旧 verifier, 新 UUID, 新口令}
        if (n == 5 && f[3].n == 16 && parse_verifier(f[2].p, f[2].n, &v)) {
            if (!check_password(&v, f[1].p, f[1].n)) {
                ret = kAKSReturnBadPassword;
            } else {
                make_verifier(&nv, f[3].p, v.options, f[4].p, f[4].n);
                ret = out_octets(a, &nv, sizeof(nv));
            }
        }
        break;
    }
    IOFreeData(der, len);
    if (ret && ret != kAKSReturnBadPassword && ret != kAKSInvalidCredentials)
        printf("refract-securetoken: AKS sel %#x 失败 %#x（字段 %d）\n", sel, ret, n);
    return ret;
}

// AppleKeyStoreUserClient::externalMethod(this, selector, args, ...) 入口跳板转来（只转 FV selector）
IOReturn refract_aks_fv(void *client, uint32_t sel, struct args *a)
{
    if (kauth_getuid() != 0)
        return kIOReturnNotPrivileged;
    return fv_command(sel, a);
}
