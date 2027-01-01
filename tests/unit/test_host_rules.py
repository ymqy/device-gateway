"""Node-scoped host rules: fresh reads, metadata, selection, pagination, instructions."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from device_gateway.core.config import Config, RemoteNodeConfig
from device_gateway.orchestration.adapters import build_gateway_instructions
from device_gateway.orchestration.rules import (
    list_rules,
    list_rules_for,
    read_rules,
    read_rules_for,
    rule_files_metadata,
)
from device_gateway.tools import system as sys_tools


def test_missing_rules_are_reported_explicitly(tmp_path: Path):
    missing = tmp_path / "no-such-dir" / "AGENTS.md"
    cfg = Config(rulesFiles=[str(missing)])

    listed = list_rules(cfg)
    assert listed["ok"] is True
    assert listed["rules"][0]["path"] == str(missing)
    assert listed["rules"][0]["exists"] is False

    read = read_rules(cfg)
    assert read["ok"] is False
    assert "no host rules file found" in read["error"]
    assert read["rules"][0]["exists"] is False
    assert "text" not in read["rules"][0]
    assert "do not assume another node's rules" in read["hint"]


def test_read_returns_full_fresh_content_without_silent_truncation(tmp_path: Path):
    rules = tmp_path / "AGENTS.md"
    body = "HEAD-RULE\n" + ("x" * 7000) + "\nTAIL-MARKER\n"
    rules.write_text(body, encoding="utf-8")
    cfg = Config(rulesFiles=[str(rules)])

    listed = list_rules(cfg)
    meta = listed["rules"][0]
    assert meta["exists"] is True
    assert meta["bytes"] == len(body.encode("utf-8"))
    assert meta["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert meta["mtime"].endswith("Z")
    assert "text" not in meta

    first = read_rules(cfg)
    assert first["ok"] is True
    entry = first["rules"][0]
    assert entry["text"] == body
    assert len(entry["text"]) > 6000
    assert "TAIL-MARKER" in entry["text"]
    assert "(truncated)" not in entry["text"]
    assert entry["truncated"] is False
    assert entry["sha256"] == meta["sha256"]

    # Fresh read: edits are visible on the very next call without restarting the gateway.
    rules.write_text("SECOND-VERSION\n", encoding="utf-8")
    second = read_rules(cfg)
    assert second["rules"][0]["text"] == "SECOND-VERSION\n"
    assert second["rules"][0]["sha256"] != entry["sha256"]
    assert list_rules(cfg)["rules"][0]["sha256"] == second["rules"][0]["sha256"]


def test_file_selection_and_unconfigured_paths_are_never_served(tmp_path: Path):
    agents = tmp_path / "AGENTS.md"
    agents.write_text("RULE A\n", encoding="utf-8")
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    ops_rules = ops_dir / "RULES.md"
    ops_rules.write_text("RULE B\n", encoding="utf-8")
    cfg = Config(rulesFiles=[str(agents), str(ops_rules)])

    both = read_rules(cfg)
    assert [e["text"] for e in both["rules"]] == ["RULE A\n", "RULE B\n"]

    by_name = read_rules(cfg, file="RULES.md")
    assert [Path(e["path"]).name for e in by_name["rules"]] == ["RULES.md"]
    assert by_name["rules"][0]["text"] == "RULE B\n"

    by_abs = read_rules(cfg, file=str(agents))
    assert by_abs["rules"][0]["text"] == "RULE A\n"

    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENT\n", encoding="utf-8")
    denied = read_rules(cfg, file=str(secret))
    assert denied["ok"] is False
    assert "TOP-SECRET-CONTENT" not in json.dumps(denied)
    assert "rules.read only serves" in denied["hint"]

    unknown = read_rules(cfg, file="nope.md")
    assert unknown["ok"] is False
    assert "rule file not found: nope.md" in unknown["error"]
    assert "TOP-SECRET-CONTENT" not in json.dumps(unknown)


def test_explicit_pagination_and_validation(tmp_path: Path):
    rules = tmp_path / "AGENTS.md"
    body = "0123456789" * 10
    rules.write_text(body, encoding="utf-8")
    cfg = Config(rulesFiles=[str(rules)])

    page = read_rules(cfg, offset=20, limit=30)
    entry = page["rules"][0]
    assert entry["text"] == body[20:50]
    assert entry["truncated"] is True
    assert entry["nextOffset"] == 50
    assert entry["totalChars"] == len(body)

    tail = read_rules(cfg, offset=50, limit=100)
    assert tail["rules"][0]["text"] == body[50:]
    assert tail["rules"][0]["truncated"] is True  # offset > 0

    whole = read_rules(cfg, offset=0, limit=0)
    assert whole["rules"][0]["text"] == body
    assert whole["rules"][0]["truncated"] is False

    assert read_rules(cfg, offset=-1)["ok"] is False
    assert read_rules(cfg, limit=-5)["ok"] is False


def test_symlinked_rules_file_is_followed(tmp_path: Path):
    target = tmp_path / "real-rules.md"
    target.write_text("SYMLINKED-RULES\n", encoding="utf-8")
    link = tmp_path / "AGENTS.md"
    link.symlink_to(target)
    cfg = Config(rulesFiles=[str(link)])
    read = read_rules(cfg)
    assert read["ok"] is True
    assert read["rules"][0]["text"] == "SYMLINKED-RULES\n"
    assert read["rules"][0]["path"] == str(link)


def test_instructions_carry_protocol_only_not_rule_or_skill_content(tmp_path: Path):
    rules = tmp_path / "AGENTS.md"
    rules.write_text("SECRET-RULE-BODY\n", encoding="utf-8")
    skills_dir = tmp_path / "skills"
    (skills_dir / "demo-skill").mkdir(parents=True)
    (skills_dir / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo automation skill.\n---\nBODY\n",
        encoding="utf-8",
    )
    cfg = Config(rulesFiles=[str(rules)], skillsDirs=[str(skills_dir)])

    inst = build_gateway_instructions(cfg, "BASE")
    assert inst.startswith("BASE")
    assert "rules.read" in inst and "skill.list" in inst
    assert "node-scoped" in inst.lower()
    assert "SECRET-RULE-BODY" not in inst
    assert "demo-skill" not in inst
    assert "Demo automation skill." not in inst


def test_remote_node_rules_combine_hub_files_and_mcp_instructions(tmp_path: Path):
    rules = tmp_path / "oneplus-16.md"
    rules.write_text("ANDROID-RULE-V1\n", encoding="utf-8")
    inst_raw = "DROIDBRIDGE-INSTRUCTIONS\nline2\n"
    inst = inst_raw.strip()

    listed = list_rules_for([str(rules)], device="oneplus-16", instructions=inst_raw)
    assert listed["ok"] is True
    assert [e["source"] for e in listed["rules"]] == ["file", "mcp-instructions"]
    assert listed["rules"][0]["exists"] is True
    assert listed["rules"][1]["sha256"] == hashlib.sha256(inst.encode("utf-8")).hexdigest()
    assert "text" not in listed["rules"][0] and "text" not in listed["rules"][1]

    full = read_rules_for([str(rules)], device="oneplus-16", instructions=inst_raw)
    assert full["ok"] is True
    texts = {e["source"]: e["text"] for e in full["rules"]}
    assert texts == {"file": "ANDROID-RULE-V1\n", "mcp-instructions": inst}

    by_inst = read_rules_for(
        [str(rules)], device="oneplus-16", instructions=inst_raw, file="mcp:instructions"
    )
    assert len(by_inst["rules"]) == 1
    assert by_inst["rules"][0]["source"] == "mcp-instructions"
    assert by_inst["rules"][0]["text"] == inst

    by_name = read_rules_for(
        [str(rules)], device="oneplus-16", instructions=inst, file="oneplus-16.md"
    )
    assert len(by_name["rules"]) == 1
    assert by_name["rules"][0]["source"] == "file"
    assert by_name["rules"][0]["text"] == "ANDROID-RULE-V1\n"

    only_inst = read_rules_for([], device="oneplus-16", instructions=inst)
    assert only_inst["ok"] is True
    assert only_inst["rules"][0]["source"] == "mcp-instructions"
    assert only_inst["rules"][0]["text"] == inst

    # Freshness: Hub-local remote rule file edits are visible on the next read.
    rules.write_text("ANDROID-RULE-V2\n", encoding="utf-8")
    again = read_rules_for([str(rules)], device="oneplus-16", instructions=inst)
    file_entry = next(e for e in again["rules"] if e["source"] == "file")
    assert file_entry["text"] == "ANDROID-RULE-V2\n"


def test_remote_node_without_sources_returns_actionable_hint():
    result = read_rules_for(
        [],
        device="phone",
        instructions="",
        missing_hint="set `remoteNodes.phone.rulesFiles` on the Hub",
    )
    assert result["ok"] is False
    assert result["error"] == "no host rules file found on this node"
    assert "remoteNodes.phone.rulesFiles" in result["hint"]
    assert result["rules"] == []


def test_remote_node_config_rules_files_validation():
    node = RemoteNodeConfig(url="https://example.com/mcp", rulesFiles=["~/rules/phone.md"])
    assert node.rulesFiles == ["~/rules/phone.md"]
    with pytest.raises(ValueError):
        RemoteNodeConfig(url="https://example.com/mcp", rulesFiles=["   "])


def test_device_info_reports_rules_metadata_without_content(tmp_path: Path):
    rules = tmp_path / "AGENTS.md"
    rules.write_text("SECRET-RULE-BODY\n", encoding="utf-8")
    cfg = Config(rulesFiles=[str(rules)])

    info = sys_tools.collect_device_info(cfg)
    assert info["ok"] is True
    assert info["rules"][0]["exists"] is True
    assert info["rules"][0]["sha256"] == hashlib.sha256(b"SECRET-RULE-BODY\n").hexdigest()
    assert "SECRET-RULE-BODY" not in json.dumps(info)
    assert rule_files_metadata(cfg) == info["rules"]
