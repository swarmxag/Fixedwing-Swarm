"""Build the XAG Fixed-Wing Swarm release in one go.

    python tools/build_release.py V1-00

Output:  release/Xag FixedWing Swarm V1-00/        (ready to copy / run)
         release/Xag FixedWing Swarm V1-00.zip
Layout (same idea as the copter release):
    Xag_Swarm_FixedWing_GCS.exe    launcher -- double-click this
    xag_swarm_settings.json        ALL site settings (IPs, ports, paths) -- edit, never rebuild
    README.txt                     operator guide (from tools/release/README.txt)
    VERSION.txt
    server/        operation_server.exe + server/etc/conf/*.jsonc (editable)
    swarm_server/  medur_fixed_wing.exe + medur_plan_runner.exe (guided plans)
    gui/           GCS (Electron)
    simulator/     sim_launcher.exe, ArduPlane.exe, arducopter.exe, params
    terrain/       SRTM tile cache (filled at runtime)

Options:
    --skip gui,server,swarm,sim,launcher   reuse that part from the last build
                                           (release/_build) instead of rebuilding
    --server-python PATH   default Xag-Server/.venv/Scripts/python.exe
    --swarm-python PATH    default $XAG_SWARM_PYTHON or D:/nithya/myenv/Scripts/python.exe
    --no-zip

Only the source tree is read; nothing in it is modified (the GUI build writes
its usual GCS-live/build and GCS-live/dist folders).
"""

import argparse
import datetime
import glob
import os
import re
import shutil
import subprocess
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TOOLS = os.path.join(REPO, "tools", "release")
ICONS = os.path.join(TOOLS, "icons")  # Xagrotor tek logo -> icon.ico / icon.png
SERVER_SRC_ROOT = os.path.join(REPO, "Xag-Server")
SWARM_SRC = os.path.join(REPO, "fixed_wing_windows_exe")
GUI_SRC = os.path.join(REPO, "GCS-live")
SIM_SRC = os.path.join(REPO, "simulator")
OUT_ROOT = os.path.join(REPO, "release")
BUILD = os.path.join(OUT_ROOT, "_build")
PARTS = ("launcher", "server", "swarm", "gui", "sim")


def step(msg):
    print("\n" + "=" * 70 + "\n" + msg + "\n" + "=" * 70, flush=True)


def run(cmd, cwd=None, env=None):
    print(">", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True, shell=cmd[0].endswith(".cmd"))


def ensure_pyinstaller(python):
    if not os.path.exists(python):
        sys.exit("python not found: %s" % python)
    if subprocess.run([python, "-c", "import PyInstaller"], capture_output=True).returncode:
        print("PyInstaller missing in %s -- installing it there" % python)
        run([python, "-m", "pip", "install", "pyinstaller"])


def pyinstaller(python, spec_or_script, name, extra_env=None, extra_args=()):
    env = dict(os.environ, RELEASE_TOOLS=TOOLS, **(extra_env or {}))
    run(
        [python, os.path.join(TOOLS, "run_pyinstaller.py"), "--noconfirm", "--clean",
         "--distpath", os.path.join(BUILD, "dist"),
         "--workpath", os.path.join(BUILD, "work", name),
         *extra_args, spec_or_script],
        cwd=BUILD, env=env,
    )


def copytree(src, dst, ignore=None):
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=ignore)


def warn_dev_paths():
    """Launch code the packaged server would still point at this dev PC.
    (The D:\\ fallbacks used when running from source are fine.)"""
    found = []
    srv = os.path.join(REPO, "Xag-Server", "src", "flockwave", "server")
    swarm = open(os.path.join(srv, "swarm_autoscript.py"), encoding="utf-8").read()
    if "FIXED_WING_EXE" not in swarm:
        found.append("swarm_autoscript.py: does not launch swarm_server/medur_fixed_wing.exe")
    sim = open(os.path.join(srv, "simulation_autoscript.py"), encoding="utf-8").read()
    if re.search(r"[\"']D:\\[^\"']*\.parm", sim):
        found.append("simulation_autoscript.py: --param-file is a hard-coded D:\\ path")
    if found:
        print("\nWARNING -- the release will build, but these still point at the dev PC:")
        for f in found:
            print("   ", f)
    return found


# ----------------------------------------------------------------- parts
def build_launcher(py):
    pyinstaller(py, os.path.join(TOOLS, "launcher.py"), "launcher",
                extra_args=["--onefile", "--console", "--name", "Xag_Swarm_FixedWing_GCS",
                            "--icon", os.path.join(ICONS, "icon.ico")])


# Loaded by name at runtime, so PyInstaller can silently leave them out.
SERVER_MUST_CONTAIN = (
    "flockwave.protocols.mavlink.dialects.v20.ardupilotmega",
    "flockwave.server.ext.mavlink.driver",
    "flockwave.server.socket.globalVariable",
)


def build_server(py):
    pyinstaller(py, os.path.join(TOOLS, "server.spec"), "server",
                extra_env={"SERVER_SRC": os.path.join(SERVER_SRC_ROOT, "src")})
    toc = open(os.path.join(BUILD, "work", "server", "server", "PYZ-00.toc"),
               encoding="utf-8").read()
    missing = [m for m in SERVER_MUST_CONTAIN if "('%s'" % m not in toc]
    if missing:
        sys.exit("server exe is missing runtime modules: %s" % ", ".join(missing))
    print("server exe contains:", ", ".join(SERVER_MUST_CONTAIN))


def build_swarm(py):
    basic = os.path.join(SWARM_SRC, "swarm_tasks", "Examples", "basic_tasks")
    pyinstaller(py, os.path.join(TOOLS, "swarm.spec"), "swarm",
                extra_env={"SWARM_SRC": SWARM_SRC,
                           "PYTHONPATH": os.pathsep.join([basic, SWARM_SRC])})
    for exe in SWARM_EXES:
        if not os.path.exists(os.path.join(BUILD, "dist", "swarm_server", exe)):
            sys.exit("swarm build finished but swarm_server/%s is missing" % exe)
    print("swarm_server contains:", ", ".join(SWARM_EXES))


# The swarm program and the guided plan runner that sits next to it.
SWARM_EXES = ("medur_fixed_wing.exe", "medur_plan_runner.exe")


def build_gui():
    """Not `npm run pack`: its bundle:electron step runs electron.config twice
    and never preload.config (no preload.bundle.js -> GUI cannot reach the
    launcher), and webpack writes to webpack/public while electron-builder.json
    packages GCS-live/build. So: run the three configs, stage webpack/public +
    icons into build/ (a throwaway folder; `npm run bundle` wipes it too), then
    package. No GCS-live file is changed."""
    npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm.cmd"
    npx = shutil.which("npx.cmd") or shutil.which("npx") or "npx.cmd"
    if not os.path.isdir(os.path.join(GUI_SRC, "node_modules")):
        run([npm, "ci"], cwd=GUI_SRC)
    public = os.path.join(GUI_SRC, "webpack", "public")
    env = dict(os.environ, NODE_ENV="production")
    for cfg in ("electron.config.js", "preload.config.js", "launcher.config.js"):
        run([npx, "webpack", "--config", "webpack/" + cfg], cwd=GUI_SRC, env=env)
    for f in ("app.bundle.js", "preload.bundle.js", "launcher.bundle.js", "index.html"):
        if not os.path.exists(os.path.join(public, f)):
            sys.exit("GUI webpack output is missing %s" % f)
    stage = os.path.join(GUI_SRC, "build")
    copytree(public, stage)
    # Xagrotor tek logo (tools/release/icons): exe icon + window icon.
    shutil.copy2(os.path.join(ICONS, "icon.ico"), os.path.join(stage, "icon.ico"))
    shutil.copy2(os.path.join(ICONS, "icon.png"), os.path.join(stage, "icon.png"))
    unpacked = os.path.join(GUI_SRC, "dist", "win-unpacked")
    if os.path.exists(unpacked):
        shutil.rmtree(unpacked)
    run([npx, "electron-builder", "--dir"], cwd=GUI_SRC)
    if not os.path.isdir(unpacked):
        sys.exit("GUI build finished but %s is missing" % unpacked)
    copytree(unpacked, os.path.join(BUILD, "dist", "gui"))


SIM_SKIP = re.compile(r"(?i)^(build|dist|logs|__pycache__|\.gitignore|.*\.py|.*\.spec|"
                      r"mav.*\.parm|mav\.tlog.*|eeprom\.bin)$")


def build_sim():
    copytree(SIM_SRC, os.path.join(BUILD, "dist", "simulator"),
             ignore=lambda d, names: [n for n in names if SIM_SKIP.match(n)])


# ----------------------------------------------------------------- assemble
def server_configs(dst_conf):
    os.makedirs(dst_conf, exist_ok=True)
    for f in glob.glob(os.path.join(SERVER_SRC_ROOT, "etc", "conf", "*.jsonc")):
        text = open(f, encoding="utf-8").read()
        if '"terrain"' not in text:
            # Terrain tiles in the release folder, not the dev PC's user folder.
            text = text.replace(
                '"EXTENSIONS": {',
                '"EXTENSIONS": {\n    "terrain": {\n      "terrain_dir": "../terrain",\n'
                '      "safety_margin_m": 50\n    },', 1)
        open(os.path.join(dst_conf, os.path.basename(f)), "w", encoding="utf-8").write(text)



def assemble(version, skipped):
    name = "Xag FixedWing Swarm %s" % version
    dst = os.path.join(OUT_ROOT, name)
    step("Assembling %s" % dst)
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(dst)
    dist = os.path.join(BUILD, "dist")
    need = {"Xag_Swarm_FixedWing_GCS.exe": "launcher", "server": "server",
            "swarm_server": "swarm", "gui": "gui", "simulator": "sim"}
    for item, part in need.items():
        src = os.path.join(dist, item)
        if not os.path.exists(src):
            sys.exit("missing %s (part '%s'%s)" % (
                src, part, " was skipped and never built before" if part in skipped else ""))
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(dst, item))
        else:
            shutil.copy2(src, dst)
    for exe in SWARM_EXES:  # an older --skip swarm build has no plan runner
        if not os.path.exists(os.path.join(dst, "swarm_server", exe)):
            sys.exit("swarm_server/%s missing -- rebuild without --skip swarm" % exe)
    server_configs(os.path.join(dst, "server", "etc", "conf"))
    os.makedirs(os.path.join(dst, "terrain"), exist_ok=True)
    shutil.copy2(os.path.join(TOOLS, "xag_swarm_settings.json"), dst)
    shutil.copy2(os.path.join(REPO, "docs", "swarm_nodes.example.json"), dst)
    with open(os.path.join(dst, "VERSION.txt"), "w") as f:
        f.write(version + "\n")
    # Operator guide (tools/release/README.txt), stamped with this version.
    guide = open(os.path.join(TOOLS, "README.txt"), encoding="utf-8").read()
    stamp = "Version %s, built %s\n\n" % (version, datetime.date.today().isoformat())
    with open(os.path.join(dst, "README.txt"), "w", encoding="utf-8") as f:
        f.write(stamp + guide)
    return dst


def find_iscc():
    candidates = [
        os.environ.get("ISCC", ""),
        shutil.which("ISCC.exe") or "",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 6", "ISCC.exe"),
    ]
    return next((c for c in candidates if c and os.path.exists(c)), None)


def build_installer(version, release_dir):
    """Setup.exe like the copter release (Inno Setup). Skipped with a clear
    message if Inno Setup 6 is not installed on this PC."""
    iscc = find_iscc()
    if not iscc:
        print("\nNOTE: Inno Setup 6 not found -- no Setup.exe made (folder + zip are ready).\n"
              "      Install it (winget install JRSoftware.InnoSetup) and rebuild, or set ISCC=<path>.")
        return None
    step("Building installer")
    run([iscc, "/Q",
         "/DAppVersion=" + version,
         "/DSourceDir=" + release_dir,
         "/DOutputDir=" + OUT_ROOT,
         "/DIconFile=" + os.path.join(ICONS, "icon.ico"),
         os.path.join(TOOLS, "installer.iss")])
    setup = os.path.join(OUT_ROOT, "Xag FixedWing Swarm %s Setup.exe" % version)
    if not os.path.exists(setup):
        sys.exit("Inno Setup finished but %s is missing" % setup)
    return setup


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("version", help='e.g. V1-00 -> "Xag FixedWing Swarm V1-00"')
    p.add_argument("--skip", default="", help="comma list of: " + ",".join(PARTS))
    p.add_argument("--server-python", default=os.path.join(SERVER_SRC_ROOT, ".venv", "Scripts", "python.exe"))
    p.add_argument("--swarm-python", default=os.environ.get("XAG_SWARM_PYTHON", r"D:\nithya\myenv\Scripts\python.exe"))
    p.add_argument("--no-zip", action="store_true")
    p.add_argument("--no-installer", action="store_true", help="skip the Inno Setup Setup.exe")
    args = p.parse_args()

    if not re.fullmatch(r"[\w.\-]+", args.version):
        sys.exit("version may only contain letters, digits, '.', '-', '_' (e.g. V1-00)")
    skipped = {s.strip() for s in args.skip.split(",") if s.strip()}
    bad = skipped - set(PARTS)
    if bad:
        sys.exit("unknown --skip part(s): %s" % ", ".join(sorted(bad)))

    os.makedirs(BUILD, exist_ok=True)
    with open(os.path.join(OUT_ROOT, ".gitignore"), "w") as f:
        f.write("# generated by tools/build_release.py -- never commit\n*\n")
    warn_dev_paths()

    builders = {
        "launcher": lambda: build_launcher(args.server_python),
        "server": lambda: build_server(args.server_python),
        "swarm": lambda: build_swarm(args.swarm_python),
        "gui": build_gui,
        "sim": build_sim,
    }
    if {"launcher", "server"} - skipped:
        ensure_pyinstaller(args.server_python)
    if "swarm" not in skipped:
        ensure_pyinstaller(args.swarm_python)
    for part in PARTS:
        if part in skipped:
            print("\n(skipping %s -- reusing previous build)" % part)
            continue
        step("Building %s" % part)
        builders[part]()

    dst = assemble(args.version, skipped)
    if not args.no_zip:
        step("Zipping")
        shutil.make_archive(dst, "zip", OUT_ROOT, os.path.basename(dst))
    setup = None if args.no_installer else build_installer(args.version, dst)
    print("\nDONE: %s" % dst)
    if setup:
        print("INSTALLER: %s" % setup)
    leftover = warn_dev_paths()
    if leftover:
        print("(see warnings above)")


if __name__ == "__main__":
    main()
