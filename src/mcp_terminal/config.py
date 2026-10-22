"""Owner-controlled fixed argv profiles. This is an execution policy, NOT a sandbox."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .errors import TerminalError, integer, string

ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# Known injection/secret names are denied; business variables still need Owner semantic review.
BLOCKED_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|CREDENTIAL|API_KEY|PRIVATE_KEY)")
BASE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
RUNTIME_ENV = frozenset(
    {
        "NODE_OPTIONS",
        "NODE_PATH",
        "PERL5OPT",
        "PERL5LIB",
        "RUBYOPT",
        "RUBYLIB",
        "GCONV_PATH",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "CLASSPATH",
        "RUSTC_WRAPPER",
        "RUSTC_WORKSPACE_WRAPPER",
        "BUNDLE_GEMFILE",
        "GI_TYPELIB_PATH",
        "SSLKEYLOGFILE",
    }
)


@dataclass(frozen=True)
class CommandProfile:
    argv: tuple[str, ...]
    allowed_env: tuple[str, ...] = ()


@dataclass
class Config:
    allowed_roots: tuple[Path, ...]
    default_cwd: Path
    commands: dict[str, CommandProfile] = field(default_factory=dict)
    max_sessions: int = 8
    max_records: int = 32
    buffer_bytes: int = 1048576
    buffer_records: int = 65536
    default_timeout_ms: int = 30000
    max_timeout_ms: int = 300000
    retention_seconds: int = 300
    max_input_bytes: int = 65536

    def __post_init__(self) -> None:
        if os.name != "posix":
            raise TerminalError("UNSUPPORTED_PLATFORM", "Only POSIX process groups are supported")
        try:
            self.allowed_roots = tuple(Path(p).resolve(strict=True) for p in self.allowed_roots)
            self.default_cwd = Path(self.default_cwd).resolve(strict=True)
        except (OSError, ValueError, RuntimeError) as exc:
            raise TerminalError("INVALID_CONFIG", "Configured roots must exist") from exc
        if not self.allowed_roots or any(not p.is_dir() for p in self.allowed_roots):
            raise TerminalError(
                "INVALID_CONFIG", "At least one existing directory root is required"
            )
        self.resolve_cwd(str(self.default_cwd))
        for name, low, high in (
            ("max_sessions", 1, 64),
            ("max_records", 1, 1024),
            ("buffer_bytes", 4, 16777216),
            ("buffer_records", 1, 1048576),
            ("default_timeout_ms", 100, 3600000),
            ("max_timeout_ms", 100, 3600000),
            ("retention_seconds", 1, 86400),
            ("max_input_bytes", 1, 1048576),
        ):
            integer(getattr(self, name), name, low, high)
        if self.max_records < self.max_sessions or self.default_timeout_ms > self.max_timeout_ms:
            raise TerminalError("INVALID_CONFIG", "Inconsistent limits")
        if (
            self.max_records * self.buffer_records > 2097152
            or self.max_records * self.buffer_bytes > 67108864
        ):
            raise TerminalError(
                "INVALID_CONFIG", "Aggregate output quota exceeds safe record/payload limits"
            )
        for key, profile in self.commands.items():
            string(key, "command_id", 128)
            if not isinstance(profile, CommandProfile) or not profile.argv:
                raise TerminalError("INVALID_CONFIG", "Each command needs a fixed argv")
            for arg in profile.argv:
                if not isinstance(arg, str) or "\x00" in arg or len(arg) > 65536:
                    raise TerminalError("INVALID_CONFIG", "Invalid fixed argv")
            if not Path(profile.argv[0]).is_absolute():
                raise TerminalError("INVALID_CONFIG", "Executable paths must be absolute")
            for name in profile.allowed_env:
                if not self.env_name_allowed(name):
                    raise TerminalError("INVALID_CONFIG", "Unsafe environment override name")

    @staticmethod
    def env_name_allowed(name: object) -> bool:
        return (
            isinstance(name, str)
            and bool(ENV_NAME.fullmatch(name))
            and not name.startswith(("PYTHON", "LD_", "DYLD_"))
            and name not in {"PATH", "HOME", "SHELL", "ENV", "BASH_ENV", "IFS", "CDPATH"}
            and name not in RUNTIME_ENV
            and not BLOCKED_ENV.search(name)
        )

    def resolve_cwd(self, cwd: str | None) -> Path:
        if cwd is not None:
            string(cwd, "cwd")
        try:
            path = Path(cwd).resolve(strict=True) if cwd is not None else self.default_cwd
        except (OSError, ValueError, RuntimeError) as exc:
            raise TerminalError("INVALID_CWD", "Working directory does not exist") from exc
        if not path.is_dir():
            raise TerminalError("INVALID_CWD", "Working directory is not a directory")
        if not any(path == root or root in path.parents for root in self.allowed_roots):
            raise TerminalError("CWD_DENIED", "Working directory is outside configured roots")
        return path

    def execution(
        self, command_id: str, cwd: str | None, env: dict[str, str] | None, timeout_ms: int | None
    ) -> tuple[CommandProfile, Path, dict[str, str], int]:
        string(command_id, "command_id", 128)
        profile = self.commands.get(command_id)
        if profile is None:
            raise TerminalError("COMMAND_DENIED", "Command profile is not approved")
        directory = self.resolve_cwd(cwd)
        timeout = (
            self.default_timeout_ms
            if timeout_ms is None
            else integer(timeout_ms, "timeout_ms", 100, self.max_timeout_ms)
        )
        result = dict(BASE_ENV)  # Do NOT inherit os.environ.
        if env is not None:
            if not isinstance(env, dict) or len(env) > 32:
                raise TerminalError("INVALID_ARGUMENT", "env must be a bounded object")
            for name, value in env.items():
                if name not in profile.allowed_env or not self.env_name_allowed(name):
                    raise TerminalError("ENV_DENIED", "Environment override is not approved")
                if (
                    not isinstance(value, str)
                    or "\x00" in value
                    or len(value.encode("utf-8")) > 4096
                ):
                    raise TerminalError("INVALID_ARGUMENT", "Invalid environment value")
                result[name] = value
        return profile, directory, result, timeout

    @classmethod
    def defaults(cls, cwd: Path | None = None) -> Config:
        root = (cwd or Path.cwd()).resolve()
        demo = Path(__file__).with_name("demo_process.py").resolve()
        modes = (
            "stream",
            "interactive",
            "long",
            "unicode",
            "flood",
            "exit7",
            "empty",
            "children",
            "closed-stdin",
            "split-utf8",
            "invalid-utf8",
            "eof",
            "ignore-term",
        )
        commands = {
            mode: CommandProfile((str(Path(sys.executable).resolve()), "-I", "-u", str(demo), mode))
            for mode in modes
        }
        return cls(allowed_roots=(root,), default_cwd=root, commands=commands)

    @classmethod
    def load(cls, file: Path) -> Config:
        try:
            if file.stat().st_size > 1048576:
                raise ValueError("oversize")
            data = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("object required")
            required = {"allowed_roots", "default_cwd", "commands"}
            fields = set(cls.__dataclass_fields__)
            if not required <= data.keys() or data.keys() - fields:
                raise ValueError("invalid fields")
            if (
                not isinstance(data["allowed_roots"], list)
                or not all(
                    isinstance(p, str) and Path(p).is_absolute() for p in data["allowed_roots"]
                )
                or not isinstance(data["default_cwd"], str)
                or not Path(data["default_cwd"]).is_absolute()
            ):
                raise ValueError("absolute directories required")
            if not isinstance(data["commands"], dict) or len(data["commands"]) > 128:
                raise ValueError("commands required")
            commands = {}
            for key, value in data["commands"].items():
                if not isinstance(value, dict) or value.keys() - {"argv", "allowed_env"}:
                    raise ValueError("invalid profile")
                if not isinstance(value.get("argv"), list) or not isinstance(
                    value.get("allowed_env", []), list
                ):
                    raise ValueError("invalid profile lists")
                commands[key] = CommandProfile(
                    tuple(value["argv"]), tuple(value.get("allowed_env", []))
                )
            data["commands"] = commands
            data["allowed_roots"] = tuple(Path(p) for p in data["allowed_roots"])
            data["default_cwd"] = Path(data["default_cwd"])
            return cls(**data)
        except TerminalError:
            raise
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            raise TerminalError(
                "INVALID_CONFIG", "Cannot load validated local configuration"
            ) from exc
