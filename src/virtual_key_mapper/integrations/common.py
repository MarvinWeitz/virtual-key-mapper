import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

from ..adapters import IntegrationContext
from ..errors import CredentialError
from ..labels import LAUNCH_VARIABLE, Attribution, launch_marker, parse_launch_marker
from ..programs import find_program

TOKEN_VARIABLE = "VKM_TOKEN"
# Set with the header variables by the shell hook and 'run codex': the session's attribution was resolved.
ATTRIBUTION_VARIABLE = "VKM_ATTRIBUTION"
HEADER_PREFIX = "VKM_HEADER_"
# Set for one launch whose arguments name another folder to work in: where it starts and that folder.
DIRECTORY_VARIABLE = "VKM_WORKING_DIRECTORY"


def set_launch_marker(env: MutableMapping[str, str], attribution: Attribution | None) -> None:
    """Record the launch's --label values (VKM_LAUNCH_LABELS) for the child; drop an inherited marker otherwise.

    Only explicit labels: tools that resolve per directory (the Claude guard, the OpenCode plugin) pass
    them back with 'repo show --launch', and everything else still comes from the directory.
    """
    explicit = {} if attribution is None else {
        label.key: label.value for label in attribution.labels if label.source == "explicit"
    }
    if explicit:
        env[LAUNCH_VARIABLE] = launch_marker(explicit)
    else:
        env.pop(LAUNCH_VARIABLE, None)


def launch_labels(environ: Mapping[str, str]) -> dict[str, str | None]:
    """The --label values of the launch that started this process, to resolve as explicit; {} if none or malformed."""
    return parse_launch_marker(environ.get(LAUNCH_VARIABLE))


def set_working_directory(env: MutableMapping[str, str], start: Path, directory: Path) -> None:
    """Record for the token command that a tool started in ``start`` works in ``directory``; drop an inherited record."""
    if directory != start:
        env[DIRECTORY_VARIABLE] = json.dumps([str(start), str(directory)])
    else:
        env.pop(DIRECTORY_VARIABLE, None)


def working_directory(environ: Mapping[str, str], start: Path) -> Path:
    """The folder whose labels apply to a tool started in ``start``; a record of another start does not count."""
    try:
        started, directory = json.loads(environ.get(DIRECTORY_VARIABLE, ""))
        return Path(directory) if started == str(start) else start
    except (ValueError, TypeError, RecursionError):
        return start


def child_environment(context: IntegrationContext, attribution: Attribution | None) -> dict[str, str]:
    """Copy this process's environment for one child with its credential and launch marker; the parent is unchanged."""
    env = os.environ.copy()
    env[TOKEN_VARIABLE] = context.token
    set_launch_marker(env, attribution)
    return env


def attribution_headers(context: IntegrationContext, attribution: Attribution | None) -> dict[str, str]:
    """The gateway's headers for these labels; names and values must be safe in any tool's header configuration.

    Raises (MissingLabelsError) while required labels have no value, so nothing is configured without them.
    """
    headers = context.headers(attribution)
    for name, value in headers.items():
        if not re.fullmatch(r"[A-Za-z0-9-]+", name) or any(not 32 <= ord(char) <= 126 for char in value):
            raise CredentialError("The gateway adapter produced an invalid attribution header.")
    return headers


def shell_command(argv: Sequence[str]) -> str:
    """Quote a command for tools that run it through a shell.

    On Windows the same string may run under cmd or Git Bash (Claude Code uses Git Bash for hooks), so
    every argument is double-quoted with forward slashes, which both read literally; characters either
    shell would expand inside double quotes are refused.
    """
    if os.name == "nt":
        if any(char in arg for arg in argv for char in '%!"$`\r\n'):
            raise CredentialError(
                "A path in the credential helper command contains shell metacharacters; "
                "install the CLI and keep its configuration in a simple path."
            )
        return " ".join('"' + arg.replace("\\", "/") + '"' for arg in argv)
    return shlex.join(argv)


def header_variable(name: str) -> str:
    """A fixed environment variable for one attribution header, for tools that read header values from the environment."""
    return HEADER_PREFIX + re.sub(r"[^A-Z0-9]", "_", name.upper())


def header_environment(context: IntegrationContext, attribution: Attribution | None) -> dict[str, str | None]:
    """Header variables for tools that read headers from the environment (Codex): a value, or None to unset.

    Every header the adapter can send is listed, so an omitted one never keeps another folder's value.
    ATTRIBUTION_VARIABLE is set only with an attribution; without one everything is unset.
    """
    values: dict[str, str | None] = {header_variable(name): None for name in context.labels.header_names()}
    headers = attribution_headers(context, attribution)
    for name, value in headers.items():
        values[header_variable(name)] = value
    values[ATTRIBUTION_VARIABLE] = "1" if attribution is not None else None
    return values


def require_attribution_environment(environ: Mapping[str, str]) -> None:
    """For ``token --require-attribution-env``: no resolved attribution in this session, no credential."""
    if environ.get(ATTRIBUTION_VARIABLE) != "1":
        raise CredentialError(
            f"No labels for this session ({ATTRIBUTION_VARIABLE} not set). Add the hook from "
            "'vkm shell-init SHELL' to your shell profile, or start the tool with 'vkm run'."
        )


def require_current_attribution(
    context: IntegrationContext, attribution: Attribution, directory: Path, environ: Mapping[str, str],
) -> None:
    """No credential either when the session's header variables are not the ones for the tool's folder now.

    The variables are fixed when the tool starts; the labels can change after that, and a script can start
    the tool from another folder than the one the shell hook last saw.
    """
    if any(environ.get(name) != value for name, value in header_environment(context, attribution).items()):
        raise CredentialError(
            f"This session's labels are not the current ones of {directory} (profile '{context.profile.name}'): they "
            "changed, or the tool was started from another folder. Start the tool again; in a script, start it with "
            "'vkm run'."
        )


def run(name: str, command: list[str], env: dict[str, str]) -> int:
    """Start the installed tool with a child-only environment and return its exit status."""
    executable = find_program(command[0])
    if executable is None:
        raise CredentialError(f"Install '{name}' and make it available on PATH.")
    return execute(name, [executable, *command[1:]], env)


def execute(name: str, command: list[str], env: dict[str, str]) -> int:
    try:
        return subprocess.run(command, env=env, check=False).returncode
    except OSError:
        raise CredentialError(f"Cannot start '{name}'; check its installation.") from None
