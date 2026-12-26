"""Regression tests for the Proxmox cloud-image VM helper."""
import pathlib
import subprocess
import sys
import unittest
import importlib.util
import hashlib
import io
import tempfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "proxmox-cloud-vm.py"
SPEC = importlib.util.spec_from_file_location("proxmox_cloud_vm", SCRIPT)
vm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vm)


class SafetyTests(unittest.TestCase):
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

    def test_changed_storage_or_bridge_stops_before_vm_creation(self):
        self.assertTrue(hasattr(vm, "validate_target"), "target revalidation missing")
        plan = {"node": "pve", "storage": "local-lvm", "bridge": "vmbr0", "disk_gib": 8}
        with self.assertRaisesRegex(ValueError, "bridge"):
            vm.validate_target(plan, {"node": "pve", "bridges": ["vmbr1"],
                                      "storages": [{"storage": "local-lvm", "avail": 20 * 1024 ** 3}]})
        with self.assertRaisesRegex(ValueError, "storage"):
            vm.validate_target(plan, {"node": "pve", "bridges": ["vmbr0"],
                                      "storages": [{"storage": "local-lvm", "avail": 2 * 1024 ** 3}]})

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
        answers = ["2", "", "test-vm", "", "", "", "", "", "", "", "/root/key.pub", ""]
        with mock.patch("builtins.input", side_effect=answers), \
             mock.patch.object(vm, "discover_host", create=True, return_value=info), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "validate_public_key", return_value="/root/key.pub"), \
             mock.patch.object(vm, "execute_plan") as execute:
            plan = vm.interactive(dry_run=True)
            self.assertEqual(plan["profile"], "alpine")
            self.assertEqual(plan["username"], "alpine")
            self.assertEqual(plan["ipconfig"], "ip=dhcp")
            execute.assert_not_called()

    def test_bad_image_stops_before_any_qm_command(self):
        self.assertTrue(hasattr(vm, "execute_plan"), "execution step missing")
        plan = {"vmid": 412, "profile": "debian13"}
        with mock.patch.object(vm, "download_image", create=True), \
             mock.patch.object(vm, "verify_image", side_effect=ValueError("checksum")), \
             mock.patch.object(vm, "run_checked", create=True) as run:
            with self.assertRaisesRegex(ValueError, "checksum"):
                vm.execute_plan(plan)
            run.assert_not_called()

    def test_execute_rechecks_storage_before_create(self):
        self.assertTrue(hasattr(vm, "validate_target"), "target revalidation missing")
        plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "node": "pve", "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                "name": "demo", "memory": 2048, "cores": 2, "username": "debian",
                "public_key": "/root/a.pub", "ipconfig": "ip=dhcp"}
        with mock.patch.object(vm, "download_image"), mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry"), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "discover_host", return_value={}), \
             mock.patch.object(vm, "validate_target", side_effect=ValueError("storage")) as validate, \
             mock.patch.object(vm, "run_checked") as run:
            with self.assertRaisesRegex(ValueError, "storage"):
                vm.execute_plan(plan)
            validate.assert_called_once()
            run.assert_not_called()

    def test_vm_failure_does_not_destroy_partial_vm(self):
        self.assertTrue(hasattr(vm, "execute_plan"), "execution step missing")
        plan = {"vmid": 412, "profile": "debian13", "disk_gib": 8,
                "name": "demo", "memory": 2048, "cores": 2,
                "storage": "local-lvm", "bridge": "vmbr0", "vlan": None,
                "username": "debian", "public_key": "/root/a.pub", "ipconfig": "ip=dhcp"}
        calls = []
        def fail_second(command):
            calls.append(command)
            if command[1] == "set":
                raise subprocess.CalledProcessError(1, command)
        with mock.patch.object(vm, "download_image", create=True), \
             mock.patch.object(vm, "verify_image"), \
             mock.patch.object(vm, "check_image_geometry", create=True), \
             mock.patch.object(vm, "check_vmid_available"), \
             mock.patch.object(vm, "run_checked", create=True, side_effect=fail_second):
            with self.assertRaises(subprocess.CalledProcessError):
                vm.execute_plan(plan)
        self.assertEqual([cmd[1] for cmd in calls], ["create", "set"])
        self.assertFalse(any("destroy" in cmd for cmd in calls))

    def test_dry_run_never_executes(self):
        self.assertTrue(hasattr(vm, "confirm_and_execute"), "confirmation step missing")
        with mock.patch.object(vm, "execute_plan", create=True) as execute:
            self.assertFalse(vm.confirm_and_execute({"vmid": 412}, dry_run=True))
            execute.assert_not_called()


class ImageTests(unittest.TestCase):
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

    def test_checksum_mismatch_aborts_before_import(self):
        self.assertTrue(hasattr(vm, "verify_image"), "image verifier missing")
        with tempfile.TemporaryDirectory() as directory:
            image = pathlib.Path(directory) / "image.qcow2"
            image.write_bytes(b"trusted image")
            vm.verify_image(image, hashlib.sha512(b"trusted image").hexdigest())
            with self.assertRaisesRegex(ValueError, "checksum"):
                vm.verify_image(image, hashlib.sha512(b"other image").hexdigest())


class ValidationTests(unittest.TestCase):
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


class CommandTests(unittest.TestCase):
    def test_commands_create_but_do_not_start_or_overwrite(self):
        plan = {"vmid": 412, "name": "demo", "memory": 2048,
                "cores": 2, "storage": "local-lvm", "bridge": "vmbr0",
                "vlan": None, "disk_gib": 8, "username": "debian",
                "public_key": "/root/test.pub", "ipconfig": "ip=dhcp"}
        self.assertTrue(hasattr(vm, "build_commands"), "command builder is missing")
        commands = vm.build_commands(plan, "/tmp/image.qcow2")
        self.assertEqual(commands[0][:3], ["qm", "create", "412"])
        self.assertIn("--ciupgrade", commands[1])
        self.assertEqual(commands[1][commands[1].index("--ciupgrade") + 1], "0")
        self.assertIn("order=scsi0", commands[1])
        self.assertEqual(commands[-1], ["qm", "resize", "412", "scsi0", "8G"])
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
