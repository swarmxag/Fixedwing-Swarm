# -*- mode: python ; coding: utf-8 -*-
# medur_fixed_wing.exe (one-folder build). Run through tools/build_release.py,
# which sets SWARM_SRC to fixed_wing_windows_exe.
import os
from PyInstaller.utils.hooks import collect_all, collect_submodules

src = os.environ["SWARM_SRC"]
basic = os.path.join(src, "swarm_tasks", "Examples", "basic_tasks")

datas = [(os.path.join(src, "swarm_tasks", "envs", "worlds"),
          os.path.join("swarm_tasks", "envs", "worlds"))]
binaries = []
hiddenimports = (
    collect_submodules("medur_swarm", filter=lambda n: ".tests" not in n)
    + collect_submodules("swarm_tasks", filter=lambda n: ".Examples" not in n and ".tests" not in n)
    + ["netifaces", "geopy.distance", "geopy.point", "simplekml", "yaml", "shapely", "scipy"]
)
for pkg in ("dronekit", "pymavlink"):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h

a = Analysis(
    [os.path.join(basic, "medur_fixed_wing.py")],
    pathex=[basic, src],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "FixTk", "_tkinter", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="medur_fixed_wing",
          console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="swarm_server")
