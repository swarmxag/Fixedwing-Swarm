# -*- mode: python ; coding: utf-8 -*-
# operation_server.exe (one-folder build). Run through tools/build_release.py
# with the Xag-Server .venv python, which sets SERVER_SRC to Xag-Server/src.
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

src = os.environ["SERVER_SRC"]
hooks = os.path.join(os.environ["RELEASE_TOOLS"], "server_hooks")

# Every extension is loaded by name at runtime, so import scanning cannot find
# them: take the whole flockwave namespace (server + spec + protocols ...).
hiddenimports = collect_submodules(
    "flockwave", filter=lambda n: ".tests" not in n and not n.endswith(".__main__")
)
# flockwave/protocols has no __init__.py, so the walk above never enters it.
# The mavlink extension imports its dialect by name at runtime
# (flockwave.protocols.mavlink.dialects.v20.<dialect>), so take them all.
hiddenimports += collect_submodules("flockwave.protocols.mavlink")
for dialect in ("ardupilotmega", "minimal", "standard", "common"):
    hiddenimports += ["pymavlink.dialects.v10." + dialect, "pymavlink.dialects.v20." + dialect]

datas = collect_data_files("flockwave", include_py_files=False)
for pkg in ("igrf_model",):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

a = Analysis(
    [os.path.join(src, "flockwave", "server", "__main__.py")],
    pathex=[src],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[hooks],
    excludes=["tkinter", "FixTk", "_tkinter", "tcl", "tk", "lxml", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="operation_server",
          console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="server")
