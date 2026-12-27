"""Actual curses CLI in an isolated PTY; no real Proxmox commands can run."""
import os
import pathlib
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
import fcntl
import termios
import struct
import signal

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "proxmox" / "cloud-init.py"


@unittest.skipUnless(os.name == "posix", "requires a POSIX pseudo-terminal")
class TerminalIntegrationTests(unittest.TestCase):
    def test_vt100_raw_f10_cancels_typed_confirmation(self):
        self.exercise_cli(dry_run=False)

    def test_vt100_dry_run_handles_resize_and_review(self):
        self.exercise_cli(dry_run=True)

    def exercise_cli(self, dry_run):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            bindir = root / "empty-bin"
            bindir.mkdir()
            marker = root / "execute-plan-called"
            # Import and exercise the real CLI entry point, but replace host
            # discovery and execution. PATH contains no real host binaries.
            driver = '''
import importlib.util, os, pathlib, sys
spec = importlib.util.spec_from_file_location("anvil", sys.argv[1])
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
vm.require_proxmox = lambda: None
vm.discover_host = lambda: {"node": "pve", "nextid": 412,
    "storages": [{"storage": "fake-store", "avail": 100 * 1024 ** 3}],
    "bridges": ["vmbr0"]}
vm.check_vmid_available = lambda unused: None
vm.validate_public_key = lambda path: path
vm.prepare_review_plan = lambda plan: dict(plan, public_key_bytes=b"fixture", public_key_sha256="a" * 64)
marker = sys.argv[2]
vm.execute_plan = lambda unused: pathlib.Path(marker).write_text("unexpected")
sys.argv = ["anvil"] + (["--dry-run"] if os.environ["ANVIL_DRY_RUN"] == "1" else [])
raise SystemExit(vm.main())
'''
            env = {"PATH": str(bindir), "TERM": "vt100", "TMPDIR": directory,
                   "LANG": "C.UTF-8", "HOME": directory, "ANVIL_DRY_RUN": "1" if dry_run else "0"}
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            proc = subprocess.Popen([sys.executable, "-c", driver, str(SCRIPT), str(marker)],
                                    stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
            os.close(slave)
            buffer = bytearray()

            def expect(text):
                target = text.encode()
                deadline = time.monotonic() + 6
                while target not in buffer:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                        self.fail("Timed out waiting for {!r}; output={!r}".format(text, bytes(buffer[-2000:])))
                    try:
                        chunk = os.read(master, 65536)
                    except OSError as error:
                        self.fail("Terminal closed waiting for {!r}: {}; output={!r}".format(text, error, bytes(buffer[-2000:])))
                    if not chunk:
                        self.fail("Terminal EOF waiting for {!r}".format(text))
                    buffer.extend(chunk)
                del buffer[:buffer.index(target) + len(target)]

            def send(data):
                os.write(master, data)

            try:
                expect("Operating system")
                send(b"\x1b[B\n"); expect("VM ID")
                send(b"\n"); expect("hostname")
                send(b"demo\n"); expect("CPU cores")
                send(b"\n"); expect("Memory (MiB)")
                send(b"\n"); expect("Disk size (GiB)")
                send(b"\n"); expect("VM disk storage")
                send(b"\n"); expect("Cloud-Init storage")
                send(b"\n"); expect("Network bridge")
                send(b"\n"); expect("VLAN tag")
                send(b"\n"); expect("IPv4 configuration")
                send(b"\n"); expect("SSH public-key")
                send(b"/root/key.pub\n"); expect("Cloud-Init username")
                send(b"\n"); expect("Review configuration")
                if dry_run:
                    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 18, 60, 0, 0))
                    os.kill(proc.pid, signal.SIGWINCH)
                    expect("more below")
                    send(b"\n"); expect("Scroll to the bottom")
                    send(b"\x1b[4~\n"); expect("Dry run: no VM created")
                else:
                    send(b"\x1b[4~\n"); expect("Type CREATE 412")
                    # A raw vt100 F10 must cancel even when the confirmation
                    # has already been typed and Enter is subsequently sent.
                    send(b"CREATE 412\x1b[21~\n")
                    expect("Cancelled; no VM created.")
                self.assertEqual(proc.wait(timeout=6), 0)
                self.assertFalse(marker.exists(), "execution callback unexpectedly ran")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=6)
                os.close(master)


if __name__ == "__main__":
    unittest.main()
