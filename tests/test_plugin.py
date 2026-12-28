"""The Claude Code plugin in ``plugin/`` describes the package as it is."""

import json
import re
import tomllib
from pathlib import Path

import step2forge

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
PLUGIN = json.loads((ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text())
SKILL = (ROOT / "plugin" / "skills" / "read-step-file" / "SKILL.md").read_text()
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
TOOLS = {"read_bill_of_materials", "read_part_geometry", "list_features", "check_solids"}


def test_the_marketplace_lists_the_plugin_where_it_lives():
    [entry] = MARKETPLACE["plugins"]
    assert entry["name"] == PLUGIN["name"]
    assert (ROOT / entry["source"] / ".claude-plugin" / "plugin.json").is_file()


def test_the_plugin_carries_the_package_version():
    assert PLUGIN["version"] == step2forge.__version__ == PROJECT["version"]


def test_the_plugin_starts_a_command_the_package_installs():
    args = PLUGIN["mcpServers"]["step2forge"]["args"]
    requirement = args[args.index("--from") + 1]
    extra = re.fullmatch(r"step2forge\[(\w+)\] @ git\+(\S+)", requirement)
    assert extra, requirement
    assert extra[1] in PROJECT["optional-dependencies"]
    assert extra[2] == PROJECT["urls"]["Repository"]
    assert args[args.index("--from") + 2] in PROJECT["scripts"]


def test_every_option_the_command_uses_is_one_the_user_is_asked_for():
    args = PLUGIN["mcpServers"]["step2forge"]["args"]
    used = set(re.findall(r"\$\{user_config\.(\w+)\}", " ".join(args)))
    assert used == set(PLUGIN["userConfig"])
    assert "uploaded" in PLUGIN["userConfig"]["service_url"]["description"]


def test_the_skill_names_only_tools_the_server_has():
    assert set(re.findall(r"`((?:read|list|check)_\w+)`", SKILL)) == TOOLS
