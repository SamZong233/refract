"""macOS 12.6（21G115）用户态：与机型无关的部分。

内核与启动链借 iOS（由 ports 的 kernel_family 指定）；用户态是 Apple Silicon 的 arm64e，
在无 PAC 的核心上先经 patches/lib/arm64e 改写。
"""

SYSTEM = {
    "version": "macos12",
    "os_version": "12.6",
    "build": "21G115",
    # IOUSBDeviceController-configuration：iOS 由 restored_external/系统服务配置 USB 设备，macOS 用户态没有；
    # 让内核按自带的 standardBringup（只有 usbmux 接口）自行配置，主机经 iproxy 连 sshd
    # kernelmanagerd=1：非 fileset 内核的 hw.use_kernelmanagerd 取这个 boot-arg；为 1 时 launchd 才加载 kernelmanagerd，
    # IOKit 的 KextManager 查询才走它（磁盘图标按 bundle id 找 IOStorageFamily.kext，见 t7001 kernelmanagerd.py）
    # ipc_control_port_options=0：默认 0x9a 会让第三方程序（Firefox 等）因 mach 端口 pinned/immovable 被 EXC_GUARD 杀掉
    # vm_compressor=4：带 swap 的压缩器（默认 iOS 的无 swap 模式，内存涨起来整机冻死），交换文件前缀见 firstboot.py
    # 不带 wdt=-1：保留硬件看门狗，内核卡死时自动复位，不再无限挂着
    # max_task_pmem=1024：单进程物理内存的系统级上限 1 GB（2 GB 机型）。jetsam 表里没写上限或写 -1 的进程都落到这个值，
    #   而且它**是致命的**（xnu 对系统级上限强制 is_fatal：超过立即被杀，不等内存紧张）；表里自己写了软上限的进程
    #   不受它约束。WindowServer、hidd、loginwindow、屏幕键盘、触摸、watchdogd 由 t7001 rootfs.jetsam 另给 1536 MB 的非致命软上限
    "bootargs": "amfi_get_out_of_my_way=1 cs_enforcement_disable=1 max_task_pmem=1024 "
                "IOUSBDeviceController-configuration=standardBringup kernelmanagerd=1 "
                "ipc_control_port_options=0 vm_compressor=4",
    # 系统记录里存了自定义 boot-args 时（slots set --bootargs / GUI），自定义值整体替换上面的默认值；
    # 下面这些缺了系统就起不来或关键功能失效，合并时自动补上（键已出现、值不同则保留用户的值并警告）。
    # 合并由 core.target.merge_bootargs 做，见 refract.py make_flow。
    "bootargs_required": ["amfi_get_out_of_my_way=1", "cs_enforcement_disable=1",
                          "IOUSBDeviceController-configuration=standardBringup", "kernelmanagerd=1",
                          "ipc_control_port_options=0", "vm_compressor=4"],
    # 启动 KC 的 APFS 用 macOS 层级（Scheme 合成整盘，见 kc/apfs_container_scheme.py），卷名 disk1sN
    "root_device": "disk1s",
    "volumes": {
        "mode": "independent",
        "names": {"system": "SystemMac12", "data": "DataMac12"},
        "min_slice": 3,
        "allow_duplicate_roles": True,
        # System/Data 组成 macOS 卷组：Data 由开机时的 apfs_boot_util 挂到 /System/Volumes/Data，firmlink 生效
        "volume_group": True,
    },
    "system_policy": {"mode": "livefs", "ssv": "bypass", "root_readonly": False,
                      "snapshot_policy": "none", "jailbreak_layout": "rootless", "bootstrap_storage": "data"},
    "jailbreak_mode": "rootless",
    "data_protection": "encrypted",
    "data_protection_modes": ["encrypted"],
    "full_trustcache": True,
    "trustcache_builder": "patches.system.macos12.impl.rootfs.trustcache",
}
