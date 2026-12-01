"""config.jsonc loading: dataclass model + defaults + validation.

File resolution: DG_CONFIG env var wins, else DG_HOME/config.jsonc. A missing
file is fine (defaults); a broken file or invalid value raises ConfigError with
the offending field named. Unknown top-level keys are rejected to catch typos.
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import json5

from . import paths

_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_MOUNT_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class ConfigError(Exception):
    """Raised for a malformed config file or an invalid field value."""


@dataclass
class LoggingConfig:
    """`logging` section. Keys are camelCase in the file."""

    shellCommands: bool = False  # record full shell command text in audit (default: summary only)


@dataclass
class JobsConfig:
    """`jobs` section: async agent job runner (M2)."""

    maxConcurrent: int = 2  # running jobs beyond this are queued FIFO


@dataclass
class MountConfig:
    """`mounts.<prefix>` entry: a stdio MCP server mounted by the gateway (M3).

    The gateway spawns `command args` as a long-lived child (one shared session
    for all devices) and exposes its tools as `<prefix>.<tool>`. `tools` is a
    whitelist; empty means every tool the server advertises.
    """

    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)  # merged over the safe default env
    tools: list[str] = field(default_factory=list)  # whitelist; empty = all
    enabled: bool = True


@dataclass
class PolicyConfig:
    """`policy` section. Consumed by M1 (policy engine); M0 only loads it."""

    deny: list[str] = field(default_factory=list)  # extra regex patterns appended to the deny table
    rewriteRmToTrash: bool = True


@dataclass
class Config:
    # `host` is an extra beyond the required field list (bind address for serve).
    host: str = "127.0.0.1"
    port: int = 7788
    publicBaseUrl: str = ""  # empty => derived from host/port; see resolved_public_base_url()
    pathSecret: str = "dev"  # `dg init` writes a random one; "dev" is the fallback default
    deviceName: str = ""  # empty => hostname; see resolved_device_name()
    roots: list[str] = field(default_factory=list)
    agents: dict[str, str] = field(default_factory=dict)
    skillsDirs: list[str] = field(default_factory=list)
    mounts: dict[str, MountConfig] = field(default_factory=dict)
    jobs: JobsConfig = field(default_factory=JobsConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)

    def resolved_public_base_url(self) -> str:
        return self.publicBaseUrl or f"http://{self.host}:{self.port}"

    def resolved_device_name(self) -> str:
        return self.deviceName or socket.gethostname().split(".")[0] or "mac"


def _expect(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _as_str(value: Any, key: str) -> str:
    _expect(isinstance(value, str), f"'{key}' must be a string, got {type(value).__name__}")
    return value


def _as_str_list(value: Any, key: str) -> list[str]:
    _expect(isinstance(value, list), f"'{key}' must be an array, got {type(value).__name__}")
    for item in value:
        _expect(isinstance(item, str), f"'{key}' entries must be strings, got {item!r}")
    return list(value)


def _as_str_dict(value: Any, key: str) -> dict[str, str]:
    _expect(isinstance(value, dict), f"'{key}' must be an object, got {type(value).__name__}")
    for k, v in value.items():
        _expect(isinstance(v, str), f"'{key}.{k}' must be a string, got {v!r}")
    return dict(value)


def _parse_jobs(value: Any) -> JobsConfig:
    _expect(isinstance(value, dict), f"'jobs' must be an object, got {type(value).__name__}")
    unknown = set(value) - {"maxConcurrent"}
    _expect(not unknown, f"unknown jobs keys: {sorted(unknown)}")
    jobs_cfg = JobsConfig()
    if "maxConcurrent" in value:
        n = value["maxConcurrent"]
        _expect(
            isinstance(n, int) and not isinstance(n, bool),
            f"'jobs.maxConcurrent' must be an integer, got {n!r}",
        )
        _expect(1 <= n <= 16, f"'jobs.maxConcurrent' must be within [1, 16], got {n}")
        jobs_cfg.maxConcurrent = n
    return jobs_cfg


def _parse_policy(value: Any) -> PolicyConfig:
    _expect(isinstance(value, dict), f"'policy' must be an object, got {type(value).__name__}")
    unknown = set(value) - {"deny", "rewriteRmToTrash"}
    _expect(not unknown, f"unknown policy keys: {sorted(unknown)}")
    policy = PolicyConfig()
    if "deny" in value:
        policy.deny = _as_str_list(value["deny"], "policy.deny")
    if "rewriteRmToTrash" in value:
        _expect(
            isinstance(value["rewriteRmToTrash"], bool),
            "'policy.rewriteRmToTrash' must be a boolean",
        )
        policy.rewriteRmToTrash = value["rewriteRmToTrash"]
    return policy


def _parse_logging(value: Any) -> LoggingConfig:
    _expect(isinstance(value, dict), f"'logging' must be an object, got {type(value).__name__}")
    unknown = set(value) - {"shellCommands"}
    _expect(not unknown, f"unknown logging keys: {sorted(unknown)}")
    logging_cfg = LoggingConfig()
    if "shellCommands" in value:
        _expect(
            isinstance(value["shellCommands"], bool),
            "'logging.shellCommands' must be a boolean",
        )
        logging_cfg.shellCommands = value["shellCommands"]
    return logging_cfg


def _parse_mounts(value: Any) -> dict[str, MountConfig]:
    _expect(isinstance(value, dict), f"'mounts' must be an object, got {type(value).__name__}")
    mounts: dict[str, MountConfig] = {}
    for prefix, raw in value.items():
        key = f"mounts.{prefix}"
        _expect(
            isinstance(prefix, str) and bool(_MOUNT_PREFIX_RE.match(prefix)),
            f"mount prefix {prefix!r} must match [A-Za-z0-9_-]{{1,32}} (used in tool names)",
        )
        _expect(isinstance(raw, dict), f"'{key}' must be an object, got {type(raw).__name__}")
        unknown = set(raw) - {"command", "args", "env", "tools", "enabled"}
        _expect(not unknown, f"unknown {key} keys: {sorted(unknown)}")
        _expect("command" in raw, f"'{key}.command' is required")
        command = _as_str(raw["command"], f"{key}.command")
        _expect(bool(command.strip()), f"'{key}.command' must not be empty")
        mount = MountConfig(command=command)
        if "args" in raw:
            mount.args = _as_str_list(raw["args"], f"{key}.args")
        if "env" in raw:
            mount.env = _as_str_dict(raw["env"], f"{key}.env")
        if "tools" in raw:
            tools = _as_str_list(raw["tools"], f"{key}.tools")
            _expect(
                all(t.strip() for t in tools),
                f"'{key}.tools' entries must not be empty",
            )
            _expect(len(tools) == len(set(tools)), f"'{key}.tools' contains duplicates")
            mount.tools = tools
        if "enabled" in raw:
            _expect(isinstance(raw["enabled"], bool), f"'{key}.enabled' must be a boolean")
            mount.enabled = raw["enabled"]
        mounts[prefix] = mount
    return mounts


def parse_config(data: Any) -> Config:
    """Build a Config from an already-parsed mapping (missing keys take defaults)."""
    _expect(isinstance(data, dict), f"config must be a JSON object, got {type(data).__name__}")
    known = {
        "host",
        "port",
        "publicBaseUrl",
        "pathSecret",
        "deviceName",
        "roots",
        "agents",
        "skillsDirs",
        "mounts",
        "jobs",
        "policy",
        "logging",
    }
    unknown = set(data) - known
    _expect(not unknown, f"unknown config keys: {sorted(unknown)}")

    cfg = Config()
    if "host" in data:
        cfg.host = _as_str(data["host"], "host")
        _expect(bool(cfg.host), "'host' must not be empty")
    if "port" in data:
        _expect(
            isinstance(data["port"], int) and not isinstance(data["port"], bool),
            f"'port' must be an integer, got {data['port']!r}",
        )
        _expect(1 <= data["port"] <= 65535, f"'port' out of range: {data['port']}")
        cfg.port = data["port"]
    if "publicBaseUrl" in data:
        url = _as_str(data["publicBaseUrl"], "publicBaseUrl")
        parsed = urlparse(url)
        _expect(
            parsed.scheme in ("http", "https") and bool(parsed.netloc),
            f"'publicBaseUrl' must be an absolute http(s) URL, got {url!r}",
        )
        _expect(
            not url.endswith("/") and not parsed.query and not parsed.fragment,
            f"'publicBaseUrl' must have no trailing slash/query/fragment, got {url!r}",
        )
        cfg.publicBaseUrl = url
    if "pathSecret" in data:
        secret = _as_str(data["pathSecret"], "pathSecret")
        _expect(
            bool(_SECRET_RE.match(secret)),
            f"'pathSecret' must match [A-Za-z0-9_-]{{4,64}}, got {secret!r}",
        )
        cfg.pathSecret = secret
    if "deviceName" in data:
        name = _as_str(data["deviceName"], "deviceName")
        _expect(bool(name.strip()), "'deviceName' must not be empty")
        cfg.deviceName = name
    if "roots" in data:
        cfg.roots = _as_str_list(data["roots"], "roots")
    if "agents" in data:
        cfg.agents = _as_str_dict(data["agents"], "agents")
    if "skillsDirs" in data:
        cfg.skillsDirs = _as_str_list(data["skillsDirs"], "skillsDirs")
    if "mounts" in data:
        cfg.mounts = _parse_mounts(data["mounts"])
    if "jobs" in data:
        cfg.jobs = _parse_jobs(data["jobs"])
    if "policy" in data:
        cfg.policy = _parse_policy(data["policy"])
    if "logging" in data:
        cfg.logging = _parse_logging(data["logging"])
    return cfg


def load_config(path: str | Path | None = None) -> Config:
    """Load config.jsonc. Missing file => defaults. Broken file => ConfigError."""
    file = Path(path) if path is not None else paths.config_file()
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
