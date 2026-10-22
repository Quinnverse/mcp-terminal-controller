from __future__ import annotations

import dataclasses
import json

import pytest

from mcp_terminal.config import CommandProfile, Config
from mcp_terminal.errors import TerminalError


def dump(config):
    data = dataclasses.asdict(config)
    data["allowed_roots"] = [str(p) for p in data["allowed_roots"]]
    data["default_cwd"] = str(data["default_cwd"])
    return data


def test_config_roundtrip(tmp_path):
    config = Config.defaults(tmp_path)
    file = tmp_path / "config.json"
    file.write_text(json.dumps(dump(config)))
    loaded = Config.load(file)
    assert loaded.commands == config.commands
    assert loaded.default_cwd == tmp_path.resolve()


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_sessions", True),
        ("max_sessions", 0),
        ("buffer_bytes", 0),
        ("max_records", 1),
        ("max_timeout_ms", 100),
        ("unknown", 42),
        ("allowed_roots", ["relative"]),
        ("commands", []),
    ],
)
def test_invalid_configs_rejected(tmp_path, field, value):
    data = dump(Config.defaults(tmp_path))
    data[field] = value
    file = tmp_path / "invalid.json"
    file.write_text(json.dumps(data))
    with pytest.raises(TerminalError):
        Config.load(file)


@pytest.mark.parametrize(
    "env_name",
    [
        "PATH",
        "HOME",
        "PYTHONPATH",
        "LD_PRELOAD",
        "DYLD_LIBRARY_PATH",
        "SECRET",
        "ACCESS_TOKEN",
        "x",
        "DEMO-BAD",
    ],
)
def test_unsafe_env_names_cannot_be_enabled(tmp_path, env_name):
    config = Config.defaults(tmp_path)
    data = dump(config)
    data["commands"]["stream"]["allowed_env"] = [env_name]
    file = tmp_path / "bad-env.json"
    file.write_text(json.dumps(data))
    with pytest.raises(TerminalError):
        Config.load(file)


def test_relative_executable_rejected(tmp_path):
    with pytest.raises(TerminalError):
        Config((tmp_path,), tmp_path, {"bad": CommandProfile(("python", "-c", "pass"))})


def test_missing_config_and_malformed_json(tmp_path):
    with pytest.raises(TerminalError):
        Config.load(tmp_path / "missing")
    bad = tmp_path / "bad"
    bad.write_text("not-json")
    with pytest.raises(TerminalError):
        Config.load(bad)


@pytest.mark.parametrize("timeout", [True, "100", -1, 0, 3600001])
def test_client_timeout_strict(tmp_path, timeout):
    config = Config.defaults(tmp_path)
    with pytest.raises(TerminalError):
        config.execution("long", None, None, timeout)


def test_shell_text_is_not_a_profile(tmp_path):
    config = Config.defaults(tmp_path)
    with pytest.raises(TerminalError) as exc:
        config.execution("long; anything", None, None, None)
    assert exc.value.code == "COMMAND_DENIED"


@pytest.mark.parametrize(
    "name",
    ["NODE_OPTIONS", "PERL5OPT", "RUBYOPT", "GCONV_PATH", "JAVA_TOOL_OPTIONS", "SSLKEYLOGFILE"],
)
def test_runtime_injection_names_rejected(name):
    assert not Config.env_name_allowed(name)


def test_aggregate_output_quota_rejected(tmp_path):
    config = Config.defaults(tmp_path)
    with pytest.raises(TerminalError, match="Aggregate"):
        dataclasses.replace(config, max_records=1024)
