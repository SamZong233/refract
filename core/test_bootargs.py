"""自定义 boot-args 与必需项的合并（core.target.merge_bootargs）。不需要设备。"""
import os
import unittest

os.environ.setdefault("REFRACT_DEVICE", "n56")

from core import target

REQUIRED = ["amfi_get_out_of_my_way=1", "cs_enforcement_disable=1", "kernelmanagerd=1", "-v"]


class MergeBootargsTests(unittest.TestCase):
    def test_missing_required_items_are_appended(self):
        merged, added, overridden, dropped = target.merge_bootargs("serial=3", REQUIRED)
        self.assertEqual(merged, "serial=3 " + " ".join(REQUIRED))
        self.assertEqual(added, REQUIRED)
        self.assertEqual((overridden, dropped), ([], []))

    def test_duplicate_keys_keep_last_occurrence(self):
        merged, _, overridden, dropped = target.merge_bootargs("debug=0x8 serial=3 debug=0x14e", ["debug=0x14e"])
        self.assertEqual(merged, "serial=3 debug=0x14e")
        self.assertEqual(dropped, ["debug=0x8"])
        self.assertEqual(overridden, [])

    def test_duplicate_required_key_last_user_value_wins(self):
        merged, added, overridden, dropped = target.merge_bootargs("kernelmanagerd=1 kernelmanagerd=0", REQUIRED[2:3])
        self.assertEqual(merged, "kernelmanagerd=0")
        self.assertEqual(added, [])
        self.assertEqual(overridden, [("kernelmanagerd=1", "kernelmanagerd=0")])
        self.assertEqual(dropped, ["kernelmanagerd=1"])

    def test_bare_flag_equals_value_one(self):
        merged, added, overridden, _ = target.merge_bootargs("kernelmanagerd -v", ["kernelmanagerd=1", "-v"])
        self.assertEqual(merged, "kernelmanagerd -v")
        self.assertEqual((added, overridden), ([], []))

    def test_quoted_value_keeps_spaces_and_compares_unquoted(self):
        merged, added, overridden, _ = target.merge_bootargs('label="a b" kernelmanagerd="1"', ["kernelmanagerd=1"])
        self.assertEqual(merged, 'label="a b" kernelmanagerd="1"')
        self.assertEqual((added, overridden), ([], []))
        self.assertEqual(target.split_bootargs('x="1 2"  -v'), ['x="1 2"', "-v"])

    def test_unclosed_quote_is_rejected(self):
        with self.assertRaises(target.BootArgsError):
            target.merge_bootargs('label="oops', ())

    def test_too_long_is_rejected_with_clear_error(self):
        custom = " ".join(f"k{i}=" + "x" * 20 for i in range(12))
        with self.assertRaises(target.BootArgsError) as ctx:
            target.merge_bootargs(custom, ())
        self.assertIn("超过上限", str(ctx.exception))

    def test_limit_leaves_room_for_appended_args(self):
        room = target.BOOTARGS_MAX - target.BOOTARGS_RESERVE
        target.merge_bootargs("a=" + "x" * (room - 2), ())
        with self.assertRaises(target.BootArgsError):
            target.merge_bootargs("a=" + "x" * (room - 1), ())

    def test_shipped_defaults_fit(self):
        """各系统清单默认的 boot-args 加上 rd= 与安全模式也不能超长。"""
        import importlib
        for name in ("ios13", "ios14", "ios15", "ios16", "macos12"):
            module = importlib.import_module(f"systems.{name}")
            spec = next(v for v in vars(module).values() if isinstance(v, dict) and "bootargs" in v)
            full = f"rd=disk0s1s100 {spec['bootargs']} refract_safe=1"
            with self.subTest(system=name):
                target.check_bootargs_length(full)


if __name__ == "__main__":
    unittest.main()
