"""installer/package_dist.py (completes dist/ after the PyInstaller build) and the exe-relative Vector DLL search."""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

_spec = importlib.util.spec_from_file_location("package_dist", os.path.join(ROOT, "installer", "package_dist.py"))
package_dist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(package_dist)


def write(path: str, data: bytes = b"x") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as stream:
        stream.write(data)


def read(path: str) -> bytes:
    with open(path, "rb") as stream:
        return stream.read()


class PackageTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.dist = os.path.join(self.root, "dist")
        write(os.path.join(self.dist, "CAN_Tool.exe"), b"exe")

    def full_tree(self) -> None:
        r = self.root
        os.makedirs(os.path.join(r, "driver"), exist_ok=True)
        with zipfile.ZipFile(os.path.join(r, "driver", "XL Driver Library 1.0.zip"), "w") as zf:
            zf.writestr("XL Driver Library 1.0/bin/vxlapi64.dll", b"api64")
            zf.writestr("XL Driver Library 1.0/bin/vxlapi.dll", b"api32")
            zf.writestr("XL Driver Library 1.0/exec/vxlapi64.dll", b"WRONG-copy-from-exec")
            zf.writestr("XL Driver Library 1.0/bin/vxlapi.h", b"header")
        write(os.path.join(r, "seed_key", "CanoeSeedKey", "x64", "SeedKeyDcsd.dll"), b"k64")
        write(os.path.join(r, "seed_key", "CanoeSeedKey", "x86", "SeedKeyDcsd.dll"), b"k32")
        write(os.path.join(r, "seed_key", "CanoeSeedKey", "x64", "test.exe"), b"no")
        write(os.path.join(r, "seed_key", "CanoeSeedKey", "SeedKeyDcsd.c"), b"no")
        write(os.path.join(r, "sequences", "default_hota.json"), b"{}")
        write(os.path.join(r, "sequences", "README.md"), b"doc")
        write(os.path.join(r, "installer", "install.bat"), b"bat")
        write(os.path.join(r, "installer", "README.txt"), b"guide")

    def test_completes_dist_with_everything(self) -> None:
        self.full_tree()
        write(os.path.join(self.dist, "drivers", "stale.txt"))            # from an earlier build
        added, warnings = package_dist.package(self.root)
        self.assertEqual(warnings, [])
        d = self.dist
        self.assertEqual(read(os.path.join(d, "drivers", "vector", "vxlapi64.dll")), b"api64")   # bin/, not exec/
        self.assertEqual(read(os.path.join(d, "drivers", "vector", "vxlapi.dll")), b"api32")
        self.assertFalse(os.path.exists(os.path.join(d, "drivers", "vector", "vxlapi.h")))
        self.assertFalse(os.path.exists(os.path.join(d, "drivers", "installers")))      # drivers are not shipped
        self.assertFalse(os.path.exists(os.path.join(d, "drivers", "stale.txt")))
        self.assertEqual(read(os.path.join(d, "seed_key", "x64", "SeedKeyDcsd.dll")), b"k64")
        self.assertEqual(read(os.path.join(d, "seed_key", "x86", "SeedKeyDcsd.dll")), b"k32")
        self.assertFalse(os.path.exists(os.path.join(d, "seed_key", "x64", "test.exe")))
        self.assertTrue(os.path.isfile(os.path.join(d, "sequences", "default_hota.json")))
        self.assertTrue(os.path.isfile(os.path.join(d, "sequences", "README.md")))
        self.assertEqual(read(os.path.join(d, "install.bat")), b"bat")
        self.assertEqual(read(os.path.join(d, "README.txt")), b"guide")
        self.assertEqual(read(os.path.join(d, "CAN_Tool.exe")), b"exe")             # the exe is left alone
        self.assertIn("drivers/vector/vxlapi64.dll", added)
        self.assertIn("seed_key/x64/SeedKeyDcsd.dll", added)

    def test_extracted_library_folder_is_used_too(self) -> None:
        write(os.path.join(self.root, "driver", "XL Driver Library 2.0", "bin", "vxlapi64.dll"), b"a64")
        write(os.path.join(self.root, "driver", "XL Driver Library 2.0", "bin", "vxlapi.dll"), b"a32")
        package_dist.package(self.root)
        self.assertEqual(read(os.path.join(self.dist, "drivers", "vector", "vxlapi64.dll")), b"a64")

    def test_missing_pieces_are_warned_about_not_fatal(self) -> None:
        _, warnings = package_dist.package(self.root)               # empty project: only the exe exists
        text = "\n".join(warnings)
        self.assertIn("vxlapi64.dll not found", text)
        self.assertIn("vxlapi.dll not found", text)

    def test_no_exe_is_an_error(self) -> None:
        os.remove(os.path.join(self.dist, "CAN_Tool.exe"))
        with self.assertRaises(FileNotFoundError):
            package_dist.package(self.root)

    def test_running_it_twice_gives_the_same_result(self) -> None:
        self.full_tree()
        first, _ = package_dist.package(self.root)
        second, _ = package_dist.package(self.root)
        self.assertEqual(first, second)


@unittest.skipUnless(os.name == "nt", "Vector XL runtime search is Windows only")
class VectorDllSearchTests(unittest.TestCase):
    def test_frozen_exe_looks_next_to_the_exe(self) -> None:
        from core import can_worker
        with tempfile.TemporaryDirectory() as app:
            os.makedirs(os.path.join(app, "drivers", "vector"))
            fake_exe = os.path.join(app, "CAN_Tool.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe):
                dirs = can_worker.find_vector_runtime_dirs()
            self.assertIn(os.path.normpath(os.path.join(app, "drivers", "vector")), dirs)

    def test_installed_driver_is_preferred_over_the_shipped_one(self) -> None:
        from core import can_worker
        with tempfile.TemporaryDirectory() as app, tempfile.TemporaryDirectory() as installed:
            os.makedirs(os.path.join(app, "drivers", "vector"))
            fake_exe = os.path.join(app, "CAN_Tool.exe")
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", fake_exe), \
                    mock.patch.dict(os.environ, {"VECTOR_XL_DLL_DIR": installed}):
                dirs = can_worker.find_vector_runtime_dirs()
            shipped = os.path.normpath(os.path.join(app, "drivers", "vector"))
            self.assertLess(dirs.index(os.path.normpath(installed)), dirs.index(shipped))


if __name__ == "__main__":
    unittest.main()
