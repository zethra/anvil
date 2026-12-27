"""Repository layout for the Proxmox cloud-init helper."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ScriptLayoutTests(unittest.TestCase):
    def test_cloud_init_helper_lives_under_proxmox(self):
        script = ROOT / "proxmox" / "cloud-init.py"
        self.assertTrue(script.is_file(), "expected proxmox/cloud-init.py")
        self.assertFalse((ROOT / "scripts" / "proxmox-cloud-vm.py").exists())
        result = subprocess.run([sys.executable, str(script), "--list-os"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Debian 13", result.stdout)
        self.assertIn("Alpine", result.stdout)


if __name__ == "__main__":
    unittest.main()
