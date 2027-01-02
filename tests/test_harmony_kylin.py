"""HarmonyOS NEXT (hap) + 银河麒麟 (rpm) analyzers and runtimes."""
from __future__ import annotations

import base64
import gzip
import io
import json
import os
import shutil
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from aisb.packages import analyzers
from aisb.packages.analyzers import hap as hap_mod
from aisb.packages.analyzers import rpm as rpm_mod
from aisb.runtimes.kylin import detect_kylin_rootfs

from .base import TempHomeCase

# A 1x1 PNG.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def build_hap(
    bundle="com.example.harmony",
    version_name="1.2.3",
    version_code=10203,
    min_api=12,
    target_api=14,
    label="示例鸿蒙",
    ability="EntryAbility",
    permissions=("ohos.permission.INTERNET", "ohos.permission.CAMERA"),
) -> bytes:
    """Build a minimal Stage-model HAP zip."""
    module = {
        "app": {
            "bundleName": bundle,
            "vendor": "example",
            "versionCode": version_code,
            "versionName": version_name,
            "icon": "$media:app_icon",
            "label": "$string:app_name",
            "minAPIVersion": min_api,
            "targetAPIVersion": target_api,
            "apiReleaseType": "Release",
        },
        "module": {
            "name": "entry",
            "type": "entry",
            "description": "$string:module_desc",
            "mainElement": ability,
            "deviceTypes": ["phone", "tablet"],
            "deliveryWithInstall": True,
            "installationFree": False,
            "pages": "$profile:main_pages",
            "abilities": [
                {"name": ability, "srcEntry": "./ets/entryability/EntryAbility.ets", "exported": True, "skills": [{"entities": ["entity.system.home"], "actions": ["action.system.home"]}]}
            ],
            "requestPermissions": [{"name": p} for p in permissions],
        },
    }
    pack = {"summary": {"app": {"bundleName": bundle, "versionName": version_name, "versionCode": version_code, "minAPIVersion": min_api, "targetAPIVersion": target_api}}, "modules": [{"distName": "entry"}]}
    strings = {"string": [{"name": "app_name", "value": label}, {"name": "module_desc", "value": "demo"}]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("module.json", json.dumps(module))
        zf.writestr("pack.info", json.dumps(pack))
        zf.writestr("ets/modules.abc", b"\x00abc")
        zf.writestr("resources/base/element/string.json", json.dumps(strings))
        zf.writestr("resources/base/media/app_icon.png", PNG_1X1)
        zf.writestr("libs/arm64-v8a/libentry.so", b"\x7fELF")
    return buf.getvalue()


def _cpio_newc(entries):
    """entries: list of (name, mode, bytes)."""
    out = bytearray()
    ino = 1
    for name, mode, data in entries:
        nb = name.encode() + b"\x00"
        hdr = b"070701" + (
            b"%08X" * 13
            % (
                ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0,
            )
        )
        out += hdr + nb
        out += b"\x00" * ((4 - len(out) % 4) % 4)
        out += data
        out += b"\x00" * ((4 - len(out) % 4) % 4)
        ino += 1
    name = "TRAILER!!!"
    nb = name.encode() + b"\x00"
    out += b"070701" + b"%08X" * 13 % (0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(nb), 0) + nb
    out += b"\x00" * ((4 - len(out) % 4) % 4)
    return bytes(out)


def _rpm_header(tags, align=8):
    """tags: list of (tag, type, count, payload_bytes)."""
    index = bytearray()
    store = bytearray()
    for tag, typ, count, payload in tags:
        index += struct.pack(">iiii", tag, typ, len(store), count)
        store += payload
    hdr = b"\x8e\xad\xe8\x01\x00\x00\x00\x00" + struct.pack(">II", len(tags), len(store)) + bytes(index) + bytes(store)
    pad = (align - len(hdr) % align) % align
    return hdr + b"\x00" * pad


def _s(tag, text):
    return (tag, rpm_mod._TYPE_STRING, 1, text.encode() + b"\x00")


def _strarr(tag, values):
    return (tag, rpm_mod._TYPE_STRING_ARRAY, len(values), b"".join(v.encode() + b"\x00" for v in values))


def _i16(tag, values):
    return (tag, rpm_mod._TYPE_INT16, len(values), struct.pack(">%dH" % len(values), *values))


def _i32(tag, values):
    return (tag, rpm_mod._TYPE_INT32, len(values), struct.pack(">%dI" % len(values), *values))


def build_rpm(name="demo", version="1.0.0", release="1.ky10", arch="aarch64", files=None) -> bytes:
    """Build a minimal gzip/cpio RPM readable by aisb's pure-Python reader."""
    files = files or [("usr/bin/demo", 0o100755, b"#!/bin/sh\necho kylin-ok\n")]
    lead = b"\xed\xab\xee\xdb" + b"\x00" * 92
    sig = _rpm_header([], align=8)
    basenames = [f[0].rsplit("/", 1)[-1] for f in files]
    dirnames = []
    dirindexes = []
    for f in files:
        d = "/" + (f[0].rsplit("/", 1)[0] + "/" if "/" in f[0] else "")
        if d not in dirnames:
            dirnames.append(d)
        dirindexes.append(dirnames.index(d))
    tags = [
        _s(rpm_mod.TAG_NAME, name),
        _s(rpm_mod.TAG_VERSION, version),
        _s(rpm_mod.TAG_RELEASE, release),
        _s(rpm_mod.TAG_ARCH, arch),
        _s(rpm_mod.TAG_SUMMARY, "aisb test rpm"),
        _s(rpm_mod.TAG_LICENSE, "MIT"),
        _s(rpm_mod.TAG_PAYLOADFORMAT, "cpio"),
        _s(rpm_mod.TAG_PAYLOADCOMPRESSOR, "gzip"),
        _strarr(rpm_mod.TAG_BASENAMES, basenames),
        _strarr(rpm_mod.TAG_DIRNAMES, dirnames),
        _i32(rpm_mod.TAG_DIRINDEXES, dirindexes),
        _i16(rpm_mod.TAG_FILEMODES, [f[1] for f in files]),
    ]
    main = _rpm_header(tags, align=8)
    cpio = _cpio_newc(files)
    return lead + sig + main + gzip.compress(cpio)


class TestHapAnalyzer(unittest.TestCase):
    def test_parse_hap_metadata_and_icon(self):
        raw = build_hap()
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "entry-default-signed.hap")
            open(p, "wb").write(raw)
            self.assertEqual(analyzers.sniff_format(p), "hap")
            info = hap_mod.parse_hap(p)
            self.assertEqual(info["package"], "com.example.harmony")
            self.assertEqual(info["version_name"], "1.2.3")
            self.assertEqual(info["version_code"], 10203)
            self.assertEqual(info["min_api"], 12)
            self.assertEqual(info["target_api"], 14)
            self.assertEqual(info["main_ability"], "EntryAbility")
            self.assertEqual(info["launch_activity"], "com.example.harmony/EntryAbility")
            self.assertEqual(info["permissions"], ["ohos.permission.INTERNET", "ohos.permission.CAMERA"])
            self.assertEqual(info["abis"], ["arm64-v8a"])
            self.assertTrue(info["has_abc"])
            self.assertEqual(info["label"], "示例鸿蒙")  # resolved from resources/base/element/string.json
            icon = hap_mod.extract_hap_icon(p, info["icon"], os.path.join(td, "out"))
            self.assertTrue(icon and os.path.exists(icon))
            self.assertEqual(open(icon, "rb").read(), PNG_1X1)

    def test_bad_hap_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bad.hap")
            open(p, "wb").write(b"not a zip")
            info = hap_mod.parse_hap(p)
            self.assertIn("parse_error", info)
            self.assertIsNone(hap_mod.extract_hap_icon(p, "$media:icon", td))

    def test_analyze_package_dispatch(self):
        raw = build_hap()
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.hap")
            open(p, "wb").write(raw)
            a = analyzers.analyze_package(p, "hap", "x.hap")
            self.assertEqual(a["entry_type"], "hap")
            self.assertEqual(a["name"], "com.example.harmony")
            self.assertEqual(a["version"], "1.2.3")


class TestRpmAnalyzer(unittest.TestCase):
    def test_parse_and_extract(self):
        raw = build_rpm()
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "demo-1.0.0-1.ky10.aarch64.rpm")
            open(p, "wb").write(raw)
            self.assertEqual(analyzers.sniff_format(p), "rpm")
            info = rpm_mod.parse_rpm(p)
            self.assertEqual(info["name"], "demo")
            self.assertEqual(info["version"], "1.0.0-1.ky10")
            self.assertEqual(info["arch"], "aarch64")
            self.assertEqual(info["entry"], "/usr/bin/demo")
            self.assertEqual([f["path"] for f in info["files"]], ["/usr/bin/demo"])
            dest = os.path.join(td, "root")
            files = rpm_mod.extract_rpm(p, dest)
            self.assertIn("usr/bin/demo", files)
            binary = Path(dest) / "usr/bin/demo"
            self.assertTrue(binary.exists())
            self.assertTrue(os.access(binary, os.X_OK))
            self.assertIn(b"kylin-ok", binary.read_bytes())

    def test_extract_rejects_traversal(self):
        raw = build_rpm(files=[("../evil", 0o100644, b"x"), ("usr/bin/ok", 0o100755, b"#!/bin/sh\n")])
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "evil.rpm")
            open(p, "wb").write(raw)
            dest = os.path.join(td, "root")
            files = rpm_mod.extract_rpm(p, dest)
            self.assertFalse(os.path.exists(os.path.join(td, "evil")))
            self.assertNotIn("../evil", files)
            self.assertTrue((Path(dest) / "usr/bin/ok").exists())

    def test_not_an_rpm(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "x.rpm")
            open(p, "wb").write(b"nope")
            with self.assertRaises(rpm_mod.RpmError):
                rpm_mod.parse_rpm(p)


class TestHarmonyRuntime(TempHomeCase):
    def test_backends_and_lite_flow(self):
        doc = self.call("system.doctor", {})
        self.assertIn("harmony", doc["runtimes"])
        names = [b["name"] for b in doc["runtimes"]["harmony"]["backends"]]
        self.assertEqual(names, ["hdc", "lite"])
        sb = self.call("sandbox.create", {"runtime": "harmony", "name": "h-lite"})
        self.assertIn(sb["backend"], ("hdc", "lite"))
        if sb["backend"] == "hdc":
            self.skipTest("a real hdc device is connected on this host; lite path not exercised")
        res = self.call("pkg.install", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(build_hap()).decode(), "filename": "entry.hap"})
        self.assertFalse(res["runnable"])
        pkg = res["package"]
        self.assertEqual(pkg["format"], "hap")
        self.assertEqual(pkg["name"], "com.example.harmony")
        self.assertEqual(pkg["meta"]["launch_activity"], "com.example.harmony/EntryAbility")
        self.assertEqual(pkg["meta"]["label"], "示例鸿蒙")
        self.assertTrue(pkg["meta"]["staged"])
        self.assertEqual(pkg["meta"]["icon_workspace_path"], "icons/hap_icon.png")
        ws = Path(self.home) / "sandboxes" / sb["id"] / "workspace" / "icons" / "hap_icon.png"
        self.assertTrue(ws.exists())
        err = self.err("pkg.launch", {"sandbox_id": sb["id"], "name": "com.example.harmony"})
        self.assertEqual(err["code"], "E_RUNTIME_UNAVAILABLE")
        out = self.call("pkg.uninstall", {"sandbox_id": sb["id"], "name": "com.example.harmony"})
        self.assertEqual(out["uninstalled"], "com.example.harmony")

    def test_hdc_backend_with_fake_hdc(self):
        td = tempfile.mkdtemp(prefix="fake-hdc-")
        log = os.path.join(td, "hdc.log")
        fake = os.path.join(td, "hdc")
        with open(fake, "w") as f:
            f.write(
                "#!/bin/sh\n"
                f'echo "$@" >> "{log}"\n'
                'if [ "$1" = "version" ]; then echo "hdc fake 1.0"; exit 0; fi\n'
                'if [ "$1" = "list" ] && [ "$2" = "targets" ]; then echo "FAKE-HDC-001"; exit 0; fi\n'
                'case "$*" in\n'
                '  *"install -r"*) echo "install bundle successfully."; exit 0;;\n'
                '  *"aa start"*) echo "start ability successfully."; exit 0;;\n'
                '  *"bm uninstall"*) echo "uninstall successfully."; exit 0;;\n'
                "esac\n"
                "exit 0\n"
            )
        os.chmod(fake, 0o755)
        self.ctx.cfg.set("harmony.hdc", fake)
        sb = self.call("sandbox.create", {"runtime": "harmony", "name": "h-hdc"})
        self.assertEqual(sb["backend"], "hdc")
        res = self.call("pkg.install", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(build_hap()).decode(), "filename": "entry.hap"})
        self.assertTrue(res["runnable"])
        launch = self.call("pkg.launch", {"sandbox_id": sb["id"], "name": "com.example.harmony"})
        self.assertTrue(launch["started"])
        ex = self.call("sandbox.exec", {"sandbox_id": sb["id"], "cmd": "echo hi"})
        self.assertEqual(ex["backend"], "hdc")
        self.call("pkg.uninstall", {"sandbox_id": sb["id"], "name": "com.example.harmony"})
        calls = open(log).read()
        self.assertIn("-t FAKE-HDC-001 install -r", calls)
        self.assertIn("shell aa start -a EntryAbility -b com.example.harmony", calls)
        self.assertIn("shell bm uninstall -n com.example.harmony", calls)


class TestKylinRuntime(TempHomeCase):
    def test_detect_kylin_rootfs(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "etc"))
            open(os.path.join(td, "etc/os-release"), "w").write('NAME="Kylin Linux Advanced Server"\nPRETTY_NAME="Kylin Linux Advanced Server V10 (Sword)"\n')
            self.assertIn("Kylin", detect_kylin_rootfs(td))
            open(os.path.join(td, "etc/os-release"), "w").write('NAME="Ubuntu"\nPRETTY_NAME="Ubuntu 22.04.4 LTS"\n')
            self.assertIsNone(detect_kylin_rootfs(td))
            open(os.path.join(td, "etc/openkylin-release"), "w").write("openKylin 2.0\n")
            self.assertIn("openKylin", detect_kylin_rootfs(td))
            self.assertIsNone(detect_kylin_rootfs(os.path.join(td, "missing")))

    def test_lite_backend(self):
        doc = self.call("system.doctor", {})
        names = [b["name"] for b in doc["runtimes"]["kylin"]["backends"]]
        self.assertEqual(names, ["native", "rootfs", "lite"])
        sb = self.call("sandbox.create", {"runtime": "kylin", "backend": "lite", "name": "k-lite"})
        res = self.call("pkg.install", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(build_rpm()).decode(), "filename": "demo.rpm"})
        self.assertFalse(res["runnable"])
        self.assertEqual(res["package"]["format"], "rpm")
        self.assertTrue(res["package"]["meta"]["staged"])
        err = self.err("pkg.launch", {"sandbox_id": sb["id"], "name": "demo"})
        self.assertEqual(err["code"], "E_RUNTIME_UNAVAILABLE")
        out = self.call("pkg.uninstall", {"sandbox_id": sb["id"], "name": "demo"})
        self.assertTrue(out["removed"])

    def test_native_backend_rpm_install_launch_uninstall(self):
        sb = self.call("sandbox.create", {"runtime": "kylin", "name": "k-native"})
        self.assertEqual(sb["backend"], "native")
        res = self.call("pkg.install", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(build_rpm()).decode(), "filename": "demo.rpm"})
        self.assertTrue(res["runnable"])
        self.assertEqual(res["package"]["entry"], "/usr/bin/demo")
        self.assertEqual(res["package"]["meta"]["extracted_files"], 1)
        target = Path(self.home) / "sandboxes" / sb["id"] / "root" / "usr/bin/demo"
        self.assertTrue(target.exists())
        self.assertTrue(os.access(target, os.X_OK))
        out = self.call("pkg.launch", {"sandbox_id": sb["id"], "name": "demo"})
        self.assertIn("kylin-ok", out["stdout"])
        rm = self.call("pkg.uninstall", {"sandbox_id": sb["id"], "name": "demo"})
        self.assertFalse(target.exists())
        self.assertTrue(rm["removed"])

    @unittest.skipUnless(os.geteuid() == 0 and os.path.exists("/usr/sbin/chroot"), "rootfs chroot backend needs root")
    def test_rootfs_backend_kylin_rootfs_install(self):
        rootfs = tempfile.mkdtemp(prefix="kylin-rootfs-")
        os.makedirs(os.path.join(rootfs, "bin"))
        os.makedirs(os.path.join(rootfs, "etc"))
        shutil.copy2("/bin/sh", os.path.join(rootfs, "bin/sh"))
        open(os.path.join(rootfs, "etc/os-release"), "w").write('PRETTY_NAME="Kylin Linux Advanced Server V10"\nNAME="Kylin"\n')
        sb = self.call("sandbox.create", {"runtime": "kylin", "backend": "rootfs", "name": "k-root", "rootfs": rootfs})
        self.assertEqual(sb["config"]["rootfs_os"], "Kylin Linux Advanced Server V10")
        res = self.call("pkg.install", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(build_rpm()).decode(), "filename": "demo.rpm"})
        self.assertTrue(res["runnable"])
        target = Path(rootfs) / "usr/bin/demo"
        self.assertTrue(target.exists())
        self.call("pkg.uninstall", {"sandbox_id": sb["id"], "name": "demo"})
        self.assertFalse(target.exists())

class TestAndroidEmulatorHelpers(TempHomeCase):
    def test_stage_apk_gives_apk_suffix(self):
        import pathlib

        from aisb.runtimes.android import _stage_apk

        blob = os.path.join(self.home, "03dfb3d3bbf3")  # CAS blob: no extension
        open(blob, "wb").write(b"PK\x03\x04demo")
        staged = pathlib.Path(self.home) / "sandboxes" / "sb_x" / "blobs_stage"

        class _Ctx:
            def paths(self, sid):
                return {"blobs_stage": staged}

        out = _stage_apk(_Ctx(), {"id": "sb_x"}, blob, "校园智能OS-手机版-v34(1).apk")
        self.assertTrue(out.endswith(".apk"))
        self.assertTrue(os.path.exists(out))
        self.assertEqual(open(out, "rb").read(), b"PK\x03\x04demo")
        # idempotent: a second call reuses the same staged file
        self.assertEqual(out, _stage_apk(_Ctx(), {"id": "sb_x"}, blob, "校园智能OS-手机版-v34(1).apk"))

    def test_emulator_backend_detected_from_config(self):
        td = tempfile.mkdtemp(prefix="fake-sdk-")
        emu = os.path.join(td, "emulator", "emulator")
        os.makedirs(os.path.dirname(emu))
        with open(emu, "w") as f:
            f.write("#!/bin/sh\necho 'Android emulator version 99.0 (fake)'\n")
        os.chmod(emu, 0o755)
        avd_home = os.path.join(td, "avd")
        os.makedirs(os.path.join(avd_home, "fakeavd.avd"))
        open(os.path.join(avd_home, "fakeavd.avd", "config.ini"), "w").write("hw.ramSize = 1024\n")
        self.ctx.cfg.set("android.emulator", emu)
        self.ctx.cfg.set("android.emulator_avd", "fakeavd")
        self.ctx.cfg.set("android.emulator_avd_home", avd_home)
        doc = self.call("system.doctor", {})
        ad = {b["name"]: b for b in doc["runtimes"]["android"]["backends"]}
        self.assertIn("emulator", ad)
        self.assertTrue(ad["emulator"]["available"], ad["emulator"])
        self.assertEqual(ad["emulator"]["avd"], "fakeavd")
        # optimisations: guest RAM auto-sized by host memory, snapshot surfaced in doctor
        self.assertIn("memory_mb", ad["emulator"])
        self.assertIn(ad["emulator"]["memory_mb"], (1024, 1536, 2048))
        self.assertIn("host_memory_mb", ad["emulator"])
        self.assertIn("snapshot", ad["emulator"])
        self.assertEqual([b["name"] for b in doc["runtimes"]["android"]["backends"]],
                         ["adb", "emulator", "waydroid", "redroid", "qemu", "lite"])
        # auto selection: adb has no device here, so emulator must be chosen
        if not ad["adb"]["available"]:
            sb = self.call("sandbox.create", {"runtime": "android", "name": "a-emu"})
            self.assertEqual(sb["backend"], "emulator")


    def test_emulator_memory_auto_sizing(self):
        from unittest import mock
        from aisb.runtimes import android as andr

        with mock.patch.object(andr, "_host_mem_mb", return_value=4096):
            self.assertEqual(andr._suggest_emulator_memory(), 1024)
        with mock.patch.object(andr, "_host_mem_mb", return_value=6144):
            self.assertEqual(andr._suggest_emulator_memory(), 1536)
        with mock.patch.object(andr, "_host_mem_mb", return_value=16384):
            self.assertEqual(andr._suggest_emulator_memory(), 2048)
        with mock.patch.object(andr, "_host_mem_mb", return_value=None):
            self.assertEqual(andr._suggest_emulator_memory(), 1536)


if __name__ == "__main__":
    unittest.main()
