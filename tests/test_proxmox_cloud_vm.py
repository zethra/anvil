"""Regression tests for the Proxmox cloud-image VM helper."""
import os
import json
import pathlib
import subprocess
import sys
import unittest
import importlib.util
import hashlib
import io
import contextlib
import tempfile
import shutil
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "proxmox" / "cloud-init.py"
SPEC = importlib.util.spec_from_file_location("proxmox_cloud_vm", SCRIPT)
vm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vm)


def fixture_plan(plan):
    key = b"ssh-ed25519 fixture test\n"
    return dict(plan, public_key_bytes=key, public_key_sha256=hashlib.sha256(key).hexdigest())


class SafetyTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(vm, "prepare_review_plan", side_effect=fixture_plan)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cancelled_confirmation_never_executes(self):
        self.assertTrue(hasattr(vm, "confirm_and_execute"), "confirmation step missing")
        with mock.patch("builtins.input", return_value="no"), \
             mock.patch.object(vm, "execute_plan", create=True) as execute:
            self.assertFalse(vm.confirm_and_execute({"vmid": 412}, dry_run=False))
            execute.assert_not_called()

    def test_explicit_confirmation_executes_once(self):
        self.assertTrue(hasattr(vm, "confirm_and_execute"), "confirmation step missing")
        with mock.patch("builtins.input", return_value="CREATE 412"), \
             mock.patch.object(vm, "execute_plan", create=True) as execute:
            self.assertTrue(vm.confirm_and_execute({"vmid": 412}, dry_run=False))
            execute.assert_called_once_with({"vmid": 412})

    def test_review_displays_every_material_setting(self):
        self.assertTrue(hasattr(vm, "format_review"), "readable review is missing")
        plan = {"node": "pve", "profile": "alpine", "vmid": 412, "name": "demo",
                "cores": 2, "memory": 2048, "disk_gib": 8, "storage": "vm-disks",
                "cloudinit_storage": "vm-ci", "bridge": "vmbr0", "vlan": 123,
                "ipconfig": "ip=dhcp", "username": "alpine", "public_key": "/root/test.pub"}
        result = vm.format_review(plan)
        for expected in ("pve", "412", "Alpine", "demo", "2048", "8 GiB", "vm-disks",
                         "vm-ci", "vmbr0", "123", "ip=dhcp", "/root/test.pub", "stopped", "ciupgrade"):
            with self.subTest(expected=expected):
                self.assertIn(expected, result)

    def test_changed_storage_or_bridge_stops_before_vm_creation(self):
        self.assertTrue(hasattr(vm, "validate_target"), "target revalidation missing")
        plan = {"node": "pve", "storage": "local-lvm", "bridge": "vmbr0", "disk_gib": 8}
        with self.assertRaisesRegex(ValueError, "bridge"):
            vm.validate_target(plan, {"node": "pve", "bridges": ["vmbr1"],
                                      "storages": [{"storage": "local-lvm", "avail": 20 * 1024 ** 3}]})
        with self.assertRaisesRegex(ValueError, "storage"):
            vm.validate_target(plan, {"node": "pve", "bridges": ["vmbr0"],
                                      "storages": [{"storage": "local-lvm", "avail": 2 * 1024 ** 3}]})

    def test_cloudinit_storage_is_revalidated(self):
        plan = {"node": "pve", "storage": "vm-disks", "cloudinit_storage": "vm-ci",
                "bridge": "vmbr0", "disk_gib": 8}
        info = {"node": "pve", "bridges": ["vmbr0"],
                "storages": [{"storage": "vm-disks", "avail": 20 * 1024 ** 3}]}
        with self.assertRaisesRegex(ValueError, "Cloud-Init storage"):
            vm.validate_target(plan, info)
        info["storages"].append({"storage": "vm-ci", "avail": 2 * 1024 ** 3})
        vm.validate_target(plan, info)

    def test_api_requests_raw_machine_readable_values(self):
        result = subprocess.CompletedProcess([], 0, '[{"avail":1073741824}]', '')
        with mock.patch.object(vm.subprocess, "run", return_value=result) as run:
            data = vm.api_get("/nodes/pve/storage")
        args = run.call_args.args[0]
        self.assertIn("--human-readable", args)
        self.assertEqual(args[args.index("--human-readable") + 1], "0")
        self.assertEqual(data[0]["avail"], 1073741824)

    def test_existing_vmid_is_rejected(self):
        self.assertTrue(hasattr(vm, "check_vmid_available"), "VMID check missing")
        with mock.patch.object(vm, "api_get", create=True, return_value=[
                {"vmid": 412, "type": "lxc"}, {"vmid": 900, "type": "qemu"}]):
            with self.assertRaisesRegex(ValueError, "already"):
                vm.check_vmid_available(412)
            vm.check_vmid_available(413)

    def test_dry_run_off_proxmox_fails_closed_without_traceback(self):
        self.assertTrue(hasattr(vm, "require_proxmox"), "preflight missing")
        with mock.patch.object(vm.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "root"):
                vm.require_proxmox()

    def test_interactive_dry_run_uses_alpine_defaults_without_mutation(self):
        self.assertTrue(hasattr(vm, "interactive"), "interactive interface missing")
        info = {"node": "pve", "nextid": 412,
                "storages": [{"storage": "local-lvm", "avail": 100 * 1024 ** 3}],
                "bridges": ["vmbr0"]}
        answers = ["2", "", "test-vm", "", "", "", "", "", "", "", "", "/root/key.pub", ""]
        output = io.StringIO()
        with mock.patch("builtins.input", side_effect=answers), \
             contextlib.redirect_stdout(output), \
             mock.patch.object(vm, "discover_host", create=True, return_value=info), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(vm, "execute_plan") as execute:
            plan = vm.interactive(dry_run=True)
            self.assertEqual(plan["profile"], "alpine")
            self.assertEqual(plan["username"], "alpine")
            self.assertEqual(plan["ipconfig"], "ip=dhcp")
            for stage in ("1/6", "2/6", "3/6", "4/6", "5/6", "6/6"):
                self.assertIn(stage, output.getvalue())
            execute.assert_not_called()

    def test_interactive_can_choose_separate_cloudinit_storage(self):
        info = {"node": "pve", "nextid": 412,
                "storages": [{"storage": "disk-store", "avail": 100 * 1024 ** 3},
                             {"storage": "ci-store", "avail": 20 * 1024 ** 3}],
                "bridges": ["vmbr0"]}
        answers = ["1", "", "test-vm", "", "", "", "1", "2", "", "", "", "/root/key.pub", ""]
        with mock.patch("builtins.input", side_effect=answers), \
             mock.patch.object(vm, "discover_host", return_value=info), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(vm, "execute_plan") as execute:
            plan = vm.interactive(dry_run=True)
            self.assertEqual(plan["storage"], "disk-store")
            self.assertIn("cloudinit_storage", plan)
            self.assertEqual(plan["cloudinit_storage"], "ci-store")
            execute.assert_not_called()

    def test_insufficient_temporary_space_stops_before_download(self):
        plan = {"vmid": 412, "profile": "debian13"}
        with mock.patch.object(vm.shutil, "disk_usage", return_value=mock.Mock(free=5)), \
             mock.patch.object(vm, "download_image", side_effect=AssertionError("download should not occur")) as download, \
             mock.patch.object(vm, "run_checked") as run:
            with self.assertRaisesRegex(ValueError, "temporary"):
                vm.execute_plan(fixture_plan(plan))
            download.assert_not_called()
            run.assert_not_called()

    def test_bad_image_stops_before_any_qm_command(self):
        self.assertTrue(hasattr(vm, "execute_plan"), "execution step missing")
        plan = {"vmid": 412, "profile": "debian13"}
        with mock.patch.object(vm, "download_image", create=True), \
             mock.patch.object(vm, "verify_image", side_effect=ValueError("checksum")), \
             mock.patch.object(vm, "run_checked", create=True) as run:
            with self.assertRaisesRegex(ValueError, "checksum"):
                vm.execute_plan(fixture_plan(plan))
            run.assert_not_called()

    def test_execute_rechecks_storage_before_create(self):
        self.assertTrue(hasattr(vm, "validate_target"), "target revalidation missing")
        plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "node": "pve", "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                "name": "demo", "memory": 2048, "cores": 2, "username": "debian",
                "public_key": "/root/a.pub", "ipconfig": "ip=dhcp"}
        with mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry"), mock.patch.object(vm, "expand_staged_image"), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm, "validate_target", side_effect=ValueError("storage")) as validate, \
             mock.patch.object(vm, "run_checked") as run:
            with self.assertRaisesRegex(ValueError, "storage"):
                vm.execute_plan(fixture_plan(plan))
            validate.assert_called_once()
            run.assert_not_called()

    def test_success_message_does_not_claim_unverified_vm_state(self):
        plan = fixture_plan({"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "name": "demo", "memory": 2048, "cores": 2, "storage": "local-lvm",
                "bridge": "vmbr0", "vlan": None, "username": "debian", "public_key": "/root/a.pub",
                "ipconfig": "ip=dhcp"})
        output = io.StringIO()
        with mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry"), mock.patch.object(vm, "expand_staged_image"), \
             mock.patch.object(vm, "discover_host", return_value={}), mock.patch.object(vm, "validate_target"), \
             mock.patch.object(vm, "check_vmid_available"), mock.patch.object(vm, "run_checked"), \
             contextlib.redirect_stdout(output):
            vm.execute_plan(plan)
        self.assertIn("not verified", output.getvalue())
        self.assertNotIn("Created VM 412 (stopped)", output.getvalue())

    def test_interrupt_during_creation_reports_possible_partial_vm(self):
        plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "name": "demo", "memory": 2048, "cores": 2,
                "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                "username": "debian", "public_key": "/root/a.pub", "ipconfig": "ip=dhcp"}
        errors = io.StringIO()
        with mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry"), mock.patch.object(vm, "expand_staged_image"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm, "validate_target"), mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "run_checked", side_effect=KeyboardInterrupt), \
             contextlib.redirect_stderr(errors):
            with self.assertRaises(KeyboardInterrupt):
                vm.execute_plan(fixture_plan(plan))
        self.assertIn("412", errors.getvalue())
        self.assertIn("local-lvm", errors.getvalue())
        self.assertIn("may remain", errors.getvalue())

    def test_vm_failure_does_not_destroy_partial_vm(self):
        self.assertTrue(hasattr(vm, "execute_plan"), "execution step missing")
        plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "name": "demo", "memory": 2048, "cores": 2,
                "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                "username": "debian", "public_key": "/root/a.pub", "ipconfig": "ip=dhcp"}
        calls = []
        def fail_create(command):
            calls.append(command)
            raise subprocess.CalledProcessError(1, command)
        with mock.patch.object(vm, "download_image", create=True), \
             mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry", create=True), mock.patch.object(vm, "expand_staged_image"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm, "validate_target"), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "run_checked", create=True, side_effect=fail_create):
            with self.assertRaises(subprocess.CalledProcessError):
                vm.execute_plan(fixture_plan(plan))
        self.assertEqual([cmd[1] for cmd in calls], ["create"])
        self.assertFalse(any("destroy" in cmd for cmd in calls))

    def test_dry_run_never_executes(self):
        self.assertTrue(hasattr(vm, "confirm_and_execute"), "confirmation step missing")
        with mock.patch.object(vm, "execute_plan", create=True) as execute:
            self.assertFalse(vm.confirm_and_execute({"vmid": 412}, dry_run=True))
            execute.assert_not_called()


class ImageTests(unittest.TestCase):
    def test_post_resize_geometry_must_equal_requested_size(self):
        import inspect
        self.assertIn("require_exact", inspect.signature(vm.check_image_geometry).parameters)
        result = subprocess.CompletedProcess([], 0, '{"format":"qcow2","virtual-size":3221225472}', '')
        with mock.patch.object(vm.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(ValueError, "size|geometry"):
                vm.check_image_geometry("image", 8, require_exact=True)

    def test_staging_validation_checks_ancestors_root_first_without_following_links(self):
        self.assertTrue(hasattr(vm, "trusted_staging_parent"), "staging parent validation missing")
        with tempfile.TemporaryDirectory() as directory:
            parent = pathlib.Path(directory).resolve()
            original = pathlib.Path.lstat
            seen = []
            def observe(path):
                seen.append(path)
                return original(path)
            with mock.patch.object(pathlib.Path, "lstat", autospec=True, side_effect=observe):
                self.assertEqual(vm.trusted_staging_parent(str(parent)), str(parent))
            self.assertTrue(seen, "staging validation did not use lstat")
            self.assertEqual(seen[0], pathlib.Path("/"))
            self.assertEqual(seen[-1], parent)

    def test_staging_validation_rejects_replaced_symlink_and_untrusted_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = pathlib.Path(directory).resolve()
            target = parent / "target"
            target.mkdir()
            link = parent / "link"
            link.symlink_to(target)
            link_info = link.lstat()
            original = pathlib.Path.lstat
            actual_info = original(target)
            for bad_info in (link_info, mock.Mock(st_mode=actual_info.st_mode, st_uid=os.geteuid() + 1)):
                with self.subTest(mode=bad_info.st_mode, uid=bad_info.st_uid):
                    def replaced(path):
                        return bad_info if path == target else original(path)
                    with mock.patch.object(pathlib.Path, "lstat", autospec=True, side_effect=replaced):
                        with self.assertRaisesRegex(ValueError, "staging"):
                            vm.trusted_staging_parent(str(target))

    def test_untrusted_staging_directory_is_rejected(self):
        self.assertTrue(hasattr(vm, "trusted_staging_parent"), "staging parent validation missing")
        with tempfile.TemporaryDirectory() as directory:
            unsafe = pathlib.Path(directory) / "untrusted"
            unsafe.mkdir()
            unsafe.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "staging|temporary"):
                vm.trusted_staging_parent(str(unsafe))

    def test_failed_resize_or_post_resize_check_prevents_any_vm_creation(self):
        plan = fixture_plan({"vmid": 412, "profile": "debian13", "disk_gib": 8})
        for phase in ("resize", "postcheck"):
            with self.subTest(phase=phase), \
                 mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
                 mock.patch.object(vm, "check_image_geometry", side_effect=[None, ValueError("bad size")]
                                   if phase == "postcheck" else None) as geometry, \
                 mock.patch.object(vm, "expand_staged_image", side_effect=ValueError("resize failed")
                                   if phase == "resize" else None), \
                 mock.patch.object(vm, "run_checked") as run:
                with self.assertRaises(ValueError):
                    vm.execute_plan(plan)
                run.assert_not_called()
                if phase == "postcheck":
                    self.assertEqual(geometry.call_args_list[1].kwargs, {"require_exact": True})

    def test_staged_image_is_expanded_before_create(self):
        self.assertTrue(hasattr(vm, "expand_staged_image"), "staged image resize missing")
        with mock.patch.object(vm.subprocess, "run") as run:
            vm.expand_staged_image("/safe/image.qcow2", 8)
        run.assert_called_once_with(["qemu-img", "resize", "-f", "qcow2", "/safe/image.qcow2", "8G"], check=True)

    def test_download_stops_on_oversize_response(self):
        response = io.BytesIO(b"oversize")
        opener = mock.Mock()
        opener.open.return_value = response
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(vm, "build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "size"):
                vm.download_image({"url": "https://example.com/image", "download_bytes": 3},
                                  pathlib.Path(directory) / "x")

    def test_download_rejects_http_source(self):
        self.assertTrue(hasattr(vm, "download_image"), "image downloader missing")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                vm.download_image({"url": "http://example.com/image"}, pathlib.Path(directory) / "x")

    def test_image_geometry_rejects_backing_file_and_oversized_disk(self):
        self.assertTrue(hasattr(vm, "check_image_geometry"), "geometry check missing")
        for data in [
                '{"format":"qcow2","virtual-size":3221225472,"backing-filename":"other"}',
                '{"format":"qcow2","virtual-size":10737418240}',
                '{"format":"raw","virtual-size":100}']:
            result = subprocess.CompletedProcess([], 0, data, "")
            with self.subTest(data=data), mock.patch.object(vm.subprocess, "run", return_value=result):
                with self.assertRaises(ValueError):
                    vm.check_image_geometry("image", 8)

    def test_rejects_encrypted_and_external_data_file_images(self):
        images = [
            '{"format":"qcow2","virtual-size":100,"encrypted":true}',
            '{"format":"qcow2","virtual-size":100,"format-specific":{"data":{"data-file":"other"}}}',
        ]
        for data in images:
            result = subprocess.CompletedProcess([], 0, data, "")
            with self.subTest(data=data), mock.patch.object(vm.subprocess, "run", return_value=result):
                with self.assertRaises(ValueError):
                    vm.check_image_geometry("image", 8)

    def test_checksum_mismatch_aborts_before_import(self):
        self.assertTrue(hasattr(vm, "verify_image"), "image verifier missing")
        with tempfile.TemporaryDirectory() as directory:
            image = pathlib.Path(directory) / "image.qcow2"
            image.write_bytes(b"trusted image")
            vm.verify_image(image, hashlib.sha512(b"trusted image").hexdigest())
            with self.assertRaisesRegex(ValueError, "checksum"):
                vm.verify_image(image, hashlib.sha512(b"other image").hexdigest())


class ValidationTests(unittest.TestCase):
    def test_key_snapshot_rejects_unicode_line_separators_and_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "key.pub"
            for content in ("ssh-ed25519 AAAAfirst comment\u2028ssh-rsa AAAAother\n",
                            "ssh-ed25519 AAAAfirst comment\x00hidden\n"):
                with self.subTest(content=repr(content)):
                    path.write_text(content, encoding="utf-8")
                    with mock.patch.object(vm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                        with self.assertRaisesRegex(ValueError, "ASCII|control"):
                            vm.read_validated_public_key(str(path))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required")
    def test_fullscreen_review_and_create_use_same_real_public_key(self):
        import curses
        from test_fullscreen_ui import FakeScreen
        with tempfile.TemporaryDirectory() as directory:
            key = pathlib.Path(directory) / "ephemeral"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                           check=True, capture_output=True)
            public_key = key.with_suffix(".pub")
            approved_bytes = public_key.read_bytes()
            digest = hashlib.sha256(approved_bytes).hexdigest()
            info = {"node": "pve", "nextid": 412,
                    "storages": [{"storage": "local-lvm", "avail": 100 * 1024 ** 3}],
                    "bridges": ["vmbr0"]}
            keys = (["\n", "\n", *"demo", "\n", "\n", "\n", "\n", "\n", "\n", "\n", "\n", "\n"]
                    + list(str(public_key)) + ["\n", "\n", curses.KEY_END, "\n"]
                    + list("CREATE 412") + ["\n"])
            screen = FakeScreen(keys)
            with mock.patch.object(vm, "check_vmid_available"), mock.patch.object(curses, "curs_set"):
                plan, confirmed = vm.FullScreenWizard(screen, info).run()
            self.assertTrue(confirmed)
            self.assertIn(digest, "".join(screen.text))
            self.assertEqual(plan["public_key_sha256"], digest)
            public_key.write_text("changed after approval\n")
            imported = []
            def capture(command):
                imported.append(pathlib.Path(command[command.index("--sshkeys") + 1]).read_bytes())
            with mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
                 mock.patch.object(vm, "check_image_geometry"), mock.patch.object(vm, "expand_staged_image"), \
                 mock.patch.object(vm, "discover_host", return_value={}), mock.patch.object(vm, "validate_target"), \
                 mock.patch.object(vm, "check_vmid_available"), mock.patch.object(vm, "run_checked", side_effect=capture):
                vm.execute_plan(plan)
            self.assertEqual(imported, [approved_bytes])

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required")
    def test_generated_real_key_is_validated_and_snapshotted(self):
        with tempfile.TemporaryDirectory() as directory:
            key = pathlib.Path(directory) / "ephemeral"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                           check=True, capture_output=True)
            public_key = key.with_suffix(".pub")
            plan = vm.prepare_review_plan({"public_key": str(public_key)})
            self.assertEqual(plan["public_key_bytes"], public_key.read_bytes())
            self.assertEqual(plan["public_key_sha256"], hashlib.sha256(public_key.read_bytes()).hexdigest())

    def test_missing_or_tampered_key_snapshot_never_downloads_or_creates(self):
        base = {"vmid": 412, "profile": "debian13"}
        cases = [base, dict(base, public_key_bytes=b"old", public_key_sha256="0" * 64)]
        for plan in cases:
            with self.subTest(plan=plan), mock.patch.object(vm, "download_image") as download, \
                 mock.patch.object(vm, "run_checked") as run:
                with self.assertRaisesRegex(ValueError, "snapshot"):
                    vm.execute_plan(plan)
                download.assert_not_called()
                run.assert_not_called()

    def test_validated_key_snapshot_is_not_reread_after_path_replacement(self):
        self.assertTrue(hasattr(vm, "read_validated_public_key"), "key snapshot reader missing")
        with tempfile.TemporaryDirectory() as directory:
            key_path = pathlib.Path(directory) / "key.pub"
            original = b"ssh-ed25519 AAAAfirst example\n"
            replacement = b"ssh-ed25519 AAAAother example\n"
            key_path.write_bytes(original)
            def replace_after_read(*args, **kwargs):
                key_path.write_bytes(replacement)
                return subprocess.CompletedProcess(args, 0, "valid", "")
            with mock.patch.object(vm.subprocess, "run", side_effect=replace_after_read):
                resolved, snapshot = vm.read_validated_public_key(str(key_path))
            self.assertEqual(resolved, str(key_path.resolve()))
            self.assertEqual(snapshot, original)
            self.assertEqual(key_path.read_bytes(), replacement)

    def test_execute_uses_approved_key_snapshot_even_if_original_changes(self):
        self.assertTrue(hasattr(vm, "prepare_review_plan"), "review key binding missing")
        with tempfile.TemporaryDirectory() as directory:
            key_path = pathlib.Path(directory) / "key.pub"
            original = b"ssh-ed25519 AAAAfirst example\n"
            key_path.write_bytes(original)
            plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                    "node": "pve", "name": "demo", "memory": 2048, "cores": 2,
                    "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                    "username": "debian", "public_key": str(key_path), "ipconfig": "ip=dhcp"}
            with mock.patch.object(vm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                approved = vm.prepare_review_plan(plan)
            self.assertEqual(approved["public_key_sha256"], hashlib.sha256(original).hexdigest())
            captured = []
            def capture(command):
                staged = pathlib.Path(command[command.index("--sshkeys") + 1])
                captured.append(staged.read_bytes())
                self.assertNotEqual(staged, key_path)
            def replace_during_download(profile, target):
                key_path.write_bytes(b"ssh-ed25519 AAAAother example\n")
            with mock.patch.object(vm, "download_image", side_effect=replace_during_download), \
                 mock.patch.object(vm, "verify_image"), mock.patch.object(vm, "check_image_geometry"), \
                 mock.patch.object(vm, "expand_staged_image"), mock.patch.object(vm, "discover_host", return_value={}), \
                 mock.patch.object(vm, "validate_target"), mock.patch.object(vm, "check_vmid_available"), \
                 mock.patch.object(vm, "run_checked", side_effect=capture):
                vm.execute_plan(approved)
            self.assertEqual(captured, [original])

    def test_private_key_is_rejected_before_any_validation_command(self):
        self.assertTrue(hasattr(vm, "validate_public_key"), "public key validation missing")
        with tempfile.TemporaryDirectory() as directory:
            private = pathlib.Path(directory) / "private"
            private.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-public-key\n")
            with mock.patch.object(vm.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "public"):
                    vm.validate_public_key(str(private))
                run.assert_not_called()

    def test_bad_second_public_key_is_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = pathlib.Path(directory) / "keys.pub"
            key_path.write_text("ssh-ed25519 AAAAfirst user\nssh-ed25519 AAAAbad other\n")
            results = [subprocess.CompletedProcess([], 0, "ok", ""),
                       subprocess.CompletedProcess([], 1, "", "bad")]
            with mock.patch.object(vm.subprocess, "run", side_effect=results) as run:
                with self.assertRaisesRegex(ValueError, "public key"):
                    vm.validate_public_key(str(key_path))
                self.assertEqual(run.call_count, 2)

    def test_hostname_validation_rejects_invalid_and_accepts_valid(self):
        self.assertTrue(hasattr(vm, "valid_hostname"), "hostname validator missing")
        self.assertTrue(vm.valid_hostname("my-vm-01"))
        for value in ("", "-start", "end-", "UPPER", "a.b", "bad name", "x" * 64):
            with self.subTest(value=value):
                self.assertFalse(vm.valid_hostname(value))

    def test_ipv4_network_validation_rejects_invalid_gateway_and_cidr(self):
        self.assertTrue(hasattr(vm, "make_ipconfig"), "network validator missing")
        self.assertEqual(vm.make_ipconfig("dhcp", ""), "ip=dhcp")
        self.assertEqual(vm.make_ipconfig("192.0.2.9/24", "192.0.2.1"),
                         "ip=192.0.2.9/24,gw=192.0.2.1")
        for addr, gw in [("192.0.2.9", ""), ("1.2.3.4/24", "bad"),
                         ("dhcp", "192.0.2.1"), ("2001:db8::1/64", "")]:
            with self.subTest(addr=addr, gw=gw):
                with self.assertRaises(ValueError):
                    vm.make_ipconfig(addr, gw)


class FakeHostIntegrationTests(unittest.TestCase):
    def test_confirmed_wizard_runs_only_expected_fake_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            log = root / "qm.jsonl"
            scripts = {
                "pvesh": '''import json, sys
path = sys.argv[2]
data = {
    "/nodes": [{"node": "pve", "status": "online"}],
    "/nodes/pve/storage": [{"storage": "test-store", "avail": 50000000000, "content": "images", "active": 1}],
    "/nodes/pve/network": [{"iface": "vmbr0", "type": "bridge", "active": 1}],
    "/cluster/nextid": 412,
    "/cluster/resources": [],
}
print(json.dumps(data[path]))
''',
                "qemu-img": '''import json, os, pathlib, sys
state = pathlib.Path(os.environ["QEMU_TEST_STATE"])
if sys.argv[1] == "info":
    size = int(state.read_text()) if state.exists() else 3221225472
    print(json.dumps({"format": "qcow2", "virtual-size": size}))
elif sys.argv[1] == "resize" and sys.argv[-1].endswith("G"):
    state.write_text(str(int(sys.argv[-1][:-1]) * 1024 ** 3))
else:
    sys.exit(2)
''',
                "qm": '''import json, os, sys
with open(os.environ["ANVIL_TEST_LOG"], "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
''',
            }
            for name, contents in scripts.items():
                file = bindir / name
                file.write_text("#!" + sys.executable + "\n" + contents)
                file.chmod(0o700)
            answers = ["1", "", "demo", "", "", "", "", "", "", "", "", "/root/key.pub", "", "CREATE 412"]
            # Never allow an unavailable fake to fall through to a real host binary.
            environment = {"PATH": str(bindir), "ANVIL_TEST_LOG": str(log),
                           "QEMU_TEST_STATE": str(root / "qemu-size")}
            with mock.patch.dict(os.environ, environment), \
                 mock.patch("builtins.input", side_effect=answers), \
                 mock.patch.object(vm.socket, "gethostname", return_value="pve"), \
                 mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
                 mock.patch.object(vm, "prepare_review_plan", side_effect=fixture_plan), \
                 mock.patch.object(vm, "download_image", side_effect=lambda _, path: path.write_bytes(b"fixture")), \
                 mock.patch.object(vm, "verify_image"), \
                 contextlib.redirect_stdout(io.StringIO()):
                plan = vm.interactive(dry_run=False)
            commands = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(plan["vmid"], 412)
            self.assertEqual([command[0] for command in commands], ["create"])
            self.assertIn("test-store:cloudinit", commands[0])
            self.assertFalse(any("start" in command or "destroy" in command for command in commands))


class CommandTests(unittest.TestCase):
    def test_create_is_one_mutation_with_all_approved_configuration(self):
        plan = {"vmid": 412, "name": "demo", "memory": 2048, "cores": 2,
                "storage": "vm-disks", "cloudinit_storage": "vm-configs",
                "bridge": "vmbr0", "vlan": 100, "disk_gib": 8,
                "username": "debian", "public_key": "/root/test.pub", "ipconfig": "ip=dhcp"}
        commands = vm.build_commands(plan, "/tmp/image.qcow2")
        self.assertEqual(len(commands), 1, "separate VMID mutations permit replacement races")
        command = commands[0]
        self.assertEqual(command[:3], ["qm", "create", "412"])
        self.assertIn("vm-disks:0,import-from=/tmp/image.qcow2", command)
        self.assertIn("vm-configs:cloudinit", command)
        self.assertIn("--sshkeys", command)
        self.assertNotIn("--force", command)
        self.assertNotIn("--start", command)

    def test_different_storage_for_cloudinit_is_used(self):
        plan = {"vmid": 412, "name": "demo", "memory": 2048, "cores": 2,
                "storage": "vm-disks", "cloudinit_storage": "vm-configs",
                "bridge": "vmbr0", "vlan": None, "disk_gib": 8,
                "username": "debian", "public_key": "/root/test.pub", "ipconfig": "ip=dhcp"}
        commands = vm.build_commands(plan, "/tmp/image.qcow2")
        self.assertIn("vm-configs:cloudinit", commands[0])
        self.assertIn("vm-disks:0,import-from=/tmp/image.qcow2", commands[0])

    def test_commands_create_but_do_not_start_or_overwrite(self):
        plan = {"vmid": 412, "name": "demo", "memory": 2048,
                "cores": 2, "storage": "local-lvm", "bridge": "vmbr0",
                "vlan": None, "disk_gib": 8, "username": "debian",
                "public_key": "/root/test.pub", "ipconfig": "ip=dhcp"}
        self.assertTrue(hasattr(vm, "build_commands"), "command builder is missing")
        commands = vm.build_commands(plan, "/tmp/image.qcow2")
        self.assertEqual(commands[0][:3], ["qm", "create", "412"])
        self.assertIn("--ciupgrade", commands[0])
        self.assertEqual(commands[0][commands[0].index("--ciupgrade") + 1], "0")
        self.assertIn("order=scsi0", commands[0])
        self.assertFalse(any("--force" in cmd or "start" in cmd or "destroy" in cmd for cmd in commands))


class ProfileCLITests(unittest.TestCase):
    def test_list_os_reports_initial_profiles_without_proxmox(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--list-os"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Debian 13", result.stdout)
        self.assertIn("Alpine", result.stdout)


if __name__ == "__main__":
    unittest.main()
