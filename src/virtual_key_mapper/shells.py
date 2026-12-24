"""Shell snippets: export or unset nonsecret variables, and a hook that refreshes them per directory.

Only attribution values are exported, never a credential. Values are quoted per shell; they may
contain quotes (spend-log metadata is JSON).
"""

import shlex
from typing import Sequence

SHELLS = ("bash", "zsh", "fish", "pwsh")


def _single_quoted(value: str, shell: str) -> str:
    if shell == "pwsh":
        return "'" + value.replace("'", "''") + "'"
    if shell == "fish":
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return shlex.quote(value)


def assignments(shell: str, values: dict[str, str | None]) -> str:
    """Statements that set each variable to its value, or unset it when the value is None."""
    lines = []
    for name, value in values.items():
        if shell == "pwsh":
            lines.append(
                f"$env:{name} = {_single_quoted(value, shell)}" if value is not None
                else f"Remove-Item -Path Env:{name} -ErrorAction SilentlyContinue"
            )
        elif shell == "fish":
            lines.append(f"set -gx {name} {_single_quoted(value, shell)}" if value is not None else f"set -e {name}")
        else:
            lines.append(f"export {name}={_single_quoted(value, shell)}" if value is not None else f"unset {name}")
    return "\n".join(lines)


def hook(shell: str, argv: list[str], clear: Sequence[str] = ()) -> str:
    """A snippet for the shell profile that runs ``argv + ["--directory", <current directory>]`` on directory change.

    ``argv`` must print ``assignments`` for the same shell. The ``clear`` variables are unset before it
    runs, so a failing or missing command cannot leave them set from another directory. The snippet also
    defines the refresh that ``fresh_start`` runs, for changes a directory change does not show.
    """
    unset = [f"    {line}" for line in assignments(shell, dict.fromkeys(clear)).splitlines()]
    if shell == "pwsh":
        command = "& " + " ".join(_single_quoted(arg, shell) for arg in argv)
        return "\n".join([
            "# vkm: set the labels for tools started from this directory.",
            "function global:__VkmRefresh {",
            "    $global:__VkmDirectory = $PWD.Path",
            *unset,
            f"    ({command} '--directory' $PWD.Path) | Out-String | Invoke-Expression",
            "}",
            "$global:__VkmDirectory = $null",
            "# Loading the profile again must not wrap the wrapper (it would call itself).",
            "if (\"$function:prompt\" -notmatch '__VkmPrompt') { $global:__VkmPrompt = $function:prompt }",
            "function global:prompt {",
            "    if ($PWD.Path -ne $global:__VkmDirectory) { __VkmRefresh }",
            "    & $global:__VkmPrompt",
            "}",
        ])
    # No standard input: the command must not take what is piped to the tool.
    command = " ".join(shlex.quote(arg) for arg in argv) + ' --directory "$PWD" </dev/null'
    if shell == "fish":
        return "\n".join([
            "# vkm: set the labels for tools started from this directory.",
            "function __vkm_refresh --on-variable PWD",
            *unset,
            f"    {command} | source",
            "end",
            "__vkm_refresh",
        ])
    if shell == "zsh":
        return "\n".join([
            "# vkm: set the labels for tools started from this directory.",
            "__vkm_refresh() {",
            *unset,
            f'    eval "$({command})"',
            "}",
            "autoload -Uz add-zsh-hook",
            "add-zsh-hook chpwd __vkm_refresh",
            "__vkm_refresh",
        ])
    return "\n".join([
        "# vkm: set the labels for tools started from this directory.",
        "__vkm_refresh() {",
        '    __vkm_directory="$PWD"',
        *unset,
        f'    eval "$({command})"',
        "}",
        "__vkm_hook() {",
        "    local status=$?  # Keep $? for prompt commands that run after this one.",
        '    if [ "$PWD" != "${__vkm_directory-}" ]; then __vkm_refresh; fi',
        '    return "$status"',
        "}",
        'case ";${PROMPT_COMMAND-};" in',
        '    *";__vkm_hook;"*) ;;',
        '    *) PROMPT_COMMAND="__vkm_hook${PROMPT_COMMAND:+;$PROMPT_COMMAND}" ;;',
        "esac",
    ])


def fresh_start(shell: str, elsewhere: list[str], tool: str = "codex") -> str:
    """Make ``tool`` start with the directory's current labels and ``--no-daemon``; needs the ``hook`` snippet.

    The labels can change without a directory change ('repo bind', an edited .vkm, a git pull), and a
    script can change directory without a prompt. A shared daemon would keep another terminal's variables.
    With an argument that names another folder to work in, ``elsewhere + ["--", <arguments>]`` starts the
    tool instead: it finds the folder and sets its labels for that one process.
    """
    if shell == "pwsh":
        quoted = ", ".join(_single_quoted(arg, shell) for arg in elsewhere)
        return "\n".join([
            f"function global:{tool} {{",
            f"    if (@($args) -cmatch '^(-C|--cd(=|$))') {{ $command = @({quoted}, '--') }} else {{",
            "        __VkmRefresh",
            f"        $command = @((Get-Command {tool} -CommandType Application | Select-Object -First 1).Source, '--no-daemon')",
            "    }",
            "    $program = $command[0]",
            "    $command = @($command | Select-Object -Skip 1)  # Stays a list with one item.",
            "    # A function gets piped input in $input; the tool reads it from its standard input.",
            "    if ($MyInvocation.ExpectingInput) { $input | & $program @command @args } else { & $program @command @args }",
            "}",
        ])
    start = " ".join(shlex.quote(arg) for arg in elsewhere)
    if shell == "fish":
        return "\n".join([
            f"function {tool} --wraps {tool}",
            # Without arguments 'string match' would read what is piped to the tool.
            "    if set -q argv[1]; and string match -qr -- '^(-C|--cd(=|$))' $argv",
            f"        {start} -- $argv",
            "        return",
            "    end",
            "    __vkm_refresh",
            f"    command {tool} --no-daemon $argv",
            "end",
        ])
    return "\n".join([
        f"{tool}() {{",
        "    local argument",
        '    for argument in "$@"; do',
        '        case "$argument" in',
        f'            -C*|--cd|--cd=*) {start} -- "$@"; return ;;',
        "        esac",
        "    done",
        "    __vkm_refresh",
        f'    command {tool} --no-daemon "$@"',
        "}",
    ])


def pwsh_loader(argv: list[str]) -> list[str]:
    """PowerShell arguments that load the hook printed by ``argv`` without any script file.

    For machines whose execution policy blocks profiles and other .ps1 files: the policy does not
    apply to commands passed with -Command, so a terminal can load the hook when it starts.
    """
    command = "& " + " ".join(_single_quoted(arg, "pwsh") for arg in argv) + " | Out-String | Invoke-Expression"
    return ["-NoExit", "-Command", command]
