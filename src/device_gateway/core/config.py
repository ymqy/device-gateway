"""config.jsonc loading: Pydantic v2 models + strict validation + JSON Schema."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import json5
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import paths

_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_MOUNT_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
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
    "Shared persistent REPL across chats: auto-resets after 5 min idle; "
    "call gui.js_reset first if starting a fresh task immediately or hitting stale bindings."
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


class MountConfig(BaseModel):
    model_config = _CFG
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    readOnlyTools: list[str] = Field(default_factory=list)
    destructiveTools: list[str] = Field(default_factory=list)
    resetTool: str = ""
    idleResetSeconds: int = Field(default=0, ge=0, le=86400)
    descriptionNote: str = ""
    enabled: bool = True
    disclaim: bool = True

    @field_validator("command")
    @classmethod
    def _check_command(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("command must not be empty")
        return v

    @field_validator("tools", "readOnlyTools", "destructiveTools")
    @classmethod
    def _check_tool_list(cls, v: list[str]) -> list[str]:
        if not all(t.strip() for t in v):
            raise ValueError("tools entries must not be empty")
        if len(v) != len(set(v)):
            raise ValueError("tools contains duplicates")
        return v

    @model_validator(mode="after")
    def _check_annotation_overlap(self) -> MountConfig:
        if overlap := sorted(set(self.readOnlyTools) & set(self.destructiveTools)):
            raise ValueError(f"readOnlyTools and destructiveTools overlap: {overlap}")
        if self.idleResetSeconds > 0 and not self.resetTool.strip():
            raise ValueError("idleResetSeconds requires resetTool")
        return self


class PolicyConfig(BaseModel):
    model_config = _CFG
    deny: list[str] = Field(default_factory=list)
    rewriteRmToTrash: bool = True
    maxRmBatchFiles: int = Field(default=20, ge=1, le=5000)
    snapshotRetentionDays: int = Field(default=30, ge=1, le=365)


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
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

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

    def resolved_public_base_url(self) -> str:
        return self.publicBaseUrl or f"http://{self.host}:{self.port}"

    def resolved_device_name(self) -> str:
        return self.deviceName or "device-gateway"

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
                "idleResetSeconds": 300,
                "descriptionNote": DEFAULT_GUI_DESCRIPTION_NOTE,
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
