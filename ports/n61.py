"""N61 能装的系统：每个系统用哪些 donor、选哪些补丁、默认装哪些功能。

donor 来源（source_profiles）按设备名命名：n66 = iPhone 6s Plus，j96 = iPad mini 4，
j42d = Apple TV HD（A8，tvOS 16.6 内核），d21 = iPhone 8 Plus（内核驱动施主）。
d20 = iPhone 8（4.7"）已声明但目前没有补丁用它：16 的用户态实际取 d21（见 patches/device/t7000/ios16/impl/rootfs/common.py）。
n71 = iPhone 6s（4.7"）：13 / 14 的 UI 资源取它，与 iPhone 6 同为 4.7" @2x。

device/t7000 是 A8 通用组（N56 与 N61 共用），device/n61 放 N61 自己的差异，排在最后。
同名补丁 id 只保留一个：core/patch.py discover() 按（层，文件名）排序取最后一个，文件名相同时才是以后加载的组为准；
所以 device/n61 里的覆盖补丁要和被覆盖的那个同文件名（如 dt/base.py）。
"""

PORTS = {
    # J96 13.7 内核 + N66 配套；UI 资源取 N71（4.7"，与 iPhone 6 同为 @2x）。实验性：无 N61/N71 IPSW，未构建、未上机
    "ios13": {
        "experimental": True,           # 未构建、未上机；见 patches/device/n61/experimental.py
        "patch_groups": ["shared", "device/t7000", "device/t7000/ios13", "device/n61"],
        "userland": "j96",
        "ramdisk_port": 2222,
        "workdir": "build/n61-ios13-17H35/current",
        "input_builder": "patches.device.n61.ios13.inputs",
        "trustcache_builder": "patches.device.t7000.ios13.impl.rootfs.trustcache",
        "ui_resource_profile": "n71",
        "b1_alias_barbera": True,       # 13 的内核按 barbera 名查 B1 固件，N61 板上是 tempranillo
        "source_profiles": {
            "n66": {"build": "17H35", "rootfs_entry": "038-68134-036.dmg",
                    "ipsw": "iPhone_5.5_13.7_17H35_Restore.ipsw"},
            "n71": {"build": "17H35", "rootfs_entry": "038-69187-036.dmg",
                    "ipsw": "iPhone_4.7_13.7_17H35_Restore.ipsw"},
            "j96": {"build": "17H35", "rootfs_entry": "038-68261-036.dmg",
                    "ipsw": "iPad_64bit_TouchID_13.7_17H35_Restore.ipsw"},
        },
        "derived": {
            "j96_kernel": "extracted/j96ap_ios13/kernelcache.release.ipad5",
            "trustcache": "extracted/j96ap_ios13/038-68261-036.dmg.trustcache",
        },
        "donors": {
            "apfs14": "projects/dualra1n-bin/apfsios14",
            "sys12_mount_hint": "disk0s1s1",
        },
        "profile_cdhashes": [
            "ea9b6b492e5f1fc2e1692a0ec93c65ab594c20c4",  # bluetoothd.xpc13
            "e001b09ea59f73cc2804d1654059138ed571029a",  # BlueTool 16H88
            "f2a9b00a2e7fb8e0fefbccdf80bfc79a2aec2202",  # nanoregistryd
            "2f4f85f4bdd0937195536da3d89927dfd01b142f",  # nanoregistrylaunchd
            "44b3dce9c846916db1419304401ceabe9b872031",  # fairplayd.H2
            "eff0e0b43afd6e72cfd81fda04325ce4282d9824",  # healthappd
        ],
        "bases": {"dt": "dt.base", "kc": "kc.j96_clean"},
        "patches": [],
        "exclude": [],
        "features": ["pmu", "touch", "charging", "chestnut", "wifi", "vibration", "core", "ui",
                     "bluetooth", "baseband", "sep", "checkra1n"],
    },

    # J96 14.8 内核、N66 驱动；UI 资源取 N71。实验性：未构建、未上机
    "ios14": {
        "experimental": True,           # 未构建、未上机；见 patches/device/n61/experimental.py
        "patch_groups": ["shared", "device/t7000", "device/t7000/ios14", "device/n61"],
        "userland": "j96",
        "workdir": "build/n61-ios14-18H17/current",
        "derived_root": "ipsw/cache/derived/ios14-18H17",
        "input_builder": "patches.device.n61.ios14.inputs",
        "trustcache_builder": "patches.device.t7000.ios14.impl.rootfs.keybag_boot",
        "ui_resource_profile": "n71",
        "source_profiles": {
            "n66": {"build": "18H17", "rootfs_entry": "018-62019-016.dmg",
                    "ipsw": "iPhone_5.5_14.8_18H17_Restore.ipsw"},
            "n71": {"build": "18H17", "device_class": "n71ap",
                    "ipsw": "iPhone_4.7_14.8_18H17_Restore.ipsw"},
            "j96": {"build": "18H17", "rootfs_entry": "018-61977-016.dmg",
                    "ipsw": "iPad_64bit_TouchID_14.8_18H17_Restore.ipsw"},
        },
        "derived": {"j96_kernel": "j96/KernelCache", "trustcache": "j96/StaticTrustCache"},
        "bases": {"dt": "dt.base", "kc": "kc.j96_clean"},
        "patches": ["dt.boot_volumes"],
        "exclude": ["rootfs.wallpaper"],
        "features": ["core", "charging", "chestnut", "touch", "wifi", "vibration", "pmu", "sep", "ans",
                     "checkra1n", "ui", "baseband"],
    },

    # J96 15.8.8 用户态 + N66 配套；与 N56 的 15 同一套补丁，机型差异由补丁按设备清单自取
    "ios15": {
        "experimental": True,           # 未构建、未上机；见 patches/device/n61/experimental.py
        "patch_groups": ["shared", "system/ios15", "device/t7000", "device/t7000/ios15", "device/n61"],
        "userland": "j96",
        "hooks": "patches.device.t7000.ios15.hooks",
        "workdir": "build/n61-ios15-19H422/current",
        "derived_root": "ipsw/cache/derived/ios15-19H422",
        "input_builder": "patches.device.n61.ios15.inputs",
        "trustcache_builder": "patches.device.t7000.ios15.impl.rootfs.trustcache",
        # 15 的补丁把 iPhone 施主叫 n66；rootfs 一律换成 4.7" 的 n71，内核与设备树底料仍取 n66 的 IPSW
        "rootfs_alias": {"n66": "n71"},
        "source_profiles": {
            "n66": {"build": "19H422", "rootfs_entry": "098-68819-067.dmg",
                    "ipsw": "iPhone_5.5_15.8.8_19H422_Restore.ipsw"},
            "n71": {"build": "19H422", "device_class": "n71ap",
                    "ipsw": "iPhone_4.7_15.8.8_19H422_Restore.ipsw"},
            "j96": {"build": "19H422", "rootfs_entry": "098-68727-067.dmg",
                    "ipsw": "iPad_64bit_TouchID_15.8.8_19H422_Restore.ipsw"},
        },
        "derived": {"j96_kernel": "j96/KernelCache", "trustcache": "j96/StaticTrustCache"},
        "bases": {"dt": "dt.base", "kc": "kc.j96_clean"},
        "patches": ["dt.boot_volumes"],
        "exclude": [],
        "features": ["core", "touch", "pmu", "ans", "sep", "camera", "ui", "charging", "chestnut", "wifi",
                     "vibration", "bluetooth", "baseband", "motion", "companion", "watch", "touchid", "audio",
                     "palera1n", "ssv", "paleinfo", "rootless"],
    },

    # tvOS 16.6 J42d 内核 + D21 驱动移植 + D20（iPhone 8）16.7.16 用户态
    "ios16": {
        "patch_groups": ["shared", "device/t7000", "device/t7000/ios16", "device/n61", "device/n61/ios16"],
        "workdir": "build/n61-ios16-20H392/current",
        "derived_root": "ipsw/cache/derived/ios16-20H392",
        "input_builder": "patches.device.n61.ios16.inputs",
        "trustcache_builder": "patches.device.t7000.ios16.impl.trustcache",
        "source_profiles": {
            # 设备树底料与 15 共用（N61 原生 + N66 文件系统节点）
            "n66": {"build": "19H422", "ipsw": "iPhone_5.5_15.8.8_19H422_Restore.ipsw"},
            "j96": {"build": "19H422", "ipsw": "iPad_64bit_TouchID_15.8.8_19H422_Restore.ipsw"},
            "j42d": {"build": "20M73", "rootfs_entry": "096-56462-077.dmg",
                     "ipsw": "AppleTV5,3_16.6_20M73_Restore.ipsw"},
            "d21": {"build": "20H392", "ipsw": "iPhone_5.5_P3_16.7.16_20H392_Restore.ipsw"},
            "d20": {"build": "20H392", "ipsw": "iPhone_4.7_P3_16.7.16_20H392_Restore.ipsw"},
        },
        "derived": {
            "j42d_kernel": "../ios16-20M73/j42d/KernelCache",
            "j42d_raw": "../ios16-20M73/j42d/kernel.raw",
            "n61_dt": "../ios15-19H422/n61/DeviceTree.jsonc",
            "n66_dt": "../ios15-19H422/n66/DeviceTree.jsonc",
        },
        "kernel_ref": "j42d_kernel",
        "bases": {"dt": "dt.base", "kc": "kc.j42d_clean"},
        "patches": [],
        "exclude": [],
        # 机型值已落实：thermal（类名 tmc29ddb… / 产品 0x43a35 / b.ne / 2 个滤波字）、
        # AVGestalt（_devices 名字换 N61）、Wi-Fi（tempranillo）、触控、蓝牙、输入。
        # 仍待定（这些模块的 READY_MODELS 还不含 N61，dyld cache 阶段会跳过并告警）：
        #   telephony：product 枚举（N56 是 0x11）、DIAG HSIC 位置（N56 是 0x4100000）
        #   motion：provider/caps 表项与硬件枚举（N56 是 0x34）
        #   camera/avgestalt 能力位：iPhone 6 无 OIS，需按 N61 原生表核
        "features": ["core", "ans", "sep", "chestnut", "touch", "charging", "usb", "baseband", "wifi",
                     "audio", "vibration", "nfc", "camera", "als", "motion", "touchid", "gpu", "bluetooth",
                     "palera1n", "rootless"],
    },
}
