"""系统记录的开关覆盖（slots set --setting / slots settings）：解析与校验、记录合并与过期标记、
合到目标清单、补丁声明的默认值与实现一致、断点与 TrustCache 指纹带上开关。不需要设备。
core.slots 依赖 fcntl、core.flow 与大部分 impl 依赖 libc（decmpfs），只能在 Mac/Linux 上导入：导入失败的用例跳过。"""
import importlib
import json
import os
import unittest
from unittest import mock
from types import SimpleNamespace

os.environ.setdefault("REFRACT_DEVICE", "j81")

from core import patch as patchmod
from core import target


def _try_import(name):
    try:
        return importlib.import_module(name), None
    except (ImportError, OSError, TypeError) as exc:     # Windows：没有 fcntl、ctypes 找不到 libc
        return None, exc


slots, SLOTS_ERROR = _try_import("core.slots")
slots_cli, CLI_ERROR = _try_import("core.slots_cli")
flow, FLOW_ERROR = _try_import("core.flow")

CONFIG = {"features": ["macos"], "jailbreak_mode": None, "data_protection": "encrypted", "bootargs": ""}
TABLE = {"trim_find_my": (True, ["rootfs.trim"]), "ios_thermalmonitord": (True, ["rootfs.ios_thermal"]),
         "some_level": (3, ["x"]), "some_name": ("a", ["x"])}


class FakePatch(patchmod.Patch):
    """不注册（没有 id）。"""
    settings = {"b_flag": True, "a_flag": False}


class TargetSettingsTests(unittest.TestCase):
    def test_apply_settings_overrides_port_values_and_records_them(self):
        t = {"trim_find_my": True, "other": 1}
        overrides = target.apply_settings(t, {"trim_find_my": False})
        self.assertEqual(overrides, {"trim_find_my": False})
        self.assertIs(t["trim_find_my"], False)
        self.assertEqual(t["other"], 1)
        self.assertEqual(t["setting_overrides"], {"trim_find_my": False})
        target.apply_settings(t, None)
        self.assertEqual(t["setting_overrides"], {})

    def test_setting_values_use_target_then_declared_default(self):
        values = patchmod.setting_values(FakePatch(), {"a_flag": True})
        self.assertEqual(list(values), ["a_flag", "b_flag"])           # 排好序，指纹稳定
        self.assertEqual(values, {"a_flag": True, "b_flag": True})


@unittest.skipIf(CLI_ERROR is not None, f"本机无法导入 core.slots_cli：{CLI_ERROR}")
class ParseTests(unittest.TestCase):
    def test_values(self):
        parse = slots_cli.parse_setting_value
        self.assertIs(parse("true"), True)
        self.assertIs(parse("OFF"), False)
        self.assertEqual(parse("12"), 12)
        self.assertEqual(parse("1.5"), 1.5)
        self.assertEqual(parse("abc"), "abc")
        self.assertIsNone(parse(""))

    def test_changes_are_validated_against_declared_keys(self):
        parse = slots_cli.parse_setting_changes
        self.assertEqual(parse(["trim_find_my=false", "ios_thermalmonitord="], TABLE),
                         {"trim_find_my": False, "ios_thermalmonitord": None})
        self.assertEqual(parse(["some_level=5", "some_name=b"], TABLE), {"some_level": 5, "some_name": "b"})
        for bad in (["trim_fnd_my=false"], ["trim_find_my=flase"], ["trim_find_my"], ["=1"],
                    ["some_level=yes"], ["some_level=abc"]):
            with self.assertRaises(slots.SlotError, msg=bad):
                parse(bad, TABLE)


@unittest.skipIf(SLOTS_ERROR is not None, f"本机无法导入 core.slots：{SLOTS_ERROR}")
class RecordTests(unittest.TestCase):
    def setUp(self):
        # core.slots 导入时按当时的 REFRACT_DEVICE 绑定版本表；和别的用例（n56）同跑时先导入的会赢，这里固定成 j81 的
        from core import target
        patcher = mock.patch.dict(slots.VERSION_TARGETS, target.versions("j81"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state, self.sid = slots.new_system(slots.default_state(), "macos12", 6, 7, dict(CONFIG))

    def test_merge_remove_and_noop(self):
        state = slots.set_settings(self.state, self.sid, {"trim_find_my": False, "visual_defaults": True})
        self.assertEqual(state["systems"][self.sid]["config"]["settings"],
                         {"trim_find_my": False, "visual_defaults": True})
        same = slots.set_settings(state, self.sid, {"trim_find_my": False})
        self.assertIs(same, state)
        state = slots.set_settings(state, self.sid, {"trim_find_my": None, "visual_defaults": None})
        self.assertNotIn("settings", state["systems"][self.sid]["config"])

    def test_change_marks_boot_stale_and_installed_system_pending(self):
        state = slots.record_boot(slots.record_installed(self.state, self.sid), self.sid, "abc")
        state = slots.set_settings(state, self.sid, {"trim_find_my": False})
        record = state["systems"][self.sid]
        self.assertTrue(record["boot"]["stale"])
        self.assertTrue(record["settings_pending_rootfs"])
        state = slots.clear_settings_pending(state, self.sid)
        self.assertNotIn("settings_pending_rootfs", state["systems"][self.sid])

    def test_planned_system_is_not_pending(self):
        state = slots.set_settings(self.state, self.sid, {"trim_find_my": False})
        self.assertNotIn("settings_pending_rootfs", state["systems"][self.sid])


class LeafDefaultsTests(unittest.TestCase):
    """叶子声明的默认值必须和实现里 enabled() 在清单没写时的行为一致（叶子不导入 impl，免得 discover 变重）。"""
    LEAVES = "patches.device.t7001.macos12.rootfs"
    IMPL = "patches.device.t7001.macos12.impl.rootfs"

    def leaf(self, module, cls):
        return getattr(importlib.import_module(f"{self.LEAVES}.{module}"), cls).settings

    def impl(self, module):
        mod, error = _try_import(f"{self.IMPL}.{module}")
        if mod is None:
            self.skipTest(f"本机无法导入 {module}：{error}")
        return mod

    def test_trim(self):
        trim = self.impl("trim")
        settings = self.leaf("trim", "Trim")
        self.assertEqual(tuple(settings), trim.SETTINGS)
        self.assertEqual(settings, trim.enabled(SimpleNamespace(t={})))

    def test_thermal(self):
        thermal = self.impl("thermal")
        self.assertEqual(self.leaf("thermal", "IosThermal"), {thermal.SETTING: thermal.enabled(SimpleNamespace(t={}))})

    def test_buttons_and_brightness(self):
        homed, winbuttons, auto = self.impl("homed"), self.impl("winbuttons"), self.impl("autobrightness")
        empty = SimpleNamespace(t={})
        self.assertEqual(self.leaf("homed", "HardwareButtons"), {homed.SETTING: homed.enabled(empty)})
        self.assertEqual(self.leaf("winbuttons", "WindowButtons"), {winbuttons.SETTING: winbuttons.enabled(empty)})
        floor = self.leaf("autobrightness", "Autobrightness")
        self.assertEqual(floor, {auto.FLOOR_SETTING: True, auto.AUTO_SETTING: False})
        self.assertEqual(auto.enabled(empty), (True, False))

    def test_ipados(self):
        ipados = self.impl("ipados")
        self.assertEqual(self.leaf("ipados", "Ipados"),
                         {ipados.GPU_ANALYSIS_SETTING: ipados._gpu_analysis_off(SimpleNamespace(t={}))})


class DeclaredSettingsTests(unittest.TestCase):
    def test_j81_macos12_declares_every_menu_toggle_with_port_defaults(self):
        from core.context import load_target
        t = load_target("j81-macos12")
        try:
            table = patchmod.declared_settings(t)
        except (ImportError, OSError, TypeError) as exc:
            self.skipTest(f"本机无法加载全部补丁：{exc}")
        expected = {"trim_software_update", "trim_find_my", "trim_classroom_screentime", "trim_tips_gamecenter",
                    "trim_spotlight_content", "trim_siri_suggestions", "trim_analytics_submission",
                    "disable_background_gpu_analysis", "visual_defaults", "reduce_transparency",
                    "ios_thermalmonitord", "brightness_floor", "auto_brightness", "hardware_buttons",
                    "window_button_targets"}
        self.assertTrue(expected <= set(table), expected - set(table))
        self.assertIs(table["trim_find_my"][0], True)          # ports/j81.py 写了 True
        self.assertIs(table["visual_defaults"][0], False)
        self.assertIs(table["hardware_buttons"][0], True)       # ports 没写，取补丁声明的默认值
        self.assertEqual(table["ios_thermalmonitord"][1], ["rootfs.ios_thermal"])


@unittest.skipIf(FLOW_ERROR is not None, f"本机无法导入 core.flow：{FLOW_ERROR}")
class FlowFingerprintTests(unittest.TestCase):
    def test_marker_and_tc_inputs_follow_settings(self):
        p = FakePatch()
        plain = SimpleNamespace(checkpoint_version=2, settings={})
        stub = SimpleNamespace(ctx=SimpleNamespace(t={"a_flag": False}), sel={"rootfs": [p, plain]})
        marker = flow.Flow._marker_version(stub, p)
        self.assertEqual(flow.Flow._marker_version(stub, plain), "2")          # 没声明开关的补丁不变
        self.assertEqual(marker, "|settings=" + json.dumps({"a_flag": False, "b_flag": True}, sort_keys=True))
        stub.ctx.t["a_flag"] = True
        self.assertNotEqual(flow.Flow._marker_version(stub, p), marker)
        self.assertEqual(flow.Flow._rootfs_settings(stub), {"a_flag": True, "b_flag": True})


if __name__ == "__main__":
    unittest.main()
