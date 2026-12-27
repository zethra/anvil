"""Tests for Anvil's full-screen wizard. No real Proxmox commands are run."""
import curses
import importlib.util
import pathlib
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("anvil_fullscreen", ROOT / "proxmox" / "cloud-init.py")
vm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vm)


class FakeScreen:
    def __init__(self, keys, height=30, width=110):
        self.keys = iter(keys)
        self.height, self.width = height, width
        self.text = []

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        pass

    def addnstr(self, y, x, text, width, *args):
        self.text.append(str(text)[:width])

    def refresh(self):
        pass

    def move(self, y, x):
        pass

    def keypad(self, enabled):
        pass

    def get_wch(self):
        return next(self.keys)


class WizardTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(vm, "prepare_review_plan", side_effect=lambda plan: dict(
            plan, public_key_bytes=b"fixture", public_key_sha256="a" * 64))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def info():
        return {"node": "pve", "nextid": 412,
                "storages": [{"storage": "local-lvm", "avail": 100 * 1024 ** 3}],
                "bridges": ["vmbr0"]}

    @staticmethod
    def to_review():
        return ["\n", "\n", *"demo", "\n", "\n", "\n", "\n",
                "\n", "\n", "\n", "\n", "\n", *"/root/key.pub", "\n", "\n"]

    def test_review_binds_key_snapshot_and_shows_digest(self):
        screen = FakeScreen(self.to_review() + [curses.KEY_END, "\n"])
        digest = "a" * 64
        def snapshot(plan):
            return dict(plan, public_key_bytes=b"reviewed-key", public_key_sha256=digest)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(vm, "prepare_review_plan", side_effect=snapshot) as prepare, \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        prepare.assert_called_once()
        self.assertFalse(confirmed)
        self.assertEqual(plan["public_key_bytes"], b"reviewed-key")
        self.assertIn(digest, "".join(screen.text))

    def test_static_network_and_distinct_storages_with_arrows(self):
        info = self.info()
        info["storages"] = [{"storage": "vm-disks", "avail": 100 * 1024 ** 3},
                            {"storage": "vm-configs", "avail": 100 * 1024 ** 3}]
        keys = ["\n", "\n", *"demo", "\n", "\n", "\n", "\n", "\n",
                curses.KEY_DOWN, "\n", "\n", *"100", "\n", curses.KEY_DOWN, "\n",
                *"192.0.2.10/24", "\n", *"192.0.2.1", "\n", *"/root/key.pub", "\n", "\n",
                curses.KEY_END, "\n"]
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(FakeScreen(keys), info, dry_run=True).run()
        self.assertFalse(confirmed)
        self.assertEqual(plan["storage"], "vm-disks")
        self.assertEqual(plan["cloudinit_storage"], "vm-configs")
        self.assertEqual(plan["vlan"], 100)
        self.assertEqual(plan["ipconfig"], "ip=192.0.2.10/24,gw=192.0.2.1")

    def test_escape_goes_back_without_losing_previous_input(self):
        keys = [curses.KEY_DOWN, "\n", *"500", "\n", "\x1b", "\n", curses.KEY_F10]
        screen = FakeScreen(keys)
        with mock.patch.object(vm, "check_vmid_available"), mock.patch.object(curses, "curs_set"):
            wizard = vm.FullScreenWizard(screen, self.info())
            plan, confirmed = wizard.run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)
        self.assertEqual(wizard.values["vmid"], "500")
        self.assertEqual(wizard.values["profile"], "alpine")
        self.assertEqual(wizard.values["username"], "alpine")

    def test_too_small_terminal_cannot_accept_enter(self):
        screen = FakeScreen(["\n", curses.KEY_F10], height=12, width=40)
        with mock.patch.object(curses, "curs_set"), mock.patch.object(vm, "check_vmid_available") as check:
            plan, confirmed = vm.FullScreenWizard(screen, self.info()).run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)
        check.assert_not_called()
        self.assertIn("Terminal too small", " ".join(screen.text))

    def test_literal_end_key_sequence_does_not_navigate_back(self):
        class EscapeScreen(FakeScreen):
            def timeout(self, _):
                pass
        keys = self.to_review() + ["\x1b", "[", "4", "~", "\n", curses.KEY_F10]
        screen = EscapeScreen(keys, height=18, width=60)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        self.assertIsNotNone(plan)
        self.assertFalse(confirmed)
        self.assertEqual(plan["vmid"], 412)

    def test_review_requires_scroll_before_dry_run_can_finish(self):
        keys = self.to_review() + ["\n", curses.KEY_END, "\n"]
        screen = FakeScreen(keys, height=18, width=60)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        self.assertEqual(plan["vmid"], 412)
        self.assertFalse(confirmed)
        self.assertIn("Scroll to the bottom", " ".join(screen.text))

    def test_escape_from_confirmation_returns_to_review(self):
        keys = self.to_review() + [curses.KEY_END, "\n", "\x1b", curses.KEY_END, "\n", *"CREATE 412", "\n", curses.KEY_F10]
        screen = FakeScreen(keys)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info()).run()
        self.assertTrue(confirmed)
        self.assertEqual(plan["vmid"], 412)

    def test_decoded_f10_inside_raw_escape_sequence_cancels(self):
        class EscapeScreen(FakeScreen):
            def timeout(self, _):
                pass
        keys = self.to_review() + [curses.KEY_END, "\n", *"CREATE 412",
                                    "\x1b", "[", curses.KEY_F10, "\n"]
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(EscapeScreen(keys), self.info()).run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)

    def test_public_key_path_newline_cannot_inject_review_rows(self):
        class Frames(FakeScreen):
            def __init__(self, keys):
                super().__init__(keys, height=30, width=110)
                self.frames = []
            def erase(self):
                self.frames.append([])
            def addnstr(self, y, x, text, width, *args):
                self.frames[-1].append(str(text)[:width])
        screen = Frames(self.to_review() + [curses.KEY_END, "\n"])
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key\nINJECTED"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        self.assertEqual(plan["public_key"], "/root/key\nINJECTED")
        self.assertFalse(confirmed)
        self.assertIn(r"/root/key\nINJECTED", "".join(screen.frames[-1]))

    def test_nested_escape_does_not_swallow_f10(self):
        class EscapeScreen(FakeScreen):
            def timeout(self, _):
                pass
        keys = self.to_review() + [curses.KEY_END, "\n", *"CREATE 412",
                                    "\x1b", "[", "\x1b", "[", "2", "1", "~", "\n"]
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(EscapeScreen(keys), self.info()).run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)

    def test_long_unicode_public_key_path_is_fully_visible_in_review(self):
        class Frames(FakeScreen):
            def __init__(self, keys):
                super().__init__(keys, height=18, width=60)
                self.frames = []
            def erase(self):
                self.frames.append([])
            def addnstr(self, y, x, text, width, *args):
                self.frames[-1].append(str(text)[:width])
        screen = Frames(self.to_review() + [curses.KEY_END, "\n"])
        path = "/root/" + "界" * 15 + "/unique-suffix.pub"
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value=path), \
             mock.patch.object(curses, "curs_set"):
            vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        self.assertIn("unique-suffix.pub", "".join(screen.frames[-1]))

    def test_unicode_edit_cursor_tracks_visible_escaped_text(self):
        class CursorScreen(FakeScreen):
            def move(self, y, x):
                self.last_cursor = (y, x)
        screen = CursorScreen(["\n"])
        with mock.patch.object(curses, "curs_set"):
            result = vm.FullScreenWizard(screen, self.info()).edit("Key", "a界b", 0, lambda x: x)
        self.assertEqual(result, "a界b")
        self.assertIn(r"a\u754cb", screen.text)
        self.assertEqual(screen.last_cursor, (6, 12))

    def test_unicode_path_is_escaped_before_review_wrapping(self):
        info = self.info()
        keys = self.to_review() + [curses.KEY_END, "\n"]
        screen = FakeScreen(keys, height=18, width=60)
        path = "/root/" + "界" * 35 + "/key.pub"
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value=path), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, info, dry_run=True).run()
        self.assertEqual(plan["public_key"], path)
        self.assertFalse(confirmed)
        rendered = "".join(screen.text)
        self.assertNotIn("界", rendered)
        self.assertIn("\\u754c", rendered)

    def test_review_scroll_warning_clears_at_end(self):
        class Frames(FakeScreen):
            def __init__(self, keys, **kwargs):
                super().__init__(keys, **kwargs)
                self.frames = []
            def erase(self):
                self.frames.append([])
            def addnstr(self, y, x, text, width, *args):
                self.frames[-1].append(str(text)[:width])
        screen = Frames(self.to_review() + ["\n", curses.KEY_END, "\n"], height=18, width=60)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            vm.FullScreenWizard(screen, self.info(), dry_run=True).run()
        final_frame = " ".join(screen.frames[-1])
        self.assertIn("(end)", final_frame)
        self.assertNotIn("Scroll to the bottom", final_frame)

    def test_raw_f10_cancels_even_after_confirmation_was_typed(self):
        class EscapeScreen(FakeScreen):
            def timeout(self, _):
                pass
        keys = self.to_review() + [curses.KEY_END, "\n", *"CREATE 412", "\x1b", "[", "2", "1", "~", "\n"]
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(EscapeScreen(keys), self.info()).run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)

    def test_static_address_must_be_ipv4_cidr_not_dhcp(self):
        wizard = vm.FullScreenWizard(FakeScreen([]), self.info())
        for invalid in ("dhcp", "192.0.2.10", "2001:db8::1/64"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                wizard.validate("address", invalid)

    def test_escape_does_not_navigate_while_too_small(self):
        class ResizeScreen(FakeScreen):
            def get_wch(self):
                key = super().get_wch()
                if key == curses.KEY_RESIZE:
                    self.height, self.width = 30, 110
                return key
        screen = ResizeScreen(["\x1b", curses.KEY_RESIZE, curses.KEY_F10], height=12, width=40)
        with mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info()).run()
        self.assertIsNone(plan)
        self.assertFalse(confirmed)
        self.assertIn("Operating system", " ".join(screen.text))

    def test_create_confirmation_rejects_extra_whitespace(self):
        keys = self.to_review() + [curses.KEY_END, "\n", *"CREATE 412 ", "\n", "\x15", *"CREATE 412", "\n"]
        screen = FakeScreen(keys)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"):
            plan, confirmed = vm.FullScreenWizard(screen, self.info()).run()
        self.assertTrue(confirmed)
        self.assertEqual(plan["vmid"], 412)
        self.assertIn("Confirmation does not match", " ".join(screen.text))

    def test_create_requires_exact_confirmation_after_review(self):
        keys = self.to_review() + [curses.KEY_END, "\n", *"wrong", "\n", "\x15", *"CREATE 412", "\n"]
        screen = FakeScreen(keys)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"), \
             mock.patch.object(vm, "execute_plan") as execute:
            plan, confirmed = vm.FullScreenWizard(screen, self.info()).run()
        self.assertTrue(confirmed)
        self.assertEqual(plan["vmid"], 412)
        self.assertIn("Confirmation does not match", " ".join(screen.text))
        execute.assert_not_called()  # UI collects consent; the caller executes later.

    def test_terminal_initialization_error_is_reported_without_execution(self):
        with mock.patch.object(vm.sys, "argv", ["anvil", "--dry-run"]), \
             mock.patch.object(vm.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(vm.sys.stdout, "isatty", return_value=True), \
             mock.patch.object(vm, "require_proxmox"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm.curses, "wrapper", side_effect=curses.error("terminal unavailable")), \
             mock.patch.object(vm, "execute_plan") as execute:
            try:
                status = vm.main()
            except curses.error:
                self.fail("terminal initialization error escaped the CLI")
            self.assertEqual(status, 1)
            execute.assert_not_called()

    def test_main_uses_full_screen_and_dry_run_never_executes(self):
        plan = {"vmid": 412}
        with mock.patch.object(vm.sys, "argv", ["anvil", "--dry-run"]), \
             mock.patch.object(vm.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(vm.sys.stdout, "isatty", return_value=True), \
             mock.patch.object(vm, "require_proxmox"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm.curses, "wrapper", return_value=(plan, True)) as wrapper, \
             mock.patch.object(vm, "execute_plan") as execute:
            self.assertEqual(vm.main(), 0)
            wrapper.assert_called_once()
            execute.assert_not_called()

    def test_down_arrow_selects_alpine_in_fullscreen_dry_run(self):
        self.assertTrue(hasattr(vm, "FullScreenWizard"), "full-screen wizard is missing")
        info = {"node": "pve", "nextid": 412,
                "storages": [{"storage": "local-lvm", "avail": 100 * 1024 ** 3}],
                "bridges": ["vmbr0"]}
        keys = [curses.KEY_DOWN, "\n", "\n", *"demo", "\n", "\n", "\n", "\n",
                "\n", "\n", "\n", "\n", "\n", *"/root/key.pub", "\n", "\n",
                curses.KEY_END, "\n"]
        screen = FakeScreen(keys)
        with mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(curses, "curs_set"), \
             mock.patch.object(vm, "execute_plan") as execute:
            plan, confirmed = vm.FullScreenWizard(screen, info, dry_run=True).run()
        self.assertEqual(plan["profile"], "alpine")
        self.assertEqual(plan["username"], "alpine")
        self.assertFalse(confirmed)
        self.assertIn("Operating system", " ".join(screen.text))
        self.assertIn("Review", " ".join(screen.text))
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
