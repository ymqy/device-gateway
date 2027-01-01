"""DG_HOME data-directory layout and config.jsonc loading (Pydantic v2 + JSON Schema)."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import platform
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import json5
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# --- DG_HOME layout ---------------------------------------------------------------


def dg_home() -> Path:
    if env := os.environ.get("DG_HOME"):
        return Path(env).expanduser().absolute()
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        return Path(xdg).expanduser().absolute() / "device-gateway"
    return Path.home() / ".config" / "device-gateway"


def migrate_legacy_home() -> Path | None:
    """Auto-migrate a legacy `~/.device-gateway` directory into `~/.config/device-gateway`."""
    if os.environ.get("DG_HOME"):
        return None
    legacy = Path.home() / ".device-gateway"
    target = dg_home()
    if not legacy.is_dir() or legacy.is_symlink() or target.exists():
        return None
    tmp_prefixes = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
    for stale in (legacy / "runtime", legacy / "menubar-state.json", legacy / "libexec" / "rm"):
        if stale.exists() or stale.is_symlink():
            trashed = False
            if not str(stale).startswith(tmp_prefixes) and Path("/usr/bin/trash").is_file():
                res = subprocess.run(  # noqa: S603
                    ["/usr/bin/trash", str(stale)],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                trashed = res.returncode == 0 and not stale.exists()
            if not trashed:
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
                else:
                    stale.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(legacy), str(target))
    with contextlib.suppress(OSError):
        target.chmod(0o700)
    db_file = target / "gateway.db"
    if db_file.is_file():
        old_prefix = f"{legacy}/"
        new_prefix = f"{target}/"
        with contextlib.suppress(sqlite3.Error, OSError):
            conn = sqlite3.connect(str(db_file), timeout=5.0)
            try:
                with conn:
                    conn.execute(
                        "UPDATE jobs SET log_path = REPLACE(log_path, ?, ?) WHERE log_path LIKE ?",
                        (old_prefix, new_prefix, old_prefix + "%"),
                    )
                    conn.execute(
                        "UPDATE file_snapshots SET trash_path = REPLACE(trash_path, ?, ?)"
                        " WHERE trash_path LIKE ?",
                        (old_prefix, new_prefix, old_prefix + "%"),
                    )
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
    return target


def config_file() -> Path:
    env = os.environ.get("DG_CONFIG")
    return Path(env).expanduser().absolute() if env else dg_home() / "config.jsonc"


def schema_file() -> Path:
    return dg_home() / "config.schema.json"


def auth_file() -> Path:
    return dg_home() / "auth.json"


def gateway_db() -> Path:
    return dg_home() / "gateway.db"


def audit_dir() -> Path:
    return dg_home() / "audit"


def logs_dir() -> Path:
    return dg_home() / "logs"


def jobs_dir() -> Path:
    return dg_home() / "jobs"


def jobs_logs_dir() -> Path:
    return jobs_dir() / "logs"


def job_log_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.log"


def job_exit_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.exit"


def job_last_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.last"


def job_schema_path(job_id: str) -> Path:
    return jobs_logs_dir() / f"{job_id}.schema.json"


def shots_dir() -> Path:
    return dg_home() / "shots"


def tls_dir() -> Path:
    return dg_home() / "tls"


def libexec_dir() -> Path:
    return dg_home() / "libexec"


def rm_shim_path() -> Path:
    return libexec_dir() / "rm"


def ocr_bin_path() -> Path:
    return libexec_dir() / "dg-ocr"


def agents_dir() -> Path:
    return dg_home() / "agents"


def workflows_dir() -> Path:
    return dg_home() / "workflows"


def worktrees_dir() -> Path:
    return dg_home() / "worktrees"


def snapshots_dir() -> Path:
    return dg_home() / "snapshots"


def snapshot_blobs_dir() -> Path:
    return snapshots_dir() / "blobs"


def snapshot_trash_dir() -> Path:
    return snapshots_dir() / "trash"


def ensure_dirs() -> None:
    for d in (
        dg_home(),
        audit_dir(),
        logs_dir(),
        jobs_dir(),
        jobs_logs_dir(),
        shots_dir(),
        tls_dir(),
        libexec_dir(),
        agents_dir(),
        workflows_dir(),
        worktrees_dir(),
        snapshots_dir(),
        snapshot_blobs_dir(),
        snapshot_trash_dir(),
    ):
        d.mkdir(parents=True, exist_ok=True)


# --- Configuration schema & loading -----------------------------------------------

_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_MOUNT_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
DEFAULT_AGENT_TEMPLATES: dict[str, str] = {
    "opencode": "opencode run {prompt}",
    "codex": "codex exec {prompt}",
    "claude": "claude -p {prompt}",
}
DEFAULT_SKILLS_DIRS: tuple[str, ...] = ("~/.agents/skills",)
DEFAULT_RULES_FILES: tuple[str, ...] = ("~/.agents/AGENTS.md",)
DEFAULT_GUI_TOOLS: tuple[str, ...] = ("js", "js_reset")
DEFAULT_GUI_COMMAND = "~/.local/share/lcu/current/bin/lcu"
DEFAULT_GUI_DESCRIPTION_NOTE = (
    "Shared persistent REPL per device: configurable idle reset; "
    "use gui.session_begin, then pass its gui_session_id and reset at task end. "
    "Legacy clients may omit the handle only when unowned."
)
_CFG = ConfigDict(extra="forbid", strict=True, populate_by_name=True)


class ConfigError(Exception):
    """Raised for a malformed config file or an invalid field value."""


class LoggingConfig(BaseModel):
    model_config = _CFG
    shellCommands: bool = False


class JobsConfig(BaseModel):
    model_config = _CFG
    maxConcurrent: int = Field(default=2, ge=1, le=16)


class MountOAuthConfig(BaseModel):
    model_config = _CFG
    tokenUrl: str
    clientId: str = Field(min_length=1)
    tokenFile: str = Field(min_length=1)

    @field_validator("tokenUrl")
    @classmethod
    def _check_token_url(cls, v: str) -> str:
        parsed = urlparse(v.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"oauth.tokenUrl must be an absolute http(s) URL, got {v!r}")
        return v.strip()


class MountConfig(BaseModel):
    model_config = _CFG
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    resolveIp: str = ""
    oauth: MountOAuthConfig | None = None
    tools: list[str] = Field(default_factory=list)
    readOnlyTools: list[str] = Field(default_factory=list)
    destructiveTools: list[str] = Field(default_factory=list)
    resetTool: str = ""
    idleResetSeconds: int = Field(default=0, ge=0, le=86400)
    taskIdleResetSeconds: int = Field(default=300, ge=0, le=86400)
    descriptionNote: str = ""
    enabled: bool = True
    disclaim: bool = True

    @property
    def is_remote(self) -> bool:
        return bool(self.url.strip())

    @field_validator("tools", "readOnlyTools", "destructiveTools")
    @classmethod
    def _check_tool_list(cls, v: list[str]) -> list[str]:
        if not all(t.strip() for t in v):
            raise ValueError("tools entries must not be empty")
        if len(v) != len(set(v)):
            raise ValueError("tools contains duplicates")
        return v

    @model_validator(mode="after")
    def _check_mount_config(self) -> MountConfig:
        has_cmd = bool(self.command.strip())
        has_url = bool(self.url.strip())
        if has_cmd and has_url:
            raise ValueError("mount cannot specify both command and url")
        if not has_cmd and not has_url:
            raise ValueError("mount requires either command or url")
        if has_url:
            parsed = urlparse(self.url.strip())
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    f"mount url must be an absolute http(s) URL, got {self.url!r}"
                )
            if self.args or self.env:
                raise ValueError("args and env are only valid for stdio command mounts")
            if self.resolveIp.strip():
                try:
                    ipaddress.ip_address(self.resolveIp.strip())
                except ValueError as exc:
                    raise ValueError(
                        f"mount resolveIp must be a valid IP address, got {self.resolveIp!r}"
                    ) from exc
        else:
            if self.headers:
                raise ValueError("headers are only valid for remote url mounts")
            if self.resolveIp.strip():
                raise ValueError("resolveIp is only valid for remote url mounts")
            if self.oauth is not None:
                raise ValueError("oauth is only valid for remote url mounts")
        if overlap := sorted(set(self.readOnlyTools) & set(self.destructiveTools)):
            raise ValueError(f"readOnlyTools and destructiveTools overlap: {overlap}")
        if self.idleResetSeconds > 0 and not self.resetTool.strip():
            raise ValueError("idleResetSeconds requires resetTool")
        return self


class RemoteNodeConfig(BaseModel):
    model_config = _CFG
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    resolveIp: str = ""
    oauth: MountOAuthConfig | None = None
    tools: list[str] = Field(default_factory=list)
    readOnlyTools: list[str] = Field(default_factory=list)
    destructiveTools: list[str] = Field(default_factory=list)
    rulesFiles: list[str] = Field(default_factory=list)
    deviceModel: str = ""
    osName: str = "Remote"
    osVersion: str = ""
    arch: str = ""
    descriptionNote: str = ""
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        parsed = urlparse(v.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"remoteNode url must be an absolute http(s) URL, got {v!r}"
            )
        return v.strip()

    @field_validator("tools", "readOnlyTools", "destructiveTools")
    @classmethod
    def _check_tool_list(cls, v: list[str]) -> list[str]:
        if not all(t.strip() for t in v):
            raise ValueError("tools entries must not be empty")
        if len(v) != len(set(v)):
            raise ValueError("tools contains duplicates")
        return v

    @model_validator(mode="after")
    def _check_remote_node(self) -> RemoteNodeConfig:
        if self.resolveIp.strip():
            try:
                ipaddress.ip_address(self.resolveIp.strip())
            except ValueError as exc:
                raise ValueError(
                    f"remoteNode resolveIp must be a valid IP address, got {self.resolveIp!r}"
                ) from exc
        if overlap := sorted(set(self.readOnlyTools) & set(self.destructiveTools)):
            raise ValueError(f"readOnlyTools and destructiveTools overlap: {overlap}")
        if any(not str(p).strip() for p in self.rulesFiles):
            raise ValueError("remoteNode rulesFiles entries must not be empty")
        return self


class PolicyConfig(BaseModel):
    model_config = _CFG
    deny: list[str] = Field(default_factory=list)
    rewriteRmToTrash: bool = True
    maxRmBatchFiles: int = Field(default=20, ge=1, le=5000)
    snapshotRetentionDays: int = Field(default=30, ge=1, le=365)


class HubLinkConfig(BaseModel):
    model_config = _CFG
    url: str
    pathSecret: str = Field(pattern=_SECRET_RE)
    nodeName: str = Field(pattern=_NODE_NAME_RE)
    nodeToken: str = Field(min_length=16)
    maxMode: Literal["normal", "read_only", "paused"] = "normal"

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        p = urlparse(v)
        if p.scheme not in ("http", "https", "ws", "wss") or not p.netloc:
            raise ValueError(f"'hub.url' must be an absolute http(s)/ws(s) URL, got {v!r}")
        if v.endswith("/") or p.query or p.fragment:
            raise ValueError(f"'hub.url' must have no trailing slash/query/fragment, got {v!r}")
        return v

    def ws_url(self) -> str:
        if self.url.startswith("https://"):
            ws_base = "wss://" + self.url[len("https://") :]
        elif self.url.startswith("http://"):
            ws_base = "ws://" + self.url[len("http://") :]
        else:
            ws_base = self.url
        return f"{ws_base}/{self.pathSecret}/nodes/ws"


class ConsoleConfig(BaseModel):
    model_config = _CFG
    url: str = ""
    tailnetOnly: bool = False
    tlsPort: int = Field(default=0, ge=0, le=65535)
    tlsCertFile: str = ""
    tlsKeyFile: str = ""
    cloudflareTokenFile: str = ""
    acmeEmail: str = ""

    @field_validator("url")
    @classmethod
    def _check_console_url(cls, v: str) -> str:
        if not v:
            return v
        p = urlparse(v)
        if p.scheme not in ("http", "https") or not p.netloc:
            raise ValueError(f"'console.url' must be an absolute http(s) URL, got {v!r}")
        if v.endswith("/") or p.query or p.fragment or p.path not in ("", "/"):
            raise ValueError(
                f"'console.url' must be a root origin without trailing slash/path, got {v!r}"
            )
        return v


class Config(BaseModel):
    model_config = _CFG
    schema_: str | None = Field(default=None, alias="$schema", exclude=True)
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=7788, ge=1, le=65535)
    publicBaseUrl: str = ""
    pathSecret: str = Field(default="dev", pattern=_SECRET_RE)
    deviceName: str = ""
    roots: list[str] = Field(default_factory=list)
    agents: dict[str, str] = Field(default_factory=dict)
    skillsDirs: list[str] = Field(default_factory=list)
    rulesFiles: list[str] = Field(default_factory=list)
    mounts: dict[str, MountConfig] = Field(default_factory=dict)
    remoteNodes: dict[str, RemoteNodeConfig] = Field(default_factory=dict)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    hub: HubLinkConfig | None = None
    console: ConsoleConfig = Field(default_factory=ConsoleConfig)

    @field_validator("publicBaseUrl")
    @classmethod
    def _check_public_base_url(cls, v: str) -> str:
        if not v:
            return v
        p = urlparse(v)
        if p.scheme not in ("http", "https") or not p.netloc:
            raise ValueError(f"'publicBaseUrl' must be an absolute http(s) URL, got {v!r}")
        if v.endswith("/") or p.query or p.fragment:
            raise ValueError(
                f"'publicBaseUrl' must have no trailing slash/query/fragment, got {v!r}"
            )
        return v

    @field_validator("deviceName")
    @classmethod
    def _check_device_name(cls, v: str) -> str:
        if v != "" and not v.strip():
            raise ValueError("'deviceName' must not be empty")
        return v

    @field_validator("mounts")
    @classmethod
    def _check_mount_prefixes(cls, v: dict[str, MountConfig]) -> dict[str, MountConfig]:
        for prefix in v:
            if not _MOUNT_PREFIX_RE.match(prefix):
                raise ValueError(
                    f"mount prefix {prefix!r} must match [A-Za-z0-9_-]{{1,32}} (used in tool names)"
                )
        return v

    @field_validator("remoteNodes")
    @classmethod
    def _check_remote_node_names(
        cls, v: dict[str, RemoteNodeConfig]
    ) -> dict[str, RemoteNodeConfig]:
        for name in v:
            if not _NODE_NAME_RE.match(name):
                raise ValueError(
                    f"remoteNode name {name!r} must match [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}"
                )
        return v

    def resolved_public_base_url(self) -> str:
        return self.publicBaseUrl or f"http://{self.host}:{self.port}"

    def resolved_console_url(self) -> str:
        return self.console.url or self.resolved_public_base_url()

    def resolved_tls_cert_path(self) -> Path:
        if self.console.tlsCertFile:
            return Path(os.path.expanduser(self.console.tlsCertFile)).absolute()
        return tls_dir() / "fullchain.pem"

    def resolved_tls_key_path(self) -> Path:
        if self.console.tlsKeyFile:
            return Path(os.path.expanduser(self.console.tlsKeyFile)).absolute()
        return tls_dir() / "privkey.pem"

    def resolved_device_name(self) -> str:
        return self.deviceName or "device-gateway"

    def resolved_node_name(self) -> str:
        if self.deviceName:
            clean = re.sub(r"[^A-Za-z0-9_-]+", "-", self.deviceName.strip()).strip("-_")
            if clean:
                return clean[:64]
        if self.hub is not None and self.hub.nodeName:
            return self.hub.nodeName
        host = platform.node().split(".", 1)[0].strip()
        clean_host = re.sub(r"[^A-Za-z0-9_-]+", "-", host).strip("-_")
        return clean_host[:64] if clean_host else "local"

    def resolved_agents(self) -> dict[str, str]:
        return {**DEFAULT_AGENT_TEMPLATES, **self.agents}

    def resolved_skills_dirs(self) -> list[str]:
        return [os.path.expanduser(d) for d in (self.skillsDirs or DEFAULT_SKILLS_DIRS)]

    def resolved_rules_files(self) -> list[str]:
        return [os.path.expanduser(p) for p in (self.rulesFiles or DEFAULT_RULES_FILES)]


def default_init_config(path_secret: str) -> dict[str, Any]:
    cfg = Config()
    return {
        "$schema": "./config.schema.json",
        "host": cfg.host,
        "port": cfg.port,
        "publicBaseUrl": cfg.resolved_public_base_url(),
        "pathSecret": path_secret,
        "deviceName": "",
        "roots": list(cfg.roots),
        "agents": dict(DEFAULT_AGENT_TEMPLATES),
        "skillsDirs": list(DEFAULT_SKILLS_DIRS),
        "rulesFiles": list(DEFAULT_RULES_FILES),
        "jobs": {"maxConcurrent": cfg.jobs.maxConcurrent},
        "mounts": {
            "gui": {
                "command": DEFAULT_GUI_COMMAND,
                "args": ["mcp"],
                "tools": list(DEFAULT_GUI_TOOLS),
                "resetTool": "js_reset",
                "idleResetSeconds": 30,
                "taskIdleResetSeconds": 300,
                "descriptionNote": DEFAULT_GUI_DESCRIPTION_NOTE,
                "enabled": Path(os.path.expanduser(DEFAULT_GUI_COMMAND)).is_file(),
            }
        },
        "policy": cfg.policy.model_dump(),
        "logging": cfg.logging.model_dump(),
    }


_TYPE_LABELS = {
    "string_type": "a string",
    "int_type": "an integer",
    "bool_type": "a boolean",
    "list_type": "an array",
    "dict_type": "an object",
    "model_type": "an object",
}


def _format_validation_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    loc, etype = err.get("loc", ()), err.get("type", "")
    path = ".".join(str(p) for p in loc if not isinstance(p, int))
    if etype == "extra_forbidden":
        parent = ".".join(str(p) for p in loc[:-1] if not isinstance(p, int))
        return f"unknown {parent or 'config'} keys: {[str(loc[-1])]}"
    if etype == "missing":
        return f"'{path}' is required"
    if etype in _TYPE_LABELS:
        return f"'{path}' must be {_TYPE_LABELS[etype]}"
    if etype in ("greater_than_equal", "less_than_equal"):
        return f"'{path}' out of range: {err.get('input')!r}"
    if etype == "string_too_short":
        return f"'{path}' must not be empty"
    if etype == "string_pattern_mismatch":
        return f"'{path}' format invalid: {err.get('input')!r}"
    msg = err.get("msg", "invalid value").removeprefix("Value error, ")
    return f"'{path}': {msg}" if path and path not in msg else msg


def config_json_schema() -> dict[str, Any]:
    return Config.model_json_schema(by_alias=True)


def parse_config(data: Any) -> Config:
    if not isinstance(data, dict):
        raise ConfigError(f"config must be a JSON object, got {type(data).__name__}")
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def load_config(path: str | Path | None = None) -> Config:
    file = Path(path) if path is not None else config_file()
    if not file.exists():
        return Config()
    try:
        data = json5.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{file}: invalid JSONC: {exc}") from exc
    try:
        return parse_config(data)
    except ConfigError as exc:
        raise ConfigError(f"{file}: {exc}") from exc
