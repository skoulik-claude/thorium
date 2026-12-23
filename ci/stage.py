#!/usr/bin/env python3
"""One stage of the chained Windows build of Thorium on GitHub Actions.

Subcommands, run in this order across jobs:

  prepare   fetch Chromium, apply Thorium and our changes to it, configure
            out/thorium (first stage only)
  build     bring a restored tree up to our current changes, then run Ninja
            until done or until a deadline; exit 124 when the deadline stopped
            it, so the workflow saves the tree for the next stage
  package   turn the mini installer into the release files
"""

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

WORK = Path(os.environ.get("THORIUM_CI_WORK", r"D:\b"))
SRC = WORK / "src"
OUT = SRC / "out" / "thorium"
DEPOT_TOOLS = WORK / "depot_tools"
DIST = WORK / "dist"
THORIUM = Path(__file__).resolve().parent.parent
PATCHES = THORIUM / "ci" / "patches"
ARGS_SOURCE = THORIUM / "other" / "AVX2" / "win_AVX2_args.gn"
SEVEN_ZIP = Path(r"C:\Program Files\7-Zip\7z.exe")

DEPOT_TOOLS_URL = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"
CHROMIUM_URL = "https://chromium.googlesource.com/chromium/src.git"
# The browser and its installer. Not thorium_all, which adds the developer tools
# (Content Shell, ChromeDriver) that Thorium ships separately.
BUILD_TARGET = "thorium_installer"
DEADLINE_EXIT = 124

# The Chromium tag to build, for the security fixes released since the one
# Thorium's version.py names; a newer one there takes precedence.
CHROMIUM_VERSION = "159.0.8154.113"

# Thorium patches taken out again after its setup.py has applied them all.
DROPPED_THORIUM_PATCHES = (
    # Stops Windows marking downloads as coming from the internet, the mark
    # SmartScreen and Office's Protected View act on.
    "disable-download-quarantine.patch",
    # Installs a bundled uBlock Origin in new profiles.
    "preinstall-ublock-origin.patch",
)

# GN arguments changed from Thorium's AVX2 Windows set, and why.
GN_OVERRIDES = {
    # No Widevine DRM: neither Google's CDM in the package, which may not be
    # redistributed, nor the code that downloads and loads it.
    "enable_widevine": "false",
    "bundle_widevine_cdm": "false",
    # The device ID handed to DRM modules; on Windows it does not compile
    # without RLZ, which is off below.
    "enable_cdm_storage_id": "false",
    # Google's promotion tracking.
    "enable_rlz": "false",
    # The FTP client Thorium restores.
    "disable_ftp_support": "true",
    # The search for Cast devices on the local network. mDNS itself stays on
    # (enable_mdns): WebRTC uses it to hide the local IP address from sites.
    "enable_service_discovery": "false",
    # WebXR headsets.
    "enable_vr": "false",
    "enable_openxr": "false",
    # Chrome Remote Desktop, a separate program.
    "enable_remoting": "false",
    # Ninja, not Siso: Ninja stops cleanly on Ctrl-Break, which the stage
    # deadline relies on.
    "use_siso": "false",
}


def log(message: str) -> None:
    print(f"[stage] {message}", flush=True)


def run(command: list[str | Path], cwd: Path | None = None) -> None:
    printable = subprocess.list2cmdline([str(part) for part in command])
    log(f"{cwd or Path.cwd()}> {printable}")
    subprocess.run([str(part) for part in command], cwd=cwd, check=True)


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def chromium_version() -> str:
    text = (THORIUM / "version.py").read_text(encoding="utf-8")
    match = re.search(r'^THORIUM_VERSION = "([0-9.]+)"', text, re.MULTILINE)
    if not match:
        sys.exit("cannot read THORIUM_VERSION from version.py")
    return max(CHROMIUM_VERSION, match.group(1), key=version_key)


VS2026 = Path(r"C:\Program Files\Microsoft Visual Studio\18\Enterprise")


def build_environment(update_depot_tools: bool = False) -> None:
    # Use the installed Visual Studio, not Google's internal toolchain package.
    os.environ["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
    if VS2026.is_dir():
        os.environ["vs2026_install"] = str(VS2026)
    # depot_tools updates and bootstraps its own Python on first use; after
    # that, every stage must use the same copy (it travels in the saved tree).
    os.environ["DEPOT_TOOLS_UPDATE"] = "1" if update_depot_tools else "0"
    os.environ["PATH"] = str(DEPOT_TOOLS) + os.pathsep + os.environ["PATH"]


def gclient() -> list[str]:
    return ["cmd", "/c", str(DEPOT_TOOLS / "gclient.bat")]


def write_args() -> bool:
    """Write out/thorium/args.gn; return whether that changed it."""
    lines = ARGS_SOURCE.read_text(encoding="utf-8").splitlines()
    seen = set()
    result = []
    for line in lines:
        name = line.split("=", 1)[0].strip()
        if name in GN_OVERRIDES:
            line = f"{name} = {GN_OVERRIDES[name]}"
            seen.add(name)
        result.append(line)
    result += [f"{name} = {value}" for name, value in GN_OVERRIDES.items()
               if name not in seen]
    text = "\n".join(result) + "\n"
    path = OUT / "args.gn"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    OUT.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    log("args.gn:\n" + text)
    return True


def git_apply(patch: Path, *options: str) -> subprocess.CompletedProcess:
    # A restored tree has no .git, so nothing but this keeps the runner's
    # core.autocrlf from giving the patched files CRLF endings.
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "apply", *options, str(patch)],
        cwd=SRC, capture_output=True, text=True, encoding="utf-8",
        errors="replace")


def ensure_patch(patch: Path, *, applied: bool) -> None:
    """Apply a patch to the tree, or take it out, unless that is done already."""
    there = [] if applied else ["--reverse"]
    back = ["--reverse"] if applied else []
    state = "applied" if applied else "taken out"
    attempt = git_apply(patch, "--check", *there)
    if attempt.returncode == 0:
        git_apply(patch, *there).check_returncode()
        log(f"{patch.name}: {state}")
    elif git_apply(patch, "--check", *back).returncode == 0:
        log(f"{patch.name}: already {state}")
    else:
        sys.exit(f"{patch.name} cannot be {state}:\n{attempt.stderr}")


def apply_our_changes() -> None:
    """Bring the tree to this commit's changes to Thorium, and configure it.

    Before every build, not only in prepare, so that a run resuming an older
    run's tree picks up a patch, a dropped patch or a GN argument added since.
    It does not notice one removed since, nor a change to Thorium itself: those
    need a fresh run.
    """
    fields = dict(line.split("=", 1) for line in
                  (SRC / "chrome" / "VERSION").read_text().split())
    tree = ".".join(fields[name] for name in ("MAJOR", "MINOR", "BUILD", "PATCH"))
    if tree != chromium_version():
        sys.exit(f"the tree is Chromium {tree}, not {chromium_version()}: "
                 "start a fresh run")
    for name in DROPPED_THORIUM_PATCHES:
        ensure_patch(THORIUM / "other" / name, applied=False)
    for patch in sorted(PATCHES.glob("*.patch")):
        ensure_patch(patch, applied=True)
    if write_args() or not (OUT / "build.ninja").exists():
        run([SRC / "buildtools" / "win" / "gn.exe", "gen", OUT], cwd=SRC)


def prepare(_: argparse.Namespace) -> None:
    version = chromium_version()
    log(f"Chromium {version}")
    WORK.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "--depth=1", DEPOT_TOOLS_URL, DEPOT_TOOLS])
    build_environment(update_depot_tools=True)
    # Bootstraps depot_tools' own git, CIPD tools and python3, which the build
    # calls; running gclient for this would only print its usage text.
    run(["cmd", "/c", DEPOT_TOOLS / "update_depot_tools.bat"], cwd=WORK)
    build_environment()
    (WORK / ".gclient").write_text(
        "solutions = [{\n"
        '  "name": "src",\n'
        f'  "url": "{CHROMIUM_URL}",\n'
        '  "managed": False,\n'
        '  "custom_deps": {},\n'
        '  "custom_vars": {"checkout_pgo_profiles": True},\n'
        "}]\n"
        'target_os = ["win"]\n',
        encoding="utf-8",
    )
    # Shallow, since a CI disk cannot hold the full history.
    run(gclient() + ["sync", "--revision", f"src@refs/tags/{version}",
                     "--no-history", "--shallow", "--nohooks", "--jobs=8"],
        cwd=WORK)
    run(gclient() + ["runhooks"], cwd=WORK)
    run([sys.executable, THORIUM / "setup.py", "--avx2",
         f"--chromium-src={SRC}", f"--thorium-root={THORIUM}"], cwd=THORIUM)
    apply_our_changes()
    disk_report()


def disk_report() -> None:
    for drive in ("C:\\", "D:\\"):
        if Path(drive).exists():
            usage = shutil.disk_usage(drive)
            log(f"{drive} free {usage.free / 2**30:.0f} of "
                f"{usage.total / 2**30:.0f} GiB")


def build(args: argparse.Namespace) -> int:
    build_environment()
    apply_our_changes()
    ninja = SRC / "third_party" / "ninja" / "ninja.exe"
    environment = dict(os.environ, NINJA_STATUS="[%f/%t %es] ")
    remaining = args.deadline - time.time()
    if remaining < 60:
        log("deadline reached before the build started")
        return DEADLINE_EXIT
    # -k 0: after an error, build everything that does not depend on it, so that
    # one run shows every error and a fixed run has little left to do.
    command = [str(ninja), "-C", str(OUT), "-j", str(args.jobs), "-k", "0",
               BUILD_TARGET]
    log(f"{subprocess.list2cmdline(command)} (up to {remaining / 60:.0f} min)")
    process = subprocess.Popen(
        command, cwd=SRC, env=environment,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        returncode = process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        # Ctrl-Break makes Ninja stop its jobs and delete their partial
        # outputs, so the next stage resumes from a consistent tree.
        log("deadline: sending Ctrl-Break to Ninja")
        process.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            process.wait(timeout=180)
        except subprocess.TimeoutExpired:
            log("Ninja did not stop; killing it")
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)])
            process.wait()
        disk_report()
        return DEADLINE_EXIT
    if returncode != 0:
        log(f"Ninja failed with exit code {returncode}")
        return returncode
    disk_report()
    return 0


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def package(_: argparse.Namespace) -> None:
    version = chromium_version()
    installers = sorted(OUT.glob("*mini_installer*.exe"))
    if len(installers) != 1:
        sys.exit(f"expected one mini installer in {OUT}, found {installers}")
    DIST.mkdir(parents=True, exist_ok=True)
    installer = DIST / f"Thorium_AVX2_{version}_mini_installer.exe"
    shutil.copy2(installers[0], installer)
    portable = DIST / f"Thorium_AVX2_{version}_portable.zip"
    run([sys.executable, THORIUM / "infra" / "portable" / "portable.py",
         "--platform", "windows", "--input", installers[0],
         "--seven-zip", SEVEN_ZIP, "--expected-version", version,
         "--output", portable])
    sums = [f"{sha256(path)} *{path.name}" for path in (installer, portable)]
    # LF endings: these files are read on Linux by the release job, where a
    # Windows CR ended up in the release tag.
    (DIST / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n",
                                         encoding="utf-8", newline="\n")
    (DIST / "VERSION").write_text(version + "\n", encoding="utf-8",
                                  newline="\n")
    log("\n".join(sums))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").set_defaults(handler=prepare)
    build_parser = commands.add_parser("build")
    build_parser.add_argument("--deadline", type=float, required=True,
                              help="Unix time at which to stop Ninja")
    build_parser.add_argument("--jobs", type=int, default=4)
    build_parser.set_defaults(handler=build)
    commands.add_parser("package").set_defaults(handler=package)
    args = parser.parse_args()
    return args.handler(args) or 0


if __name__ == "__main__":
    sys.exit(main())
