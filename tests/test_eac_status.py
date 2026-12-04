#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import contextlib
import gzip
import hashlib
import importlib.util
import io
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

    def test_iommu_reports_every_device_and_still_rejects_amd_gpu_bypass(self):
        self.write("/sys/kernel/iommu_groups/1/type", "DMA-FQ")
        self.write("/sys/kernel/iommu_groups/2/type", "identity")
        for address, vendor, device, category in [
            ("0000:05:00.0", "0x1002", "0x15bf", "0x030000"),
            ("0000:05:00.1", "0x1002", "0x1640", "0x040300"),
            ("0000:06:00.0", "0x8086", "0x1234", "0x020000"),
        ]:
            for name, value in [("vendor", vendor), ("device", device), ("class", category)]:
                self.write(f"/sys/kernel/iommu_groups/2/devices/{address}/{name}", value)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaisesRegex(ValueError, "IOMMU groups 2"):
            self.checks.iommu()
        text = output.getvalue()
        self.assertIn("0000:05:00.0 (AMD GPU; vendor=0x1002, device=0x15bf, class=0x030000)", text)
        self.assertIn("0000:05:00.1 (device;", text)
        self.assertIn("0000:06:00.0 (device; vendor=0x8086", text)
        self.assertEqual(text.count("AMD GPU"), 1)

    def test_iommu_reports_bypass_even_without_translation_or_device_attributes(self):
        self.write("/sys/kernel/iommu_groups/2/type", "identity")
        self.checks.path("/sys/kernel/iommu_groups/2/devices/platform-device").mkdir(parents=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaisesRegex(ValueError, "no translated DMA domains"):
            self.checks.iommu()
        self.assertIn("platform-device (device; vendor=unknown, device=unknown, class=unknown)", output.getvalue())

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
        def run(arguments):
            if arguments[0] == "openssl":
                raise ValueError("fixture authority is not an X.509 certificate")
            return json.dumps(self.log if arguments[0] == "tpm2_eventlog" else self.live).encode()
        self.checks.run = run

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

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "python3-yaml is unavailable")
    def test_authorities_are_reported_by_fingerprint_and_exact_certificate_match(self):
        self.measurement_fixture()
        unrelated = b"unrelated authority hash"
        self.log["events"].append({"PCRIndex": 7, "EventType": "EV_EFI_VARIABLE_AUTHORITY",
                                   "Event": {"VariableData": (b"\0" * 16 + unrelated).hex()}})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.checks.measured_boot()
        for name, certificate in self.checks.certificates.items():
            self.assertIn("SHA-256=" + hashlib.sha256(certificate).hexdigest(), output.getvalue())
            self.assertIn("matches Nitrux " + name, output.getvalue())
        self.assertIn("SHA-256=" + hashlib.sha256(unrelated).hexdigest(), output.getvalue())
        self.assertIn("does not match a loaded Nitrux boot certificate", output.getvalue())
        self.assertIn("not a readable X.509 certificate", output.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "python3-yaml is unavailable")
    def test_missing_authority_events_report_firmware_hints_but_still_fail(self):
        for vendor in (None, "Micro-Star International Co., Ltd."):
            with self.subTest(vendor=vendor):
                self.measurement_fixture()
                self.log["events"] = [event for event in self.log["events"]
                                      if event["EventType"] != "EV_EFI_VARIABLE_AUTHORITY"]
                if vendor is not None:
                    self.write("/sys/class/dmi/id/board_vendor", vendor)
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaisesRegex(ValueError, "PCR 7 measurements are missing"):
                    self.checks.measured_boot()
                self.assertIn("no boot-authority events", output.getvalue())
                self.assertIn("enforces image signature verification", output.getvalue())
                self.assertEqual("Maximum Security" in output.getvalue(), vendor is not None)

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "python3-yaml is unavailable")
    def test_subject_names_do_not_replace_exact_authority_validation(self):
        self.measurement_fixture()
        self.log["events"][-1]["Event"]["VariableData"] = (b"\0" * 16 + b"wrong kernel certificate").hex()
        run = self.checks.run
        self.checks.run = lambda arguments: b"subject=CN=Nitrux kernel\n" if arguments[0] == "openssl" else run(arguments)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaisesRegex(ValueError, "missing: kernel"):
            self.checks.measured_boot()
        self.assertIn("subject=CN=Nitrux kernel", output.getvalue())
        self.assertIn("does not match a loaded Nitrux boot certificate", output.getvalue())

    def test_malformed_authorities_remain_failures(self):
        events = [{"PCRIndex": 7, "EventType": "EV_EFI_VARIABLE_AUTHORITY", "Event": None}]
        with self.assertRaisesRegex(ValueError, "invalid TPM authority event"):
            self.checks.report_authorities(events)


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

    def test_authority_reports_real_certificate_subject(self):
        der = subprocess.run(["openssl", "x509", "-in", str(self.root / "one.crt"), "-outform", "DER"],
                             capture_output=True, check=True).stdout
        checks = Checks(self.root)
        checks.certificates = {"kernel": der}
        event = {"PCRIndex": 7, "EventType": "EV_EFI_VARIABLE_AUTHORITY",
                 "Event": {"VariableData": (b"\0" * 16 + der).hex()}}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            authorities = checks.report_authorities([event, event])
        self.assertEqual(authorities, {der})
        self.assertIn("subject=CN=Module test one", output.getvalue())
        self.assertIn("matches Nitrux kernel", output.getvalue())
        self.assertEqual(output.getvalue().count("TPM PCR 7 authority:"), 1)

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
