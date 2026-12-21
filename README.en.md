<div align="center">

<img src="docs/assets/logo.png" width="160" alt="Refract">

# Refract

**Newer systems on Apple devices that Apple no longer supports**

Refract was formerly known as `n56-patcher`.

> *A million stories come to an end, and a million stories go on, retold.*
>
> — Arcaea

The day support ended, these devices' stories were not finished. A newer system passes through old hardware the way light passes through glass: its path bends, and it is still the same light.

So we call it Refract.

[简体中文](README.md) · English · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

![Host](https://img.shields.io/badge/Host-macOS%20%2B%20Xcode-30363D?style=flat-square)
![Language](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)

[Website](https://celestialsayuki.com/refract/) · [Supported devices](#supported-devices) · [Quick start](#quick-start) · [Contributing](#contributing) · [Author](#author) · [Support the project](#support-the-project)

</div>

---

Refract ports system releases built for newer models to older devices: newer iOS on iPhones, and macOS on an iPad. It rebuilds the kernel collection, DeviceTree, TrustCache and boot images from donor firmware of the same chip generation, ports the missing drivers and userland components, installs the system on its own volumes next to the device's original system, and boots it from DFU. The original system stays usable, and several systems can live side by side.

Each target is a device × system pair such as `n56-ios16` or `j81-macos12`. Devices, systems and port settings are described separately, so a new device only adds its own configuration and patches. See [code layout and adding a device](docs/patch-layout.md) (Chinese).

> [!WARNING]
> This tool creates volumes and writes system files on your device, so back up first. This project is not affiliated with Apple. It is provided as is, and you use it at your own risk.

## Supported devices

| Device | Chip | Original system | Ported systems | Docs |
| --- | --- | --- | --- | --- |
| iPhone 6 Plus (`n56`) | A8 | iOS 12.5.8 | iOS 13.7, 14.8, 15.8.8, 16.7.16 | [docs/n56](docs/n56/README.md) (Chinese) |
| iPhone 6 (`n61`) | A8 | iOS 12.5.8 | iOS 13.7, 14.8, 15.8.8, 16.7.16 | [docs/n61](docs/n61/README.md) (Chinese) |
| iPad Air 2 (`j81`) | A8X | iPadOS 15.8.8 | macOS 12.6 | [docs/j81](docs/j81/macos12.md) (Chinese) |

Only iOS 16.7.16 on N61 has been verified on a device. 13.7, 14.8 and 15.8.8 are wired into the patch chain but have not been built or booted yet; building any of them prints an EXPERIMENTAL warning. macOS 12.6 on J81 runs on a device; its documentation lists what works and what doesn't.

Each device's documentation lists the IPSWs every system needs, what works, and the technical notes.

## Quick start

### 1. Set up the environment

The full install flow needs the iPhoneOS SDK from Xcode; offline host builds only need the Command Line Tools. Python 3.10+ is required. Use a separate environment instead of changing the Python that ships with macOS:

```sh
git clone --recursive https://github.com/CelestialSayuki/refract.git
cd refract
tools/bootstrap.sh
source .venv/bin/activate
```

If you already have the sources and only need to fix Intel / ARM tool architectures, run `tools/bootstrap.sh --host-only`. `python tools/doctor.py --target n56-ios15` checks the host environment. When using sudo, call `.venv/bin/python` explicitly so you do not fall back to the system Python.

`tools/setup.py` generates `donors/` (checkra1n userland, apfs tools and so on) and builds gaster from source. Missing donors and IPSW-derived inputs are then filled in by `refract.py init` (`all` runs it first automatically). The first build needs the device in DFU to decrypt iBSS and iBEC.

If downloading checkra1n fails with `CERTIFICATE_VERIFY_FAILED`, your python.org Python has no root certificates installed. The script falls back to system certificates or `curl` automatically. You can also run `Install Certificates.command` in the Python folder, or download the 0.12.4 DMG yourself and run `CHECKRA1N_DMG=/path/checkra1n.dmg python3 tools/setup.py` offline.

### 2. Download the IPSWs

Download the IPSWs listed in your device's documentation from Apple, keep the file names, and put them in `ipsw/`. The first time a rootfs is needed, the flow extracts the DMG into `ipsw/cache/` and reuses it afterwards.

### 3. Install and boot

Put the device in DFU, identify its partitions, then create and install a system:

```sh
.venv/bin/python refract.py slots identify
sudo .venv/bin/python refract.py all --system new:16
# Later boots:
.venv/bin/python refract.py boot --system 16-1
# Jailbreak safe mode (this boot skips rc.d and jailbreak LaunchDaemons):
.venv/bin/python refract.py boot --system 16-1 --safe-mode
# Local web UI; writing stages need sudo:
sudo .venv/bin/python gui.py
```

With only one device under `devices/`, it is selected automatically; with several, pass `--device <device>`.

```mermaid
flowchart LR
  A["Decrypt iBSS and iBEC if missing"] --> B["Enter ramdisk"] --> C["Re-extract IM4M"] --> D["Install"] --> E["Build"] --> F["Boot"]
```

> [!IMPORTANT]
> - The first time it sends the boot chain, Refract writes a random marker `refract-id` into NVRAM from iBEC. Restoring the device clears it; the next time the chain is sent, Refract sees the marker is gone, moves the device's old records to `state/<device>/stale/` and starts fresh, so run `extract-im4m`, the snapshot and the install again. Boot bundles are re-signed automatically when the IM4M changes.
> - `--dry-run` only prints the flow. It does not touch the device, write to it, or produce build artifacts.
> - Multiple systems, partitions, booting and donor snapshots are covered in [docs/volumes.md](docs/volumes.md) (Chinese).
> - The web UI supports Simplified Chinese, English, Traditional Chinese and Japanese, switchable in the top bar. Console logs come from the command line and stay in Chinese.

### Local directories

These directories are ignored by Git:

| Directory | Contents |
| --- | --- |
| `ipsw/` | IPSWs you download; derived inputs are generated into `ipsw/cache/derived/` |
| `donors/` | Firmware inputs generated by `tools/setup.py` |
| `state/<device>/<ECID>/<marker>/` | State of this device since its last restore: IM4M, system and partition records, donor snapshots, LLB backups |
| `build/` | Build output |

## Contributing

New devices, new systems and fixes are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) first. The code layout is in [docs/patch-layout.md](docs/patch-layout.md) and upstream tools in [tools/UPSTREAM.md](tools/UPSTREAM.md).

## Author

**CelestialSayuki (Celestial紗雪)**, electronic engineering student at the University of Electronic Science and Technology of China (UESTC) and Apple developer.

| Platform | Account |
| --- | --- |
| GitHub | [@CelestialSayuki](https://github.com/CelestialSayuki) |
| X | [@CelestialSayuki](https://x.com/CelestialSayuki) |
| Telegram | [@CelestialSayuki](https://t.me/CelestialSayuki) |
| Bilibili | [Celestial紗雪](https://space.bilibili.com/514518697) |
| Email | [CelestialSayuki@qq.com](mailto:CelestialSayuki@qq.com) |
| Website | [infodrop.cn](https://infodrop.cn) |

## Support the project

If this project helped you, [tips are welcome](DONATE.md) 🥺

Honestly: getting newer systems running bit by bit has used **over US$3,000 worth of AI token quota** so far… If it saved you some time, even the price of a coffee would mean a lot 🥺🙏

## License

This project is licensed under [GPL-3.0](LICENSE). `tools/checkra1n-kpf/` keeps the upstream PongoOS MIT license, as stated in its file headers, and submodules follow their own upstream licenses. The repository contains no Apple firmware, and IPSWs are not covered by this license.
