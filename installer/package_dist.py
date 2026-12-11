"""Fill ``dist/`` with everything a user needs next to ``CAN_Tool.exe`` (run by build_exe.bat after PyInstaller).

Result - ``dist/`` can be copied / zipped as it is and installed with ``install.bat``::

    dist/
      CAN_Tool.exe
      install.bat, README.txt         <- installer/
      drivers/vector/vxlapi64.dll     <- Vector XL Driver Library (driver/*.zip), the user-mode API the tool
                    vxlapi.dll           loads when no Vector driver is installed on the PC
      seed_key/x64|x86/SeedKeyDcsd.dll
      sequences/                      <- example programming sequences + README

The hardware drivers themselves (Vector driver / CANoe, Intrepid neoVI driver, PCAN ...) are large vendor
installers and are NOT shipped: the user has to install the driver of the interface he uses before using
CAN Tool (install.bat, README.txt and the Connect dialog say so).

No third-party imports: it runs with the build's Python.
"""
from __future__ import annotations

import fnmatch
import glob
import os
import re
import shutil
import sys
import zipfile
from typing import List, Tuple

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
EXE_NAME = "CAN_Tool.exe"
VECTOR_DLLS = ("vxlapi64.dll", "vxlapi.dll")           # 64-bit / 32-bit user-mode API
_BIN_ENTRY = re.compile(r"(?:^|/)bin/(vxlapi(?:64)?\.dll)$", re.I)

# Folders of dist/ that this script owns: they are rebuilt from scratch, so nothing stale survives.
_OWNED = ("drivers", "seed_key", "sequences")


def _copy_vector_api(root: str, target: str) -> List[str]:
    """Copy vxlapi64.dll / vxlapi.dll from an extracted XL Driver Library or from its zip; names copied."""
    os.makedirs(target, exist_ok=True)
    found: List[str] = []
    folders = sorted(glob.glob(os.path.join(root, "driver", "XL Driver Library*", "bin"))
                     + glob.glob(os.path.join(root, "XL Driver Library*", "bin")), reverse=True)
    for folder in folders:
        for name in VECTOR_DLLS:
            src = os.path.join(folder, name)
            if name not in found and os.path.isfile(src):
                shutil.copy2(src, os.path.join(target, name))
                found.append(name)
    for archive in sorted(glob.glob(os.path.join(root, "driver", "XL Driver Library*.zip")), reverse=True):
        if len(found) == len(VECTOR_DLLS):
            break
        with zipfile.ZipFile(archive) as zf:
            for entry in zf.namelist():
                m = _BIN_ENTRY.search(entry)
                if m and m.group(1).lower() not in found:
                    with zf.open(entry) as src, open(os.path.join(target, m.group(1).lower()), "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    found.append(m.group(1).lower())
    return found


def _copy_tree(src: str, dst: str, patterns: Tuple[str, ...] = ("*",)) -> List[str]:
    """Copy the files of ``src`` that match ``patterns`` (recursively) to ``dst``; relative names copied."""
    copied: List[str] = []
    if not os.path.isdir(src):
        return copied
    for folder, _dirs, files in os.walk(src):
        for name in sorted(files):
            if not any(fnmatch.fnmatch(name.lower(), p) for p in patterns):
                continue
            rel = os.path.relpath(os.path.join(folder, name), src)
            os.makedirs(os.path.dirname(os.path.join(dst, rel)), exist_ok=True)
            shutil.copy2(os.path.join(folder, name), os.path.join(dst, rel))
            copied.append(rel)
    return copied


def package(root: str = ROOT, dist: str = "") -> Tuple[List[str], List[str]]:
    """Complete ``dist`` (default ``<root>/dist``); returns ``(what was added, warnings)``.

    Raises ``FileNotFoundError`` if ``CAN_Tool.exe`` is not in ``dist``.
    """
    dist = dist or os.path.join(root, "dist")
    if not os.path.isfile(os.path.join(dist, EXE_NAME)):
        raise FileNotFoundError(f"{os.path.join(dist, EXE_NAME)} not found - build the exe first")
    added: List[str] = []
    warnings: List[str] = []
    for name in _OWNED:
        shutil.rmtree(os.path.join(dist, name), ignore_errors=True)

    # 1. Vector XL API (fallback for a PC without a Vector driver)
    dlls = _copy_vector_api(root, os.path.join(dist, "drivers", "vector"))
    added.extend(f"drivers/vector/{n}" for n in dlls)
    for name in VECTOR_DLLS:
        if name not in dlls:
            warnings.append(f"{name} not found (put 'XL Driver Library ... .zip' into driver/): "
                            "the exe will only work on PCs that have the Vector driver installed")

    # 2. Seed-key DLLs for the UDS tab (the DLL must have the bitness of the exe)
    added.extend("seed_key/" + n.replace(os.sep, "/") for n in _copy_tree(
        os.path.join(root, "seed_key", "CanoeSeedKey"), os.path.join(dist, "seed_key"), ("seedkey*.dll",)))

    # 3. Example sequences + their README
    added.extend("sequences/" + n.replace(os.sep, "/") for n in _copy_tree(
        os.path.join(root, "sequences"), os.path.join(dist, "sequences"), ("*.json", "*.md")))

    # 4. Setup script and user guide (installer/)
    for name in ("install.bat", "README.txt"):
        src = os.path.join(root, "installer", name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(dist, name))
            added.append(name)
        else:
            warnings.append(f"installer/{name} is missing")
    return added, warnings


def main() -> int:
    try:
        added, warnings = package()
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"[OK] dist/ completed: {len(added)} files added")
    for name in added:
        print(f"       {name}")
    for text in warnings:
        print(f"[WARN] {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
