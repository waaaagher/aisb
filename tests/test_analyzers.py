"""Static analyzers: AXML, ARSC label resolution, APK, PE, DEB, format sniffing."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from aisb.packages import analyzers
from aisb.packages.analyzers import apk as apk_mod
from aisb.packages.analyzers import deb as deb_mod
from aisb.packages.analyzers import pe as pe_mod
from aisb.packages.analyzers.axml import parse_xml
from aisb.packages.analyzers.axml_writer import build_demo_apk, build_manifest_axml

from . import fixtures


class TestAxml(unittest.TestCase):
    def test_manifest_literal_fields(self):
        raw = build_manifest_axml(
            package="com.example.unit", version_code=7, version_name="7.1.2",
            min_sdk=23, target_sdk=35, label="Unit App",
            permissions=["android.permission.CAMERA", "android.permission.INTERNET"],
        )
        root = parse_xml(raw)
        self.assertIsNotNone(root)
        self.assertEqual(root.name, "manifest")
        self.assertEqual(root.attrs["package"], "com.example.unit")
        self.assertEqual(root.attrs["versionCode"], 7)
        self.assertEqual(root.attrs["versionName"], "7.1.2")
        uses = root.find("uses-sdk")
        self.assertEqual(uses.attrs["minSdkVersion"], 23)
        self.assertEqual(uses.attrs["targetSdkVersion"], 35)
        perms = [c.attrs["name"] for c in root.children if c.name == "uses-permission"]
        self.assertEqual(perms, ["android.permission.CAMERA", "android.permission.INTERNET"])
        app = root.find("application")
        self.assertEqual(app.attrs["label"], "Unit App")
        self.assertIs(app.attrs["debuggable"], False)

    def test_reference_attribute(self):
        raw = build_manifest_axml(label_ref=0x7F010000)
        root = parse_xml(raw)
        self.assertEqual(root.find("application").attrs["label"], {"@ref": 0x7F010000})

    def test_garbage_is_safe(self):
        self.assertIsNone(parse_xml(b""))
        self.assertIsNone(parse_xml(b"not a binary xml at all"))
        self.assertIsNone(parse_xml(b"\x03\x00\x08\x00\xff\xff\xff\xff" + b"\x00" * 20))


class TestApk(unittest.TestCase):
    def test_demo_apk(self):
        raw = build_demo_apk(version_code=5, version_name="5.0.1", label="Demo Label", permissions=["android.permission.CAMERA"], abis=["arm64-v8a", "x86_64"])
        with tempfile.NamedTemporaryFile(suffix=".apk", delete=False) as f:
            f.write(raw)
            path = f.name
        try:
            info = apk_mod.parse_apk(path)
            self.assertEqual(info["package"], "com.example.aisb.demo")
            self.assertEqual(info["version"], "5.0.1")
            self.assertEqual(info["version_code"], 5)
            self.assertEqual(info["label"], "Demo Label")
            self.assertEqual(info["min_sdk"], 24)
            self.assertEqual(info["target_sdk"], 34)
            self.assertEqual(info["permissions"], ["android.permission.CAMERA"])
            self.assertEqual(info["launch_activity"], "com.example.aisb.demo/.MainActivity")
            self.assertEqual(info["abis"], ["arm64-v8a", "x86_64"])
            self.assertEqual(info["dex_count"], 1)
            self.assertTrue(info["has_native_code"])
            self.assertEqual(analyzers.sniff_format(path, "x.apk"), "apk")
        finally:
            os.unlink(path)

    def test_arsc_label_reference_resolution(self):
        raw = fixtures.build_apk_with_label_ref("Resolved From ARSC")
        with tempfile.NamedTemporaryFile(suffix=".apk", delete=False) as f:
            f.write(raw)
            path = f.name
        try:
            info = apk_mod.parse_apk(path, "labelref.apk")
            self.assertEqual(info["label"], "Resolved From ARSC")
            self.assertEqual(info["label_resource"], 0x7F010000)
            self.assertEqual(info["abis"], ["arm64-v8a"])
            self.assertEqual(info["version"], "3.0.0")
        finally:
            os.unlink(path)

    def test_non_apk_zip_rejected(self):
        raw = fixtures.make_zip({"hello.txt": b"hi"})
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
            f.write(raw)
            path = f.name
        try:
            self.assertEqual(analyzers.sniff_format(path, "hello.zip"), "zip")
            with self.assertRaises(ValueError):
                apk_mod.parse_apk(path)
        finally:
            os.unlink(path)


class TestPE(unittest.TestCase):
    def test_console_and_gui_demo_exes(self):
        info = pe_mod.parse_pe(str(fixtures.HELLO_EXE))
        self.assertEqual(info["machine"], "x86_64")
        self.assertEqual(info["subsystem"], "windows_cui")
        self.assertFalse(info["is_gui"])
        self.assertTrue(info["is_console"])
        self.assertFalse(info["is_dll"])
        self.assertEqual(info["pe_kind"], "PE32+")
        self.assertTrue(info["sections"])
        gui = pe_mod.parse_pe(str(fixtures.HELLO_GUI_EXE))
        self.assertEqual(gui["subsystem"], "windows_gui")
        self.assertTrue(gui["is_gui"])
        self.assertEqual(analyzers.sniff_format(str(fixtures.HELLO_EXE), "hello.exe"), "exe")

    def test_not_pe(self):
        with self.assertRaises(ValueError):
            pe_mod.parse_pe(__file__)


@unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb not available")
class TestDeb(unittest.TestCase):
    def test_build_installable_deb(self):
        tmp = tempfile.mkdtemp(prefix="aisb-deb-")
        try:
            pkgdir = Path(tmp) / "pkg"
            (pkgdir / "DEBIAN").mkdir(parents=True)
            (pkgdir / "usr" / "bin").mkdir(parents=True)
            (pkgdir / "DEBIAN" / "control").write_text(
                "Package: aisb-debtest\nVersion: 1.2.3\nSection: utils\nPriority: optional\nArchitecture: all\n"
                "Maintainer: aisb <test@example.invalid>\nDescription: aisb deb test package\n", encoding="utf-8")
            exe = pkgdir / "usr" / "bin" / "aisb-debtest"
            exe.write_text("#!/bin/sh\necho debtest-ok \"$@\"\n", encoding="utf-8")
            os.chmod(exe, 0o755)
            out = Path(tmp) / "aisb-debtest_1.2.3_all.deb"
            r = subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(pkgdir), str(out)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(analyzers.sniff_format(str(out)), "deb")
            info = deb_mod.parse_deb(str(out))
            self.assertEqual(info["name"], "aisb-debtest")
            self.assertEqual(info["version"], "1.2.3")
            self.assertEqual(info["arch"], "all")
            self.assertEqual(info["entry"], "/usr/bin/aisb-debtest")
            paths = [f["path"] for f in info["files"]]
            self.assertIn("usr/bin/aisb-debtest", paths)
            analysis = analyzers.analyze_package(str(out), "deb", out.name)
            self.assertEqual(analysis["name"], "aisb-debtest")
            self.assertEqual(analysis["entry"], "/usr/bin/aisb-debtest")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
