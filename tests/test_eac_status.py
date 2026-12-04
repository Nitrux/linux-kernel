#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import gzip
import hashlib
import importlib.util
import json
import lzma
from pathlib import Path
import runpy
import struct
import subprocess
import tempfile
import unittest

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/nitrux-eac-status"))
Checks, verify_module = MODULE["Checks"], MODULE["verify_module"]


class BootChecksTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.checks = Checks(self.root, release="7.3.5-nitrux")

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, name, value):
        path = self.root / name.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else value.encode())

    def test_firmware_requires_secure_boot_and_exits_setup_mode(self):
        for name, state in [("SecureBoot", 1), ("SetupMode", 0)]:
            self.write(f"/sys/firmware/efi/efivars/{name}-{MODULE['GUID']}", b"\x07\0\0\0" + bytes([state]))
        self.checks.firmware()
        self.write(f"/sys/firmware/efi/efivars/SecureBoot-{MODULE['GUID']}", b"\x07\0\0\0\0")
        with self.assertRaises(ValueError):
            self.checks.firmware()

    def kernel_fixture(self):
        arguments = " ".join(f"{key}={value}" for key, value in MODULE["REQUIRED"].items())
        self.write("/proc/cmdline", arguments + " intel_iommu=on lsm=capability,landlock,lockdown,yama,integrity,apparmor,bpf")
        self.write("/proc/cpuinfo", "vendor_id : GenuineIntel")
        self.write("/sys/kernel/security/lsm", "capability,landlock,lockdown,yama,integrity,apparmor,bpf")
        self.write("/sys/kernel/security/lockdown", "none [integrity] confidentiality")
        self.write("/sys/module/module/parameters/sig_enforce", "Y")
        self.write("/proc/sys/kernel/kexec_load_disabled", "1")
        self.write("/sys/kernel/btf/vmlinux", b"btf")
        self.write("/boot/config-7.3.5-nitrux", "\n".join("CONFIG_" + symbol + "=y" for symbol in
                   ["MODULE_SIG", "MODULE_SIG_ALL", "BPF_LSM", "SECURITY_LOCKDOWN_LSM"]))

    def test_running_profile_and_duplicate_option_override(self):
        self.kernel_fixture()
        self.checks.kernel()
        self.write("/proc/cmdline", self.checks.text("/proc/cmdline") + " module.sig_enforce=0")
        with self.assertRaises(ValueError):
            self.checks.kernel()

    def test_missing_apparmor_is_rejected(self):
        self.kernel_fixture()
        self.write("/sys/kernel/security/lsm", "lockdown,integrity,bpf")
        with self.assertRaises(ValueError):
            self.checks.kernel()

    def test_initramfs_acpi_overrides_are_rejected(self):
        self.kernel_fixture()
        self.write("/boot/config-7.3.5-nitrux", self.checks.text("/boot/config-7.3.5-nitrux") + "\nCONFIG_ACPI_TABLE_UPGRADE=y")
        with self.assertRaises(ValueError):
            self.checks.kernel()

    def test_iommu_translation_and_bypass(self):
        self.write("/sys/kernel/iommu_groups/1/type", "DMA")
        self.checks.iommu()
        self.write("/sys/kernel/iommu_groups/2/type", "identity")
        with self.assertRaises(ValueError):
            self.checks.iommu()

    def test_pending_mok_is_not_enrolled(self):
        self.checks.certificates = {"GRUB": b"grub", "kernel": b"kernel"}
        listing = "".join("SHA1 Fingerprint: " + hashlib.sha1(value).hexdigest() + "\n"
                          for value in self.checks.certificates.values()).encode()
        self.checks.run = lambda args: listing if args[1] == "--list-new" else b""
        with self.assertRaises(ValueError):
            self.checks.mok()
        self.checks.run = lambda args: listing if args[1] == "--list-enrolled" else b""
        self.checks.mok()

    def measurement_fixture(self):
        self.write("/sys/class/tpm/tpm0/tpm_version_major", "2")
        self.checks.path("/sys/class/tpm/tpm0/pcr-sha256").mkdir(exist_ok=True)
        self.checks.certificates = {"GRUB": b"grub certificate", "kernel": b"kernel certificate"}
        events = [{"PCRIndex": 4, "EventType": "EV_EFI_BOOT_SERVICES_APPLICATION", "Event": "shim"},
                  {"PCRIndex": 8, "EventType": "EV_IPL", "Event": {"String": "kernel_cmdline: " +
                   " ".join(f"{key}={value}" for key, value in MODULE["REQUIRED"].items())}},
                  {"PCRIndex": 9, "EventType": "EV_IPL", "Event": "vmlinuz-7.3.5-nitrux initrd.img-7.3.5-nitrux"}]
        for certificate in self.checks.certificates.values():
            events.append({"PCRIndex": 7, "EventType": "EV_EFI_VARIABLE_AUTHORITY",
                           "Event": {"VariableData": (b"\0" * 16 + certificate).hex()}})
        pcrs = {str(pcr): "0x" + "01" * 32 for pcr in [4, 7, 8, 9]}
        self.log = {"events": events, "pcrs": {"sha256": pcrs}}
        self.live = {"sha256": dict(pcrs)}
        self.checks.run = lambda args: json.dumps(self.log if args[0] == "tpm2_eventlog" else self.live).encode()

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "python3-yaml is unavailable")
    def test_measured_boot_requires_matching_live_pcrs(self):
        self.measurement_fixture()
        self.checks.measured_boot()
        self.live["sha256"]["9"] = "0x" + "02" * 32
        with self.assertRaises(ValueError):
            self.checks.measured_boot()

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "python3-yaml is unavailable")
    def test_measurements_reject_wrong_certificate_and_missing_initramfs(self):
        self.measurement_fixture()
        self.log["events"][-1]["Event"]["VariableData"] = (b"\0" * 16 + b"unrelated certificate").hex()
        with self.assertRaises(ValueError):
            self.checks.measured_boot()
        self.measurement_fixture()
        self.log["events"][2]["Event"] = "vmlinuz-7.3.5-nitrux"
        with self.assertRaises(ValueError):
            self.checks.measured_boot()


class ModuleSignatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        for label in ["one", "two"]:
            subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:secp384r1",
                            "-nodes", "-subj", "/CN=Module test " + label, "-addext", "subjectKeyIdentifier=hash", "-days", "1",
                            "-keyout", str(cls.root / (label + ".key")), "-out", str(cls.root / (label + ".crt"))],
                           capture_output=True, check=True)
        cls.content = b"\x7fELF test module content"
        (cls.root / "content").write_bytes(cls.content)
        subprocess.run(["openssl", "cms", "-sign", "-binary", "-noattr", "-nocerts", "-keyid", "-md", "sha512",
                        "-in", str(cls.root / "content"), "-signer", str(cls.root / "one.crt"), "-inkey", str(cls.root / "one.key"),
                        "-outform", "DER", "-out", str(cls.root / "signature")], capture_output=True, check=True)
        signature = (cls.root / "signature").read_bytes()
        cls.signed = cls.content + signature + struct.pack(">BBBBB3xI", 0, 0, 2, 0, 0, len(signature)) + b"~Module signature appended~\n"

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_signed_and_compressed_modules(self):
        for name, data in [("test.ko", self.signed), ("test.ko.xz", lzma.compress(self.signed)),
                           ("test.ko.gz", gzip.compress(self.signed))]:
            path = self.root / name
            path.write_bytes(data)
            verify_module(path, self.root / "one.crt")

    def test_wrong_key_and_modified_content_fail(self):
        path = self.root / "invalid.ko"
        path.write_bytes(self.signed)
        with self.assertRaises(ValueError):
            verify_module(path, self.root / "two.crt")
        path.write_bytes(b"X" + self.signed[1:])
        with self.assertRaises(ValueError):
            verify_module(path, self.root / "one.crt")

    def test_unsigned_and_malformed_modules_fail(self):
        path = self.root / "unsigned.ko"
        for content in [self.content, b"~Module signature appended~\n", self.content + b"\0" * 12 + b"~Module signature appended~\n"]:
            path.write_bytes(content)
            with self.assertRaises(ValueError):
                verify_module(path, self.root / "one.crt")


if __name__ == "__main__":
    unittest.main()
