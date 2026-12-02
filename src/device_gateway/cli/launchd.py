"""launchd integration (M4): signed DeviceGateway.app wrapper + plist + bootstrap/bootout."""

from __future__ import annotations

import contextlib
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..core import paths

LABEL = "io.local.devicegateway"
APP_NAME = "DeviceGateway"
PLIST_NAME = f"{LABEL}.plist"
THROTTLE_INTERVAL = 10
_LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework"
    "/Frameworks/LaunchServices.framework/Support/lsregister"
)
_TMP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")

_WRAPPER_C = """\
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t g_child = -1;

static void forward_sig(int sig) {
    pid_t pid = (pid_t)g_child;
    if (pid > 0) {
        kill(pid, sig);
    }
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: DeviceGateway <executable> [args...]\\n");
        return 2;
    }
    int arg_off = 1;
    if (strcmp(argv[1], "--exec-wait") == 0) {
        if (argc < 3) {
            fprintf(stderr, "usage: DeviceGateway --exec-wait <executable> [args...]\\n");
            return 2;
        }
        arg_off = 2;
    }
    struct sigaction sa;
    sa.sa_handler = forward_sig;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_RESTART;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    pid_t child = -1;
    int rc = posix_spawn(&child, argv[arg_off], NULL, NULL, &argv[arg_off], environ);
    if (rc != 0) {
        errno = rc;
        perror("posix_spawn");
        return 127;
    }
    g_child = (sig_atomic_t)child;

    int status = 0;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) {
            return 1;
        }
    }
    if (WIFEXITED(status)) {
        return WEXITSTATUS(status);
    }
    if (WIFSIGNALED(status)) {
        return 128 + WTERMSIG(status);
    }
    return 1;
}
"""


class LaunchdError(Exception):
    pass


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / PLIST_NAME


def app_bundle_path() -> Path:
    return Path.home() / "Applications" / f"{APP_NAME}.app"


def app_executable_path() -> Path:
    return app_bundle_path() / "Contents" / "MacOS" / APP_NAME


def dg_path() -> str:
    if env_bin := os.environ.get("DG_BIN"):
        p = Path(env_bin)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise LaunchdError(f"`DG_BIN` is not an executable file: {env_bin}")
    for candidate in (Path(sys.executable).parent / "dg", repo_root() / ".venv" / "bin" / "dg"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if dg := shutil.which("dg"):
        return dg
    raise LaunchdError("`dg` executable not found; run `uv sync` and retry.")


def logs_dir() -> Path:
    return paths.dg_home() / "logs"


def render_app_info_plist() -> dict[str, Any]:
    return {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": APP_NAME,
        "CFBundleExecutable": APP_NAME,
        "CFBundleIdentifier": LABEL,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSAppleEventsUsageDescription": (
            "DeviceGateway executes owner-authorized AppleScript and app automation."
        ),
        "NSDesktopFolderUsageDescription": (
            "DeviceGateway accesses Desktop files when authorized by the owner."
        ),
        "NSDocumentsFolderUsageDescription": (
            "DeviceGateway accesses Documents files when authorized by the owner."
        ),
        "NSDownloadsFolderUsageDescription": (
            "DeviceGateway accesses Downloads files when authorized by the owner."
        ),
    }


def _tool_path(name: str) -> str:
    if found := shutil.which(name):
        return found
    usr_bin = Path("/usr/bin") / name
    if usr_bin.is_file() and os.access(usr_bin, os.X_OK):
        return str(usr_bin)
    raise LaunchdError(f"`{name}` not found (install Xcode Command Line Tools).")


def _register_launch_services(bundle: Path, *, unregister: bool = False) -> None:
    if str(bundle).startswith(_TMP_PREFIXES) or not Path(_LSREGISTER).is_file():
        return
    flag = "-u" if unregister else "-f"
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(  # noqa: S603
            [_LSREGISTER, flag, str(bundle)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


def _has_menubar_bundle(bundle: Path | None = None) -> bool:
    target = bundle or app_bundle_path()
    return (target / "Contents" / "Resources" / "gateway" / "pyproject.toml").is_file()


def ensure_app_bundle() -> Path:
    """Create or reuse ~/Applications/DeviceGateway.app with a stable ad-hoc signature."""
    bundle = app_bundle_path()
    contents = bundle / "Contents"
    info_path = contents / "Info.plist"
    exe_path = contents / "MacOS" / APP_NAME
    stamp_path = contents / "Resources" / "build.sha256"
    codesign = _tool_path("codesign")

    # Preserve an existing valid Swift Menu Bar DeviceGateway.app bundle untouched.
    if exe_path.is_file() and info_path.is_file() and _has_menubar_bundle(bundle):
        verify = subprocess.run(  # noqa: S603
            [codesign, "--verify", "--deep", "--strict", str(bundle)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if verify.returncode == 0:
            _register_launch_services(bundle)
            return bundle

    build_script = repo_root() / "scripts" / "build-app.sh"
    if not str(bundle).startswith(_TMP_PREFIXES) and build_script.is_file():
        built = subprocess.run(  # noqa: S603
            [str(build_script), "--bundle-out", str(bundle), "--no-dmg", "--no-install"],
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
        )
        if built.returncode == 0:
            _register_launch_services(bundle)
            return bundle
        detail = (built.stderr or built.stdout).strip()
        raise LaunchdError(f"failed to build {APP_NAME}.app via build-app.sh: {detail}")

    info_bytes = plistlib.dumps(render_app_info_plist(), fmt=plistlib.FMT_XML)
    stamp = hashlib.sha256(info_bytes + b"\0" + _WRAPPER_C.encode("utf-8")).hexdigest()

    if (
        exe_path.is_file()
        and info_path.is_file()
        and stamp_path.is_file()
        and stamp_path.read_text(encoding="utf-8").strip() == stamp
    ):
        verify = subprocess.run(  # noqa: S603
            [codesign, "--verify", "--deep", "--strict", str(bundle)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if verify.returncode == 0:
            _register_launch_services(bundle)
            return bundle

    cc = _tool_path("cc")
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    stamp_path.parent.mkdir(parents=True, exist_ok=True)
    info_path.write_bytes(info_bytes)

    compiled = subprocess.run(  # noqa: S603
        [cc, "-O2", "-Wall", "-Wextra", "-x", "c", "-", "-o", str(exe_path)],
        input=_WRAPPER_C,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if compiled.returncode != 0:
        detail = (compiled.stderr or compiled.stdout).strip()
        raise LaunchdError(f"failed to compile {APP_NAME}.app wrapper: {detail}")
    exe_path.chmod(0o755)
    stamp_path.write_text(stamp + "\n", encoding="utf-8")

    signed = subprocess.run(  # noqa: S603
        [codesign, "--force", "--sign", "-", "--identifier", LABEL, str(bundle)],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if signed.returncode != 0:
        detail = (signed.stderr or signed.stdout).strip()
        raise LaunchdError(f"codesign failed for {bundle}: {detail}")
    _register_launch_services(bundle)
    return bundle


def render_plist(port: int | None = None) -> dict[str, Any]:
    if _has_menubar_bundle():
        args = [
            str(app_executable_path()),
            *(["--port", str(port)] if port is not None else []),
        ]
    else:
        args = [
            str(app_executable_path()),
            dg_path(),
            "serve",
            *(["--port", str(port)] if port is not None else []),
        ]
    return {
        "Label": LABEL,
        "AssociatedBundleIdentifiers": [LABEL],
        "ProgramArguments": args,
        "WorkingDirectory": str(repo_root()),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StandardOutPath": str(logs_dir() / "dg-server.out.log"),
        "StandardErrorPath": str(logs_dir() / "dg-server.err.log"),
        "EnvironmentVariables": {
            "DG_HOME": str(paths.dg_home()),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        },
    }


def render_plist_xml(port: int | None = None) -> bytes:
    return plistlib.dumps(render_plist(port), fmt=plistlib.FMT_XML)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            ["launchctl", *args], capture_output=True, text=True, timeout=30, check=False
        )
    except FileNotFoundError as exc:
        raise LaunchdError("launchctl not found; is this macOS?") from exc
    except subprocess.TimeoutExpired as exc:
        raise LaunchdError(f"launchctl {' '.join(args)} timed out") from exc


def install(port: int | None = None) -> Path:
    dg = dg_path()
    bundle = ensure_app_bundle()
    paths.ensure_dirs()
    logs_dir().mkdir(parents=True, exist_ok=True)
    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    target = f"{_domain()}/{LABEL}"
    bootout = _launchctl("bootout", target)
    plist.write_bytes(render_plist_xml(port))
    res = _launchctl("bootstrap", _domain(), str(plist))
    if res.returncode != 0 and bootout.returncode == 0:
        # `launchctl bootout` unwinds long-lived agents asynchronously; wait briefly before retry.
        deadline = time.monotonic() + 5.0
        while res.returncode != 0 and time.monotonic() < deadline:
            time.sleep(0.25)
            res = _launchctl("bootstrap", _domain(), str(plist))
    if res.returncode != 0:
        raise LaunchdError(
            f"launchctl bootstrap failed (exit {res.returncode}): "
            f"{(res.stderr or res.stdout).strip()}\nplist: {plist}\napp: {bundle}\ndg: {dg}"
        )
    return plist


def uninstall(*, remove_app: bool = False) -> bool:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    plist = plist_path()
    removed = False
    if plist.exists():
        plist.unlink()
        removed = True
    if remove_app and (bundle := app_bundle_path()).exists():
        _register_launch_services(bundle, unregister=True)
        shutil.rmtree(bundle)
    return removed
