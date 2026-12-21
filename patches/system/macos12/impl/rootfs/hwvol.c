// refract-hwvol：把 Hardware 卷挂在 /System/Volumes/Hardware，被卸掉（diskarbitrationd 开机后会 umount 一次）就重挂。
// 用法：refract-hwvol <设备> <挂载点>，例如 refract-hwvol /dev/disk1s5 /System/Volumes/Hardware
//
// 事件驱动：kqueue 的 EVFILT_FS 在任何文件系统挂载/卸载（VQ_MOUNT/VQ_UNMOUNT 等）时唤醒，平时阻塞在 kevent，
// 没有定时器、不轮询（替换原来每 3 秒 mount | grep 一次的 sh 循环）。每次唤醒用 statfs 看挂载点是否还挂着本卷。
// 只有两种情况才带超时等待：挂载失败（2、4、8…最长 300 秒后重试），以及挂上不到 10 秒又被卸掉（有人在跟我们抢，
// 同样指数退避，免得挂载/卸载事件互相触发空转）。挂着时恢复无超时阻塞。
// 编译：clang -arch arm64 -mcpu=apple-a8 -mmacosx-version-min=12.0 -O2
#include <errno.h>
#include <os/log.h>
#include <spawn.h>
#include <string.h>
#include <sys/event.h>
#include <sys/mount.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

enum { MAX_BACKOFF = 300, FIGHT_WINDOW = 10 };

static os_log_t logger;

static int mounted(const char *device, const char *point) {
    struct statfs fs;
    if (statfs(point, &fs) != 0) return 0;
    // 挂载点上是本卷：f_mntonname 等于挂载点（没挂时 statfs 返回的是上层卷，f_mntonname 是 "/" 之类）
    return strcmp(fs.f_mntonname, point) == 0 && strcmp(fs.f_mntfromname, device) == 0;
}

static int mount_volume(const char *device, const char *point) {
    char *argv[] = {"/sbin/mount_apfs", "-o", "noexec,nobrowse,noatime", (char *)device, (char *)point, NULL};
    pid_t pid;
    int status = 0, rc = posix_spawn(&pid, argv[0], NULL, NULL, argv, environ);
    if (rc != 0) return rc;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static unsigned grow(unsigned backoff) {
    return backoff ? (backoff * 2 > MAX_BACKOFF ? MAX_BACKOFF : backoff * 2) : 2;
}

int main(int argc, char **argv) {
    if (argc != 3) return 64;
    const char *device = argv[1], *point = argv[2];
    logger = os_log_create("com.refract.hwvol", "mount");
    int kq = kqueue();
    if (kq < 0) return 1;
    struct kevent change;
    EV_SET(&change, 0, EVFILT_FS, EV_ADD | EV_CLEAR, 0, 0, NULL);
    if (kevent(kq, &change, 1, NULL, 0, NULL) < 0) {
        os_log_error(logger, "EVFILT_FS 注册失败：%{errno}d", errno);
        return 1;
    }
    unsigned fight = 0;                                // 退避秒数（挂载失败或被抢时增长）
    time_t mounted_at = 0, not_before = 0;             // not_before：退避期内别的挂载事件唤醒也不重挂
    for (;;) {
        unsigned wait_s = 0;
        time_t now = time(NULL);
        if (!mounted(device, point)) {
            if (now < not_before) {
                wait_s = (unsigned)(not_before - now);
            } else if (mounted_at && now - mounted_at < FIGHT_WINDOW) {
                fight = grow(fight);
                wait_s = fight;
                not_before = now + fight;
                mounted_at = 0;
                os_log_error(logger, "%{public}s 挂上不到 %d 秒就被卸掉，%u 秒后再挂", point, FIGHT_WINDOW, fight);
            } else {
                if (mounted_at) fight = 0;             // 上次挂住了一阵子，不算抢
                int rc = mount_volume(device, point);
                if (rc == 0 && mounted(device, point)) {
                    os_log(logger, "已挂载 %{public}s → %{public}s", device, point);
                    mounted_at = now;
                } else {
                    fight = grow(fight);
                    wait_s = fight;
                    not_before = now + fight;
                    mounted_at = 0;
                    os_log_error(logger, "挂载 %{public}s 失败（%d），%u 秒后重试", device, rc, fight);
                }
            }
        }
        struct kevent event;
        struct timespec timeout = {wait_s, 0};
        int n = kevent(kq, NULL, 0, &event, 1, wait_s ? &timeout : NULL);
        if (n < 0 && errno != EINTR) {
            os_log_error(logger, "kevent 失败：%{errno}d", errno);
            return 1;                                  // launchd KeepAlive 会重启
        }
    }
}
