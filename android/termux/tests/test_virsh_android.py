import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "virsh-android.py"

NAT_XML = """<network>
  <name>default</name>
  <forward mode='nat'/>
  <bridge name='virbr0' stp='on' delay='0'/>
  <ip address='192.168.122.1' netmask='255.255.255.0'/>
</network>"""

BRIDGE_XML = """<network>
  <name>lan</name>
  <forward mode='bridge'/>
  <bridge name='br0'/>
</network>"""


class VirshAndroidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = os.environ.copy()
        self.env["VIRSH_ANDROID_STATE_DIR"] = self.tmp.name
        self.xml = Path(self.tmp.name) / "network.xml"
        self.xml.write_text(NAT_XML, encoding="utf-8")
        self.disk = Path(self.tmp.name) / "guest.qcow2"
        self.disk.write_bytes(b"test-disk")
        self.domain_xml = Path(self.tmp.name) / "guest.xml"
        self.domain_xml.write_text(f"""<domain type='qemu'>
  <name>test-guest</name>
  <memory unit='MiB'>256</memory>
  <vcpu>2</vcpu>
  <os><type arch='aarch64' machine='virt'>hvm</type></os>
  <devices>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file='{self.disk}'/>
      <target dev='vda' bus='virtio'/>
    </disk>
    <interface type='network'>
      <source network='default'/>
      <model type='virtio'/>
    </interface>
  </devices>
</domain>""", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=self.env, text=True, capture_output=True, check=False
        )

    def test_net_create_and_list(self):
        result = self.run_cli("--connect", "qemu:///system", "net-create", str(self.xml))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("QEMU user-mode profile", result.stdout)
        listing = self.run_cli("net-list", "--all")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn("default", listing.stdout)
        self.assertIn("qemu-user", listing.stdout)

    def test_qemu_args_are_machine_readable(self):
        created = self.run_cli("net-create", str(self.xml))
        self.assertEqual(created.returncode, 0, created.stderr)
        result = self.run_cli("net-qemu-args", "default", "virtio")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"user,id=umbrel_default"', result.stdout)
        self.assertIn('"virtio-net-pci,netdev=umbrel_default"', result.stdout)

    def test_bridge_forwarding_is_rejected(self):
        self.xml.write_text(BRIDGE_XML, encoding="utf-8")
        result = self.run_cli("net-create", str(self.xml))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported", result.stderr)

    def test_destroy_then_undefine(self):
        created = self.run_cli("net-create", str(self.xml))
        self.assertEqual(created.returncode, 0, created.stderr)
        destroyed = self.run_cli("net-destroy", "default")
        self.assertEqual(destroyed.returncode, 0, destroyed.stderr)
        undefined = self.run_cli("net-undefine", "default")
        self.assertEqual(undefined.returncode, 0, undefined.stderr)
        listing = self.run_cli("net-list", "--all")
        self.assertNotIn("default", listing.stdout)

    def test_define_list_and_domain_metadata(self):
        result = self.run_cli("define", str(self.domain_xml))
        self.assertEqual(result.returncode, 0, result.stderr)
        listing = self.run_cli("list", "--all")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn("test-guest", listing.stdout)
        state = self.run_cli("domstate", "test-guest")
        self.assertEqual(state.returncode, 0, state.stderr)
        self.assertIn("shut off", state.stdout)
        info = self.run_cli("dominfo", "test-guest")
        self.assertEqual(info.returncode, 0, info.stderr)
        self.assertIn("256 MiB", info.stdout)

    def test_domain_qemu_argv_uses_user_network(self):
        network = self.run_cli("net-create", str(self.xml))
        self.assertEqual(network.returncode, 0, network.stderr)
        defined = self.run_cli("define", str(self.domain_xml))
        self.assertEqual(defined.returncode, 0, defined.stderr)
        env = self.env.copy()
        env["VIRSH_ANDROID_QEMU"] = "/bin/true"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "dom-qemu-argv", "test-guest"],
            env=env, text=True, capture_output=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"user,id=net0"', result.stdout)
        self.assertIn("virtio-net-pci,netdev=net0", result.stdout)
        self.assertIn(str(self.disk), result.stdout)

    def test_domain_rejects_missing_disk(self):
        self.domain_xml.write_text(self.domain_xml.read_text().replace(str(self.disk), str(self.disk) + ".missing"), encoding="utf-8")
        defined = self.run_cli("define", str(self.domain_xml))
        self.assertEqual(defined.returncode, 0, defined.stderr)
        env = self.env.copy()
        env["VIRSH_ANDROID_QEMU"] = "/bin/true"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "dom-qemu-argv", "test-guest"],
            env=env, text=True, capture_output=True, check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("disk image does not exist", result.stderr)

    def test_unknown_domain_command_is_not_fake_success(self):
        result = self.run_cli("start", "my-vm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not defined", result.stderr)


if __name__ == "__main__":
    unittest.main()
