"""Codex configured once in its user config.toml, with a token command and environment-driven headers.

Codex has no per-repository way to set provider headers (project config may not touch providers), so
attribution header values come from environment variables (one per header, unset when the header is
omitted), set per directory and at each start by ``shell-init`` or by ``run codex`` together with
``VKM_ATTRIBUTION=1``. The token command is called with ``--require-attribution-env`` and refuses without
that variable, or when the values are not the current ones of the folder Codex was started in (or works
in with ``-C``, see ``common.working_directory``). Codex then sends the request without a credential,
which the gateway rejects: nothing goes through without its labels. Setup lists every header the adapter
can send, so later changes to the label definitions or outputs need no new setup. Codex reruns the
command every ``refresh_interval_ms`` and once after a 401.

Both must come from the session's own environment. Interactive Codex otherwise runs sessions in
a shared background daemon that keeps the environment of the terminal that started it: requests
then carry no labels, or another folder's. So ``run codex`` and the shell hook start Codex with
``--no-daemon``, and setup turns off ``features.daemon_auto_start``.
"""

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

from ..adapters import Api, IntegrationContext, RemovalContext
from ..errors import CredentialError
from ..labels import Attribution
from ..profiles import atomic_write_text
from .common import header_environment, header_variable, run, set_launch_marker, set_working_directory

PROVIDER = "vkm"
REQUIRE_ENV = "--require-attribution-env"
_TOP = ("# >>> vkm: managed by 'vkm setup codex' >>>", "# <<< vkm <<<")
_TABLES = ("# >>> vkm tables: managed by 'vkm setup codex' >>>", "# <<< vkm tables <<<")
_CLEARED = ("OPENAI_API_KEY", "OPENAI_BASE_URL")
NO_DAEMON = "--no-daemon"
_REPLACED = "# Replaced by 'vkm setup codex --replace'; '--remove' puts it back: "
# Longer than one renewal can take: waiting for another process's renewal, then two slow gateway requests.
TOKEN_TIMEOUT_MS = 130000


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    return Path(environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def _without_blocks(text: str) -> str:
    for start, end in (_TOP, _TABLES):
        text = re.sub(rf"\n?{re.escape(start)}\n.*?{re.escape(end)}\n?", "\n", text, flags=re.DOTALL)
    return text.strip("\n") + "\n" if text.strip() else ""


def _replaced_line(text: str) -> str | None:
    """The user's model_provider line that an earlier 'setup --replace' keeps in the managed block."""
    found = re.search(rf"^{re.escape(_REPLACED)}(.*)$", text, flags=re.MULTILINE)
    return found[1] if found else None


def _take_provider_line(text: str, parsed: dict) -> tuple[str, str] | None:
    """``text`` without its top-level model_provider line, and that line; None when it is not on one line of its own."""
    expected = {key: value for key, value in parsed.items() if key != "model_provider"}
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if not re.match(r"""\s*["']?model_provider["']?\s*=""", line):
            continue
        remaining = "\n".join(lines[:index] + lines[index + 1:])
        try:
            if tomllib.loads(remaining) == expected:  # Not the same key in a table, or text inside a string.
                return remaining, line.strip()
        except (tomllib.TOMLDecodeError, RecursionError):
            continue
    return None


def _toml(value) -> str:
    """A TOML value; JSON strings and arrays of strings are valid TOML."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(key)} = {_toml(item)}" for key, item in value.items()) + " }"
    return json.dumps(value)


def _apply(env: MutableMapping[str, str], values: Mapping[str, str | None]) -> None:
    for name, value in values.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value


class Codex:
    """Codex through the gateway's OpenAI Responses API."""

    name = "codex"

    def provider(self, context: IntegrationContext) -> dict:
        """The provider settings shared by setup (config.toml) and run (-c overrides)."""
        headers = {name: header_variable(name) for name in context.labels.header_names()}
        for name in headers:
            if not re.fullmatch(r"[A-Za-z0-9-]+", name):
                raise CredentialError("The gateway adapter produced an invalid attribution header name.")
        command = context.cli_command("token", "--profile", context.profile.name, REQUIRE_ENV)
        return {
            "name": "vkm",
            "base_url": context.gateway.endpoint(Api.OPENAI_RESPONSES),
            "wire_api": "responses",
            "env_http_headers": headers,
            "auth": {"command": command[0], "args": list(command[1:]), "timeout_ms": TOKEN_TIMEOUT_MS, "refresh_interval_ms": 240000},
        }

    # Launch

    def directory(self, args: Sequence[str], start: Path) -> Path:
        """The folder Codex works in: the last ``-C``/``--cd`` before ``--``, otherwise where it starts."""
        chosen, expected = None, False
        for arg in args:
            if expected:
                chosen, expected = arg, False
            elif arg == "--":
                break
            elif arg in ("-C", "--cd"):
                expected = True
            elif arg.startswith("--cd="):
                chosen = arg.removeprefix("--cd=")
            elif arg.startswith("-C"):
                chosen = arg.removeprefix("-C").removeprefix("=")
        try:
            return (start / chosen).resolve() if chosen else start
        except (OSError, RuntimeError):
            raise CredentialError("Cannot resolve the folder given with -C.") from None

    def start(self, args: list[str], values: Mapping[str, str | None], start: Path) -> int:
        """For the shell hook: Codex as the user configured it, with these header variables for this process only."""
        env = os.environ.copy()
        _apply(env, values)
        set_working_directory(env, start, self.directory(args, start))
        return run(self.name, ["codex", NO_DAEMON, *args], env)

    def command(
        self, context: IntegrationContext, attribution: Attribution | None, args: list[str], model: str | None,
    ) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        for name in _CLEARED:
            env.pop(name, None)
        # Header values come from the environment so they never reach argv; the token is never passed.
        # Inherited ones (another folder's shell hook) are unset when this launch omits them.
        _apply(env, header_environment(context, attribution))
        set_launch_marker(env, attribution)
        start = Path.cwd().resolve()
        set_working_directory(env, start, self.directory(args, start))
        settings = {"model_provider": PROVIDER}
        for key, value in self.provider(context).items():
            if isinstance(value, dict):
                settings.update({f"model_providers.{PROVIDER}.{key}.{item}": entry for item, entry in value.items()})
            else:
                settings[f"model_providers.{PROVIDER}.{key}"] = value
        command = ["codex", NO_DAEMON]
        for key, value in settings.items():
            command.extend(["-c", key + "=" + json.dumps(value)])
        if model:
            command.extend(["--model", model])
        return command + args, env

    def launch(
        self, context: IntegrationContext, attribution: Attribution | None, args: list[str], model: str | None,
    ) -> int:
        return run(self.name, *self.command(context, attribution, args, model))

    # User-level setup

    def _read(self, path: Path) -> tuple[str | None, str, dict]:
        try:
            original = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            original = None
        except (OSError, UnicodeError):
            raise CredentialError(f"Cannot read {path}.") from None
        rest = _without_blocks(original or "")
        try:
            parsed = tomllib.loads(rest)
        except (tomllib.TOMLDecodeError, RecursionError):
            raise CredentialError(f"{path} is not valid TOML; fix it first, nothing was changed.") from None
        return original, rest, parsed

    def _write(self, path: Path, text: str, original: str | None) -> None:
        try:
            tomllib.loads(text)
        except (tomllib.TOMLDecodeError, RecursionError):
            raise CredentialError(f"Could not produce a valid {path}; nothing was changed.") from None
        try:
            current = path.read_text(encoding="utf-8") if path.exists() else None
            if current != original:
                raise CredentialError(f"{path} changed while it was being updated; nothing was changed, retry.")
            permissions = path.stat().st_mode & 0o777 if path.exists() else None
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, text, permissions=permissions, follow_symlinks=True)
        except OSError:
            raise CredentialError(f"Cannot write {path}; nothing was changed.") from None

    def setup(self, context: IntegrationContext, model: str | None = None, replace: bool = False) -> list[str]:
        path = config_path()
        original, rest, parsed = self._read(path)
        replaced = _replaced_line(original or "")
        notes = []
        if parsed.get("model_provider") not in (None, PROVIDER):
            selected = json.dumps(parsed["model_provider"])
            if not replace:
                raise CredentialError(f"{path} already selects model_provider {selected}; rerun with --replace to replace it.")
            taken = _take_provider_line(rest, parsed)
            if taken is None:
                raise CredentialError(f"{path} selects model_provider {selected} in an unusual way; remove it, then rerun setup.")
            rest, replaced = taken
            rest = rest if rest.strip() else ""
            notes.append(f"Replaced model_provider {selected}; 'vkm setup codex --remove' puts it back.")
        if PROVIDER in parsed.get("model_providers", {}):
            raise CredentialError(f"{path} already defines [model_providers.{PROVIDER}] outside the managed block.")
        top = [*([_REPLACED + replaced] if replaced else []), f"model_provider = {json.dumps(PROVIDER)}"]
        features = parsed.get("features")
        if features is None:
            top.append("features.daemon_auto_start = false")
        elif not isinstance(features, dict) or features.get("daemon_auto_start") is not False:
            notes.append(
                f"Note: {path} has its own [features]; add daemon_auto_start = false there, otherwise a shared "
                "Codex daemon can send requests with another folder's labels."
            )
        if model and "model" not in parsed:
            top.append(f"model = {json.dumps(model)}")
        elif model:
            notes.append(f"Note: {path} already sets a model; it was left unchanged.")
        provider = self.provider(context)
        auth = provider.pop("auth")
        tables = [f"[model_providers.{PROVIDER}]"] + [f"{key} = {_toml(value)}" for key, value in provider.items()]
        tables += ["", f"[model_providers.{PROVIDER}.auth]"] + [f"{key} = {_toml(value)}" for key, value in auth.items()]
        text = "\n".join([_TOP[0], *top, _TOP[1], ""]) + (rest + "\n" if rest else "") + "\n".join([_TABLES[0], *tables, _TABLES[1], ""])
        self._write(path, text, original)
        return [
            f"Configured {path} for profile '{context.profile.name}'. Codex renews the credential itself.",
            "Codex reads the labels from the environment: add the hook printed by "
            "'vkm shell-init bash|zsh|fish|pwsh' to your shell profile, or start Codex with "
            "'vkm run codex'. Without them (or while required labels are missing), Codex gets no credential "
            "and the gateway refuses the request. "
            "Where PowerShell may not run scripts (no profile), 'vkm shell-init pwsh --terminal' prints a "
            "terminal command line that loads the hook instead.",
            "If a Codex daemon is already running, stop it once: 'codex app-server daemon stop'.",
            *notes,
        ]

    def remove(self, context: RemovalContext | IntegrationContext) -> list[str]:
        path = config_path()
        original, rest, parsed = self._read(path)
        if original is None or not any(marker in original for marker in (_TOP[0], _TABLES[0])):
            return [f"{path} has no vkm configuration."]
        replaced = _replaced_line(original)
        if replaced and "model_provider" not in parsed:
            rest = replaced + "\n" + rest
        self._write(path, rest, original)
        return [f"Removed the vkm configuration from {path}."]
