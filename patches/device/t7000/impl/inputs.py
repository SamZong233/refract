"""Extract J96/N66 firmware and native N56 hardware inputs."""
from contextlib import contextmanager
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import zipfile

from core.context import REPO as REPO_PATH
REPO = Path(REPO_PATH)

IMG4 = REPO / "tools/img4lib/img4"
DT_PARSE = REPO / "tools/devicetree-parse/devicetree-parse"
# 各机型的 4345 固件文件名前缀：N56 是 barbera，N61（iPhone 6）是 tempranillo。
WIFI_PREFIX = {"n56": "barbera", "n61": "tempranillo"}
WIFI_EXTENSIONS = ("trx", "clmb", "txcb")


def wifi_files(native="n56"):
    prefix = WIFI_PREFIX.get(native)
    if prefix is None:
        raise ValueError(f"未登记的 Wi-Fi 固件前缀: {native}")
    return tuple(f"{prefix}.{ext}" for ext in WIFI_EXTENSIONS)


WIFI_FILES = wifi_files()


def copy_member(archive, name, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(name) as source, output.open("wb") as dest:
        shutil.copyfileobj(source, dest, 8 * 1024 * 1024)


def extract(archive, board, build, directory):
    manifest = plistlib.loads(archive.read("BuildManifest.plist"))
    if manifest["ProductBuildVersion"] != build:
        raise ValueError(f"{board} needs {build}")
    identity = next(i for i in manifest["BuildIdentities"]
                    if i["Info"]["DeviceClass"].lower() == board)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "BuildManifest.plist").write_bytes(plistlib.dumps(manifest))
    entries = {key: identity["Manifest"][key]["Info"]["Path"]
               for key in ("KernelCache", "DeviceTree", "StaticTrustCache", "OS")}
    for key in ("KernelCache", "DeviceTree", "StaticTrustCache"):
        copy_member(archive, entries[key], directory / key)
    subprocess.run([str(IMG4), "-i", str(directory / "KernelCache"), "-o",
                    str(directory / "kernel.raw")], check=True, capture_output=True)
    subprocess.run([str(IMG4), "-i", str(directory / "DeviceTree"), "-o",
                    str(directory / "DeviceTree.raw")], check=True, capture_output=True)
    with (directory / "DeviceTree.jsonc").open("w") as output:
        subprocess.run([str(DT_PARSE), str(directory / "DeviceTree.raw")],
                       stdout=output, check=True)
    return entries


@contextmanager
def mounted(image, directory):
    from core import dmg as dmgs
    root = dmgs.attach(image, directory)
    try:
        yield Path(root)
    finally:
        dmgs.detach(directory)


def prepare(source, archives, build, board="n56ap", native="n56", native_build="16H88"):
    source.mkdir(parents=True, exist_ok=True)
    for name, board_name, version in (("j96", "j96ap", build), ("n66", "n66ap", build)):
        print(f"提取 {board_name} {version}", flush=True)
        with zipfile.ZipFile(archives[name]) as archive:
            entries = extract(archive, board_name, version, source / name)
    print(f"提取 {board} 原生硬件输入", flush=True)
    with zipfile.ZipFile(archives[native]) as archive:
        entries = extract(archive, board, native_build, source / native)
        with tempfile.TemporaryDirectory(prefix=f"{native}-fw-", dir=source.parent) as temporary:
            temporary = Path(temporary)
            image = temporary / f"{native}.dmg"
            copy_member(archive, entries["OS"], image)
            with mounted(image, temporary / "root") as root:
                firmware = root / "usr/share/firmware/wifi/C-4345__s-B1"
                output = source / f"{native}/firmware/C-4345__s-B1"
                output.mkdir(parents=True, exist_ok=True)
                for name in wifi_files(native):
                    shutil.copy2(firmware / name, output / name)
    return source


def outputs_for(native="n56"):
    return ("j96/KernelCache", "j96/kernel.raw", "j96/StaticTrustCache",
            "n66/kernel.raw", "n66/DeviceTree.jsonc", f"{native}/kernel.raw",
            f"{native}/DeviceTree.jsonc",
            *(f"{native}/firmware/C-4345__s-B1/{name}" for name in wifi_files(native)))


OUTPUTS = outputs_for()


def cached_build(directory):
    """extract() 落下的 BuildManifest.plist 里的 ProductBuildVersion；没有或读不了返回 None。"""
    try:
        return plistlib.loads((Path(directory) / "BuildManifest.plist").read_bytes()).get("ProductBuildVersion")
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


def cache_ok(source, outputs, builds):
    """缓存可用：outputs 全在，且 {子目录: build} 里每个目录的 BuildManifest 都是该 build。
    只看文件存在会把旧 build 的缓存当成当前输入。"""
    source = Path(source)
    return (all((source / name).is_file() for name in outputs)
            and all(cached_build(source / name) == build for name, build in builds.items()))


def extract_j42d_kernel(ipsw, directory, build, img4):
    """tvOS J42d 内核：核对 BuildManifest 的 build，解出 KernelCache/kernel.raw，并留下 BuildManifest 作缓存标记。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(ipsw) as z:
        manifest = plistlib.loads(z.read("BuildManifest.plist"))
        if manifest.get("ProductBuildVersion") != build:
            raise ValueError(f"j42d needs {build}, IPSW is {manifest.get('ProductBuildVersion')}")
        copy_member(z, "kernelcache.release.j42d", directory / "KernelCache")
    subprocess.run([str(img4), "-i", str(directory / "KernelCache"), "-o", str(directory / "kernel.raw")],
                   check=True, capture_output=True)
    (directory / "BuildManifest.plist").write_bytes(plistlib.dumps(manifest))


def j42d_cache_ok(directory, build):
    """J42d 内核缓存可用？标记 build 不符 -> False（重解）；没有标记（旧缓存）-> 警告后照用。"""
    directory = Path(directory)
    if not ((directory / "KernelCache").is_file() and (directory / "kernel.raw").is_file()):
        return False
    have = cached_build(directory)
    if have is None:
        print(f"WARNING: {directory} 没有 BuildManifest.plist，无法核对是否 {build}；"
              f"如有疑问删掉该目录重新生成", flush=True)
        return True
    return have == build


def generate(native_src, n66, j96, out, *, build, board="n56ap", native="n56", native_build="16H88"):
    return prepare(Path(out), {native: Path(native_src), "n66": Path(n66), "j96": Path(j96)}, build,
                   board=board, native=native, native_build=native_build)
