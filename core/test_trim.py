"""rootfs.trim（patches/device/t7001/macos12/impl/rootfs/trim.py）里不碰设备的部分。"""
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from patches.device.t7001.macos12.impl.rootfs import trim


def _job(root, rel, **job):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(job))
    return path


class FindJobsTests(unittest.TestCase):
    def test_matches_by_program_or_label_and_reports_missing(self):
        with tempfile.TemporaryDirectory() as mac:
            # 程序路径带 /Versions/A，Label 是本组 Label 的子项：按程序路径命中
            _job(mac, "System/Library/LaunchAgents/x.plist", Label="com.apple.ScreenTimeAgent.user",
                 ProgramArguments=["/System/Library/PrivateFrameworks/ScreenTimeCore.framework/Versions/A/"
                                   "ScreenTimeAgent"])
            # 同一个程序、Label 不在允许列表：不停
            _job(mac, "System/Library/LaunchDaemons/y.plist", Label="com.apple.other",
                 Program="/System/Library/PrivateFrameworks/ScreenTimeCore.framework/ScreenTimeAgent")
            # 只有 Label 命中
            _job(mac, "System/Library/LaunchAgents/com.apple.studentd.plist", Label="com.apple.studentd",
                 BundleProgram="Contents/MacOS/studentd")
            _job(mac, "System/Library/LaunchDaemons/unrelated.plist", Label="com.apple.unrelated",
                 Program="/usr/libexec/unrelated")
            (Path(mac) / "System/Library/LaunchDaemons/broken.plist").write_bytes(b"not a plist")
            found, missing = trim.find_jobs(mac, trim.JOBS["trim_classroom_screentime"])
        self.assertEqual(sorted(rel for rel, _ in found),
                         ["System/Library/LaunchAgents/com.apple.studentd.plist",
                          "System/Library/LaunchAgents/x.plist"])
        self.assertEqual(missing, ["com.apple.UsageTrackingAgent"])

    def test_write_jobs_disables_or_restores_original_bytes(self):
        with tempfile.TemporaryDirectory() as mac, tempfile.TemporaryDirectory() as out:
            original = _job(mac, "System/Library/LaunchAgents/com.apple.tipsd.plist", Label="com.apple.tipsd",
                            Program="/usr/libexec/tipsd").read_bytes()
            found, _ = trim.find_jobs(mac, trim.JOBS["trim_tips_gamecenter"])
            trim.write_jobs(Path(out), mac, found, off=True)
            written = Path(out) / "System/Library/LaunchAgents/com.apple.tipsd.plist"
            self.assertIs(plistlib.loads(written.read_bytes())["Disabled"], True)
            trim.write_jobs(Path(out), mac, found, off=False)
            self.assertEqual(written.read_bytes(), original)


    def test_program_match_needs_allowed_label(self):
        with tempfile.TemporaryDirectory() as mac:
            _job(mac, "System/Library/LaunchDaemons/a.plist", Label="com.apple.unrelated.helper",
                 Program="/usr/libexec/tipsd")
            found, missing = trim.find_jobs(mac, trim.JOBS["trim_tips_gamecenter"])
            self.assertEqual(found, [])
            found, _ = trim.find_jobs(mac, trim.JOBS["trim_tips_gamecenter"], allow=("com.apple.unrelated",))
            self.assertEqual([label for _, label in found], ["com.apple.unrelated.helper"])

    def test_label_prefix_is_not_a_partial_word(self):
        self.assertTrue(trim._label_allowed("com.apple.gamed", ("com.apple.gamed",)))
        self.assertTrue(trim._label_allowed("com.apple.gamed.x", ("com.apple.gamed",)))
        self.assertFalse(trim._label_allowed("com.apple.gamedaemon", ("com.apple.gamed",)))
        self.assertFalse(trim._label_allowed(None, ("com.apple.gamed",)))


class ScriptTests(unittest.TestCase):
    def test_pref_off_passes_written_value_and_mds_is_always_thawed(self):
        script = trim.trim_script({name: True for name in trim.SETTINGS})
        for line in script.splitlines():
            if "pref_off " in line and not line.lstrip().startswith(("#", "pref_off()")):
                self.assertRegex(line, r'pref_off \S+ \S+ \S+ (true|false)')
        self.assertIn("trap 'mds_thaw' EXIT", script)
        self.assertIn("spotlight.failed", script)
        # bash 3.2：变量后紧跟中文要写成 ${var}
        self.assertNotRegex(script, r"\$[A-Za-z_][A-Za-z_0-9]*[^\x00-\x7f]")

    def test_flags_are_baked_in(self):
        flags = {name: False for name in trim.SETTINGS}
        flags["trim_spotlight_content"] = True
        script = trim.trim_script(flags)
        self.assertIn("SPOTLIGHT=1\n", script)
        self.assertIn("SOFTWARE_UPDATE=0\n", script)
        self.assertNotRegex(script, r"@[A-Z_]+@")
        login = trim.firstlogin_script(dict(flags, visual_defaults=True), "/System/Library/Desktop Pictures/a b.png")
        self.assertIn("WALLPAPER='/System/Library/Desktop Pictures/a b.png'\n", login)
        self.assertIn("VISUAL=1\n", login)
        self.assertIn("SIRI=0\n", login)
        self.assertNotRegex(login, r"@[A-Z_]+@")

    @unittest.skipUnless(shutil.which("sh"), "需要 sh 做语法检查")
    def test_scripts_parse(self):
        flags = {name: True for name in trim.SETTINGS}
        for text in (trim.trim_script(flags), trim.firstlogin_script(flags, "/x.png")):
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, newline="\n",
                                             encoding="utf-8") as handle:
                handle.write(text)
            try:
                result = subprocess.run(["sh", "-n", handle.name], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                Path(handle.name).unlink()


class SettingsTests(unittest.TestCase):
    def test_missing_settings_are_off(self):
        flags = trim.enabled(SimpleNamespace(t={"trim_find_my": True}))
        self.assertTrue(flags["trim_find_my"])
        self.assertFalse(flags["visual_defaults"])
        self.assertTrue(trim.per_user(flags))          # 关滚动加速总要做

    def test_wallpaper_prefers_listed_solid_colors(self):
        with tempfile.TemporaryDirectory() as mac:
            folder = Path(mac) / trim.DESKTOP_PICTURES / "Solid Colors"
            folder.mkdir(parents=True)
            self.assertEqual(trim.wallpaper(mac), "")
            (folder / "Aqua.png").write_bytes(b"")
            self.assertEqual(trim.wallpaper(mac), f"/{trim.DESKTOP_PICTURES}/Solid Colors/Aqua.png")
            (folder / "Stone.png").write_bytes(b"")
            self.assertEqual(trim.wallpaper(mac), f"/{trim.DESKTOP_PICTURES}/Solid Colors/Stone.png")


if __name__ == "__main__":
    unittest.main()
