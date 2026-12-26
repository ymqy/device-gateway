"""macOS service lifecycle: headless TCC attribution bundle, launchd agents, and TCC probes."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..core import config
from ..core.utils import atomic_write

LABEL = "io.local.devicegateway"
TUNNEL_LABEL = "io.local.dg-tunnel"
APP_NAME = "DeviceGateway"
PLIST_NAME = f"{LABEL}.plist"
TUNNEL_PLIST_NAME = f"{TUNNEL_LABEL}.plist"
SYSTEMD_UNIT = "device-gateway.service"
SYSTEMD_TUNNEL_UNIT = "dg-tunnel.service"
THROTTLE_INTERVAL = 10


def is_linux() -> bool:
    return sys.platform.startswith("linux")

PRIVACY_PANES: dict[str, str] = {
    "accessibility": (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    ),
    "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "automation": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation",
    "files": "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders",
}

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

# CoreServices AEDataModel.h uses `#pragma options align=mac68k` (_pack_ = 2, sizeof(AEDesc) == 12).
_TCC_PROBE_SCRIPT = """\
import ctypes, json, sys

class AEDesc(ctypes.Structure):
    _pack_ = 2
    _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]

lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
lib.AECreateDesc.argtypes = [
    ctypes.c_uint32, ctypes.c_char_p, ctypes.c_ssize_t, ctypes.POINTER(AEDesc)
]
lib.AECreateDesc.restype = ctypes.c_int16
lib.AEDisposeDesc.argtypes = [ctypes.POINTER(AEDesc)]
lib.AEDisposeDesc.restype = ctypes.c_int16
lib.AEDeterminePermissionToAutomateTarget.argtypes = [
    ctypes.POINTER(AEDesc), ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint8
]
lib.AEDeterminePermissionToAutomateTarget.restype = ctypes.c_int32

TYPE_BUNDLE_ID = 0x62756E64  # 'bund'
TYPE_WILDCARD = 0x2A2A2A2A   # '****'
MAP = {0: "authorized", -1743: "denied", -1744: "not_determined", -600: "not_running"}

targets = json.loads(sys.argv[1])
prompt = 1 if sys.argv[2] == "1" else 0
out = {}
for bundle_id in targets:
    raw = bundle_id.encode("utf-8")
    desc = AEDesc()
    err = lib.AECreateDesc(TYPE_BUNDLE_ID, raw, len(raw), ctypes.byref(desc))
    if err != 0:
        out[bundle_id] = f"error:{err}"
        continue
    try:
        rc = int(lib.AEDeterminePermissionToAutomateTarget(
            ctypes.byref(desc), TYPE_WILDCARD, TYPE_WILDCARD, prompt
        ))
        out[bundle_id] = MAP.get(rc, f"osstatus:{rc}")
    finally:
        lib.AEDisposeDesc(ctypes.byref(desc))
print(json.dumps(out))
"""


class ServiceError(Exception):
    pass


LaunchdError = ServiceError


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / PLIST_NAME


def tunnel_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / TUNNEL_PLIST_NAME


def systemd_user_dir() -> Path:
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        return Path(xdg).expanduser() / "systemd" / "user"
    return Path.home() / ".config" / "systemd" / "user"


def systemd_unit_path() -> Path:
    return systemd_user_dir() / SYSTEMD_UNIT


def systemd_tunnel_unit_path() -> Path:
    return systemd_user_dir() / SYSTEMD_TUNNEL_UNIT


def service_file_path() -> Path:
    return systemd_unit_path() if is_linux() else plist_path()


def tunnel_service_file_path() -> Path:
    return systemd_tunnel_unit_path() if is_linux() else tunnel_plist_path()


def app_bundle_path() -> Path:
    return config.libexec_dir() / f"{APP_NAME}.app"


def _legacy_applications_bundle_path() -> Path:
    return Path.home() / "Applications" / f"{APP_NAME}.app"


def app_executable_path() -> Path:
    return app_bundle_path() / "Contents" / "MacOS" / APP_NAME


def logs_dir() -> Path:
    return config.logs_dir()


def _is_ephemeral_tmp(path: Path) -> bool:
    for candidate in (str(path), str(path.resolve())):
        if candidate.startswith(_TMP_PREFIXES):
            return True
    return False


def _remove_path(target: Path) -> bool:
    """Move user-space files/bundles to macOS Trash; clean ephemeral /tmp paths directly."""
    if not target.exists() and not target.is_symlink():
        return False
    if not _is_ephemeral_tmp(target) and Path("/usr/bin/trash").is_file():
        res = subprocess.run(  # noqa: S603
            ["/usr/bin/trash", str(target)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and not target.exists():
            return True
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)
    return True


def dg_path() -> str:
    if env_bin := os.environ.get("DG_BIN"):
        p = Path(env_bin)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise ServiceError(f"`DG_BIN` is not an executable file: {env_bin}")
    if "/mise/installs/" in sys.executable.replace("\\", "/"):
        mise_shim = Path.home() / ".local" / "share" / "mise" / "shims" / "dg"
        if mise_shim.is_file() and os.access(mise_shim, os.X_OK):
            return str(mise_shim)
    for candidate in (Path(sys.executable).parent / "dg", repo_root() / ".venv" / "bin" / "dg"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if dg := shutil.which("dg"):
        return dg
    raise ServiceError("`dg` executable not found; run `uv sync` and retry.")


def cloudflared_path() -> str | None:
    if env_bin := os.environ.get("CLOUDFLARED_BIN"):
        p = Path(env_bin).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    if found := shutil.which("cloudflared"):
        return found
    for candidate in ("/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared"):
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def tunnel_config_path() -> Path:
    if raw := os.environ.get("DG_TUNNEL_CONFIG"):
        return Path(raw).expanduser()
    return Path.home() / ".cloudflared" / "config.yml"


_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def normalize_domain(raw: str) -> str:
    """Normalize a hostname or URL (`https://mac.example.com/`) into a validated hostname."""
    val = raw.strip()
    if "://" in val:
        parsed = urlparse(val)
        host = (parsed.hostname or "").strip().lower()
    else:
        host = val.split("/", 1)[0].split(":", 1)[0].strip().lower()
    if not host or not _HOSTNAME_RE.fullmatch(host):
        raise ServiceError(f"invalid public domain {raw!r} (expected e.g. `mac.example.com`).")
    return host


def extract_cloudflare_token(raw: str) -> tuple[str, str | None]:
    """Extract clean tunnel token (from raw token or `cloudflared service install`) + UUID."""
    parts = raw.strip().split()
    if not parts:
        raise ServiceError("Cloudflare tunnel token must not be empty.")
    tok = parts[-1].strip("\"'")
    if not tok or any(ch.isspace() for ch in tok):
        raise ServiceError("invalid Cloudflare tunnel token.")
    tunnel_id: str | None = None
    with contextlib.suppress(Exception):
        padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
        payload = json.loads(base64.b64decode(padded).decode("utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("t"), str):
            cand = payload["t"].strip()
            if _UUID_RE.fullmatch(cand):
                tunnel_id = cand
    return tok, tunnel_id


def configure_tunnel_files(
    *,
    hostname: str | None = None,
    token_raw: str | None = None,
    local_host: str = "127.0.0.1",
    local_port: int = 7788,
) -> dict[str, Path]:
    """Write `~/.cloudflared/dg-tunnel.token` (0600) and `config.yml` (0600) automatically."""
    cfg_yml = tunnel_config_path()
    cf_dir = cfg_yml.parent
    cf_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        cf_dir.chmod(0o700)

    written: dict[str, Path] = {}
    tunnel_id: str | None = None

    if token_raw is not None and token_raw.strip():
        tok, tunnel_id = extract_cloudflare_token(token_raw)
        tok_file = resolve_tunnel_token_file() or (cf_dir / "dg-tunnel.token")
        atomic_write(tok_file, tok + "\n", mode=0o600)
        written["token_file"] = tok_file
    elif (existing_tok_file := resolve_tunnel_token_file()) is not None:
        with contextlib.suppress(OSError, ServiceError):
            _, tunnel_id = extract_cloudflare_token(
                existing_tok_file.read_text(encoding="utf-8", errors="replace")
            )

    if tunnel_id is None and cfg_yml.is_file():
        with contextlib.suppress(OSError):
            for line in cfg_yml.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lstrip().startswith("tunnel:"):
                    cand = line.split(":", 1)[1].strip().strip("\"'")
                    if cand:
                        tunnel_id = cand
                        break

    if hostname:
        clean_host = normalize_domain(hostname)
        lines: list[str] = []
        if tunnel_id:
            lines.append(f"tunnel: {tunnel_id}")
        lines.extend(
            [
                "ingress:",
                f"  - hostname: {clean_host}",
                f"    service: http://{local_host}:{int(local_port)}",
                "  - service: http_status:404",
            ]
        )
        atomic_write(cfg_yml, "\n".join(lines) + "\n", mode=0o600)
        written["config_yml"] = cfg_yml

    return written


def resolve_tunnel_token_file() -> Path | None:
    if env_file := os.environ.get("TUNNEL_TOKEN_FILE", "").strip():
        p = Path(env_file).expanduser()
        return p if p.is_file() else None
    cf_dir = tunnel_config_path().parent
    if not cf_dir.is_dir():
        return None
    token_files = sorted(p for p in cf_dir.glob("*.token") if p.is_file())
    return token_files[0] if len(token_files) == 1 else None


def resolve_tunnel_token() -> str | None:
    if env_tok := os.environ.get("TUNNEL_TOKEN", "").strip():
        return env_tok
    return None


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
        "LSBackgroundOnly": True,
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
    raise ServiceError(f"`{name}` not found (install Xcode Command Line Tools).")


def _register_launch_services(bundle: Path, *, unregister: bool = False) -> None:
    if _is_ephemeral_tmp(bundle) or not Path(_LSREGISTER).is_file():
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


def _cleanup_legacy_applications_bundle() -> None:
    legacy = _legacy_applications_bundle_path()
    if legacy != app_bundle_path() and (legacy.exists() or legacy.is_symlink()):
        _register_launch_services(legacy, unregister=True)
        _remove_path(legacy)


def ensure_app_bundle() -> Path:
    """Create or reuse `<DG_HOME>/libexec/DeviceGateway.app` headless TCC helper bundle."""
    _cleanup_legacy_applications_bundle()
    bundle = app_bundle_path()
    contents = bundle / "Contents"
    info_path = contents / "Info.plist"
    exe_path = contents / "MacOS" / APP_NAME
    stamp_path = contents / "Resources" / "build.sha256"
    legacy_gateway_dir = contents / "Resources" / "gateway"
    codesign = _tool_path("codesign")

    info_bytes = plistlib.dumps(render_app_info_plist(), fmt=plistlib.FMT_XML)
    stamp = hashlib.sha256(info_bytes + b"\0" + _WRAPPER_C.encode("utf-8")).hexdigest()

    if (
        exe_path.is_file()
        and info_path.is_file()
        and stamp_path.is_file()
        and not legacy_gateway_dir.exists()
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

    if legacy_gateway_dir.exists():
        _remove_path(legacy_gateway_dir)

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
        raise ServiceError(f"failed to compile {APP_NAME}.app wrapper: {detail}")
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
        raise ServiceError(f"codesign failed for {bundle}: {detail}")
    _register_launch_services(bundle)
    return bundle


def render_plist(port: int | None = None) -> dict[str, Any]:
    args = [
        str(app_executable_path()),
        dg_path(),
        "serve",
        *(["--port", str(port)] if port is not None else []),
    ]
    workdir = repo_root() if (repo_root() / "pyproject.toml").is_file() else Path.home()
    return {
        "Label": LABEL,
        "AssociatedBundleIdentifiers": [LABEL],
        "ProgramArguments": args,
        "WorkingDirectory": str(workdir),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StandardOutPath": str(logs_dir() / "dg-server.out.log"),
        "StandardErrorPath": str(logs_dir() / "dg-server.err.log"),
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "DG_HOME": str(config.dg_home()),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        },
    }


def render_plist_xml(port: int | None = None) -> bytes:
    return plistlib.dumps(render_plist(port), fmt=plistlib.FMT_XML)


def render_tunnel_plist(
    *,
    cf_bin: str | None = None,
    cfg_yml: Path | None = None,
    token_file: Path | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    resolved_cf = cf_bin or cloudflared_path()
    if not resolved_cf:
        raise ServiceError(
            "`cloudflared` not found on PATH (install via `brew install cloudflared`)."
        )
    resolved_cfg = cfg_yml or tunnel_config_path()
    resolved_tok_file = token_file if token_file is not None else resolve_tunnel_token_file()
    resolved_tok = token if token is not None else resolve_tunnel_token()
    if not resolved_cfg.is_file() and resolved_tok_file is None and not resolved_tok:
        raise ServiceError(
            f"tunnel config missing at {resolved_cfg} (and no *.token / TUNNEL_TOKEN found)."
        )
    args = [resolved_cf, "tunnel"]
    if resolved_cfg.is_file():
        args.extend(["--config", str(resolved_cfg)])
    args.append("run")
    env_vars: dict[str, str] = {
        "HOME": str(Path.home()),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
    }
    if resolved_tok_file is not None:
        env_vars["TUNNEL_TOKEN_FILE"] = str(resolved_tok_file)
    elif resolved_tok:
        env_vars["TUNNEL_TOKEN"] = resolved_tok
    return {
        "Label": TUNNEL_LABEL,
        "ProgramArguments": args,
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StandardOutPath": str(logs_dir() / "dg-tunnel.out.log"),
        "StandardErrorPath": str(logs_dir() / "dg-tunnel.err.log"),
    }


def render_tunnel_plist_xml(
    *,
    cf_bin: str | None = None,
    cfg_yml: Path | None = None,
    token_file: Path | None = None,
    token: str | None = None,
) -> bytes:
    return plistlib.dumps(
        render_tunnel_plist(
            cf_bin=cf_bin, cfg_yml=cfg_yml, token_file=token_file, token=token
        ),
        fmt=plistlib.FMT_XML,
    )


def render_systemd_unit(port: int | None = None) -> str:
    workdir = repo_root() if (repo_root() / "pyproject.toml").is_file() else Path.home()
    dg_bin = dg_path()
    port_arg = f" --port {int(port)}" if port is not None else ""
    path_env = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    ldir = logs_dir()
    return (
        "[Unit]\n"
        "Description=DeviceGateway MCP Service\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={workdir}\n"
        f'ExecStart="{dg_bin}" serve{port_arg}\n'
        "Restart=always\n"
        "RestartSec=5\n"
        f'Environment="HOME={Path.home()}"\n'
        f'Environment="DG_HOME={config.dg_home()}"\n'
        f'Environment="PATH={path_env}"\n'
        f"StandardOutput=append:{ldir / 'dg-server.out.log'}\n"
        f"StandardError=append:{ldir / 'dg-server.err.log'}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_tunnel_systemd_unit(
    *,
    cf_bin: str | None = None,
    cfg_yml: Path | None = None,
    token_file: Path | None = None,
    token: str | None = None,
) -> str:
    resolved_cf = cf_bin or cloudflared_path()
    if not resolved_cf:
        raise ServiceError("`cloudflared` not found on PATH.")
    resolved_cfg = cfg_yml or tunnel_config_path()
    resolved_tok_file = token_file if token_file is not None else resolve_tunnel_token_file()
    resolved_tok = token if token is not None else resolve_tunnel_token()
    if not resolved_cfg.is_file() and resolved_tok_file is None and not resolved_tok:
        raise ServiceError(
            f"tunnel config missing at {resolved_cfg} (and no *.token / TUNNEL_TOKEN found)."
        )
    cfg_arg = f' --config "{resolved_cfg}"' if resolved_cfg.is_file() else ""
    path_env = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env_lines = [
        f'Environment="HOME={Path.home()}"',
        f'Environment="PATH={path_env}"',
    ]
    if resolved_tok_file is not None:
        env_lines.append(f'Environment="TUNNEL_TOKEN_FILE={resolved_tok_file}"')
    elif resolved_tok:
        env_lines.append(f'Environment="TUNNEL_TOKEN={resolved_tok}"')
    ldir = logs_dir()
    return (
        "[Unit]\n"
        "Description=DeviceGateway Cloudflare Tunnel\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f'ExecStart="{resolved_cf}" tunnel{cfg_arg} run\n'
        "Restart=always\n"
        "RestartSec=5\n"
        + "\n".join(env_lines)
        + "\n"
        f"StandardOutput=append:{ldir / 'dg-tunnel.out.log'}\n"
        f"StandardError=append:{ldir / 'dg-tunnel.err.log'}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _systemctl_user(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ServiceError("systemctl not found on this Linux host") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceError(f"systemctl --user {' '.join(args)} timed out") from exc


def _systemd_unit_for_label(label: str) -> str:
    if label in (TUNNEL_LABEL, SYSTEMD_TUNNEL_UNIT):
        return SYSTEMD_TUNNEL_UNIT
    return SYSTEMD_UNIT


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            ["launchctl", *args], capture_output=True, text=True, timeout=30, check=False
        )
    except FileNotFoundError as exc:
        raise ServiceError("launchctl not found; is this macOS?") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceError(f"launchctl {' '.join(args)} timed out") from exc


def is_service_loaded(label: str = LABEL) -> bool:
    if is_linux():
        unit = _systemd_unit_for_label(label)
        with contextlib.suppress(ServiceError):
            return _systemctl_user("is-active", "--quiet", unit).returncode == 0
        return False
    with contextlib.suppress(ServiceError):
        return _launchctl("print", f"{_domain()}/{label}").returncode == 0
    return False


def _install_systemd_unit(unit_name: str, unit_path: Path, content: str) -> Path:
    config.ensure_dirs()
    logs_dir().mkdir(parents=True, exist_ok=True)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(unit_path, content, mode=0o644)
    reload_res = _systemctl_user("daemon-reload")
    if reload_res.returncode != 0:
        detail = (reload_res.stderr or reload_res.stdout).strip()
        raise ServiceError(f"systemctl --user daemon-reload failed: {detail}")
    en_res = _systemctl_user("enable", "--now", unit_name)
    if en_res.returncode != 0:
        detail = (en_res.stderr or en_res.stdout).strip()
        raise ServiceError(f"systemctl --user enable --now {unit_name} failed: {detail}")
    _systemctl_user("restart", unit_name)
    return unit_path


def _bootstrap_plist(label: str, plist: Path, xml_bytes: bytes) -> Path:
    config.ensure_dirs()
    logs_dir().mkdir(parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    target = f"{_domain()}/{label}"
    bootout = _launchctl("bootout", target)
    plist.write_bytes(xml_bytes)
    res = _launchctl("bootstrap", _domain(), str(plist))
    if res.returncode != 0 and bootout.returncode == 0:
        deadline = time.monotonic() + 5.0
        while res.returncode != 0 and time.monotonic() < deadline:
            time.sleep(0.25)
            res = _launchctl("bootstrap", _domain(), str(plist))
    if res.returncode != 0:
        raise ServiceError(
            f"launchctl bootstrap failed for {label} (exit {res.returncode}): "
            f"{(res.stderr or res.stdout).strip()}\nplist: {plist}"
        )
    return plist


def install(port: int | None = None) -> Path:
    _ = dg_path()
    if is_linux():
        return _install_systemd_unit(SYSTEMD_UNIT, systemd_unit_path(), render_systemd_unit(port))
    ensure_app_bundle()
    return _bootstrap_plist(LABEL, plist_path(), render_plist_xml(port))


def install_tunnel() -> Path:
    if is_linux():
        return _install_systemd_unit(
            SYSTEMD_TUNNEL_UNIT, systemd_tunnel_unit_path(), render_tunnel_systemd_unit()
        )
    return _bootstrap_plist(TUNNEL_LABEL, tunnel_plist_path(), render_tunnel_plist_xml())


def stop(*, include_tunnel: bool = False) -> dict[str, bool]:
    if is_linux():
        out = {LABEL: _systemctl_user("stop", SYSTEMD_UNIT).returncode == 0}
        if include_tunnel:
            out[TUNNEL_LABEL] = _systemctl_user("stop", SYSTEMD_TUNNEL_UNIT).returncode == 0
        return out
    out = {LABEL: _launchctl("bootout", f"{_domain()}/{LABEL}").returncode == 0}
    if include_tunnel:
        out[TUNNEL_LABEL] = _launchctl("bootout", f"{_domain()}/{TUNNEL_LABEL}").returncode == 0
    return out


def restart(*, include_tunnel: bool = False) -> list[str]:
    if is_linux():
        restarted_units: list[str] = []
        units: list[tuple[str, Path]] = [(SYSTEMD_UNIT, systemd_unit_path())]
        if include_tunnel:
            units.append((SYSTEMD_TUNNEL_UNIT, systemd_tunnel_unit_path()))
        for unit_name, unit_file in units:
            if not unit_file.is_file():
                raise ServiceError(
                    f"{unit_name} is not installed ({unit_file}); run `dg up` first."
                )
            rs = _systemctl_user("restart", unit_name)
            if rs.returncode != 0:
                detail = (rs.stderr or rs.stdout).strip()
                raise ServiceError(f"systemctl --user restart {unit_name} failed: {detail}")
            restarted_units.append(unit_name)
        return restarted_units

    restarted: list[str] = []
    targets: list[tuple[str, Path]] = [(LABEL, plist_path())]
    if include_tunnel:
        targets.append((TUNNEL_LABEL, tunnel_plist_path()))
    for label, plist in targets:
        target = f"{_domain()}/{label}"
        ks = _launchctl("kickstart", "-k", target)
        if ks.returncode == 0:
            restarted.append(label)
            continue
        if plist.is_file():
            bs = _launchctl("bootstrap", _domain(), str(plist))
            if bs.returncode == 0:
                restarted.append(label)
                continue
            detail = (bs.stderr or bs.stdout).strip()
            raise ServiceError(f"launchctl bootstrap failed for {label}: {detail}")
        raise ServiceError(f"{label} plist is not installed ({plist}); run `dg up` first.")
    return restarted


def uninstall_tunnel_only() -> bool:
    if is_linux():
        _systemctl_user("disable", "--now", SYSTEMD_TUNNEL_UNIT)
        removed = _remove_path(systemd_tunnel_unit_path())
        _systemctl_user("daemon-reload")
        return removed
    _launchctl("bootout", f"{_domain()}/{TUNNEL_LABEL}")
    return _remove_path(tunnel_plist_path())


def uninstall(*, remove_app: bool = False, include_tunnel: bool = False) -> bool:
    if is_linux():
        _systemctl_user("disable", "--now", SYSTEMD_UNIT)
        removed = _remove_path(systemd_unit_path())
        if include_tunnel:
            _systemctl_user("disable", "--now", SYSTEMD_TUNNEL_UNIT)
            removed = _remove_path(systemd_tunnel_unit_path()) or removed
        _systemctl_user("daemon-reload")
        return removed

    _launchctl("bootout", f"{_domain()}/{LABEL}")
    plist = plist_path()
    removed = _remove_path(plist)
    if include_tunnel:
        _launchctl("bootout", f"{_domain()}/{TUNNEL_LABEL}")
        removed = _remove_path(tunnel_plist_path()) or removed
    if remove_app:
        _cleanup_legacy_applications_bundle()
        if (bundle := app_bundle_path()).exists():
            _register_launch_services(bundle, unregister=True)
            _remove_path(bundle)
    return removed


def tunnel_status() -> dict[str, Any]:
    cf = cloudflared_path()
    loaded = is_service_loaded(TUNNEL_LABEL)
    pgrep_running = False
    pgrep = shutil.which("pgrep") or "/usr/bin/pgrep"
    if Path(pgrep).is_file():
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            pgrep_running = (
                subprocess.run(  # noqa: S603
                    [pgrep, "-x", "cloudflared"],
                    capture_output=True,
                    timeout=2,
                    check=False,
                ).returncode
                == 0
            )
    cfg = tunnel_config_path()
    svc_file = tunnel_service_file_path()
    return {
        "installed": cf is not None,
        "binary": cf,
        "config": str(cfg),
        "configExists": cfg.is_file(),
        "plist": str(svc_file),
        "plistExists": svc_file.is_file(),
        "loaded": loaded,
        "running": loaded or pgrep_running,
    }


def probe_automation_permissions(
    targets: tuple[str, ...] = ("com.apple.finder", "com.apple.systemevents"),
    *,
    prompt: bool = False,
) -> dict[str, str]:
    """Query or trigger macOS Automation TCC status under DeviceGateway.app responsibility."""
    if sys.platform != "darwin":
        return {t: "unsupported" for t in targets}
    exe = app_executable_path()
    if prompt and not exe.is_file():
        ensure_app_bundle()
    if not exe.is_file():
        return {t: "app_not_installed" for t in targets}
    try:
        res = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "device_gateway.mounts",
                str(exe),
                sys.executable,
                "-c",
                _TCC_PROBE_SCRIPT,
                json.dumps(list(targets)),
                "1" if prompt else "0",
            ],
            capture_output=True,
            text=True,
            timeout=30 if prompt else 8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {t: f"error:{type(exc).__name__}" for t in targets}
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit:{res.returncode}"
        return {t: f"error:{detail}" for t in targets}
    try:
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {t: "error:invalid_json" for t in targets}
    return {t: str(parsed.get(t, "unknown")) for t in targets}


def grant_tcc_permissions() -> dict[str, str]:
    """Ensure DeviceGateway.app exists and trigger Automation consent dialogs attributed to it."""
    ensure_app_bundle()
    exe = app_executable_path()
    # Ensure System Events is running so AEDeterminePermissionToAutomateTarget does not return -600.
    if Path("/usr/bin/osascript").is_file():
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-m",
                    "device_gateway.mounts",
                    str(exe),
                    "/usr/bin/osascript",
                    "-e",
                    'tell application id "com.apple.systemevents" to get name',
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
    return probe_automation_permissions(
        ("com.apple.finder", "com.apple.systemevents"),
        prompt=True,
    )


def open_privacy_pane(pane: str) -> str:
    key = pane.strip().lower()
    if key not in PRIVACY_PANES:
        valid = ", ".join(sorted(PRIVACY_PANES))
        raise ServiceError(f"unknown privacy pane {pane!r} (expected one of: {valid})")
    uri = PRIVACY_PANES[key]
    if sys.platform == "darwin" and Path("/usr/bin/open").is_file():
        res = subprocess.run(  # noqa: S603
            ["/usr/bin/open", uri],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            raise ServiceError(f"failed to open System Settings pane: {(res.stderr or '').strip()}")
    return uri
