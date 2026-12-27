"""Exercise GitHub README commands with fakes, never a Proxmox host."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReadmeCommandTests(unittest.TestCase):
    def test_github_commands_use_private_staging_and_isolated_python(self):
        text = (ROOT / "proxmox" / "README.md").read_text()
        blocks = [block for block in re.findall(r"```sh\n(.*?)\n```", text, re.S)
                  if "raw.githubusercontent.com" in block]
        self.assertEqual(len(blocks), 2)
        for block in blocks:
            with self.subTest(block=block):
                self.assertIn("mktemp -d", block)
                self.assertIn('python3 -I "$script"', block)
                self.assertEqual(subprocess.run(["/bin/sh", "-n", "-c", block]).returncode, 0)

    def test_github_commands_fail_closed_and_clean_up(self):
        text = (ROOT / "proxmox" / "README.md").read_text()
        blocks = [block for block in re.findall(r"```sh\n(.*?)\n```", text, re.S)
                  if "raw.githubusercontent.com" in block]
        self.assertEqual(len(blocks), 2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir, tempdir = root / "bin", root / "tmp"
            bindir.mkdir()
            tempdir.mkdir()
            for name in ("mktemp", "rm"):
                (bindir / name).symlink_to(shutil.which(name))
            (bindir / "curl").write_text(
                '#!/bin/sh\nprintf "curl\\n" >> "$TEST_LOG"\n'
                '[ "$FAIL_CURL" = 1 ] && exit 22\n'
                'while [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then shift; out="$1"; fi; shift; done\n'
                'printf fixture > "$out"\n')
            (bindir / "python3").write_text(
                '#!/bin/sh\n[ "$1" = -I ] || exit 8\n[ -f "$2" ] || exit 9\n'
                'printf "python arg3=%s\\n" "${3-}" >> "$TEST_LOG"\n')
            for name in ("curl", "python3"):
                (bindir / name).chmod(0o700)
            log = root / "events"
            for index, block in enumerate(blocks):
                for failed in (False, True):
                    with self.subTest(index=index, failed=failed):
                        log.unlink(missing_ok=True)
                        env = {"PATH": str(bindir), "TMPDIR": str(tempdir),
                               "TEST_LOG": str(log), "FAIL_CURL": "1" if failed else "0"}
                        result = subprocess.run(["/bin/sh", "-c", block], env=env,
                                                capture_output=True, text=True, timeout=10)
                        events = log.read_text().splitlines()
                        self.assertEqual(result.returncode == 0, not failed, result.stderr)
                        self.assertEqual(any(line.startswith("python") for line in events), not failed)
                        if not failed:
                            self.assertEqual(events[-1], "python arg3=" + ("--dry-run" if index == 0 else ""))
                        self.assertEqual(list(tempdir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
