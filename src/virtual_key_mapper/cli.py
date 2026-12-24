import argparse
import dataclasses
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Sequence

from . import __version__
from .adapters import IntegrationContext
from .errors import CredentialError
from .labels import (
    MAX_VALUE, NO_LABELS_NOTICE, SOURCES, Attribution, Choice, Label, LabelConfig, LabelDefinition, MissingLabelsError,
    OutputOverride, definitions_from_dict, validate_key, validate_value,
)
from .profiles import Profile, ProfileStore, default_home, with_label, with_output, without_label
from .integrations.common import (
    ATTRIBUTION_VARIABLE, DIRECTORY_VARIABLE, HEADER_PREFIX, header_environment, header_variable, launch_labels,
    require_attribution_environment, require_current_attribution, working_directory,
)
from .integrations.claude import GUARD_SECONDS, PROFILE_VARIABLE, RELOAD_SECONDS, REQUIRE_GATEWAY
from .registry import AUTH, GATEWAYS, INTEGRATIONS, auth_for, gateway_for, gateway_outputs
from .repositories import RepositoryStore, find_checkout
from .resolve import load_config, missing_error
from .proxy import PROXY_PORT, Proxy, proxy_key
from .server import serve
from .service import CLAUDE, SOURCE_OPTIONS, Service, add_profile, check_profile, checkout_origin, profile_document
from .shells import SHELLS, assignments, fresh_start, hook, pwsh_loader
from .storage import NativeKeyring


def notify(message: str) -> None:
    print(message, file=sys.stderr)


class Context(Service):
    """Per-invocation state: the parsed arguments and the selected profile's operations."""

    def __init__(self, store: ProfileStore, args: argparse.Namespace) -> None:
        # The adapters are looked up here at call time, so tests can replace them in this module.
        super().__init__(store, getattr(args, "profile", None), notify=notify, keyring=NativeKeyring, auth_factory=auth_for)
        self.args = args

    def notices(self) -> None:
        """For text commands only: dropped profile pieces, document remarks, and when no label is defined."""
        for notice in self.labels.notices:
            notify(notice)
        if not self.labels.definitions:
            notify(NO_LABELS_NOTICE)


def launch(agent: str, context: IntegrationContext, attribution: Attribution, arguments: list[str], model: str | None) -> int:
    return INTEGRATIONS[agent].launch(context, attribution, arguments, model)


def _directory(args: argparse.Namespace) -> Path:
    directory = getattr(args, "directory", None)
    try:
        return (directory.expanduser() if directory is not None else Path.cwd()).resolve()
    except (OSError, RuntimeError):
        raise CredentialError("Cannot resolve the directory.") from None


# Label values from the command line and the terminal picker


def _label_values(context: Context, pairs: Sequence[str] | None, source: str) -> dict[str, str]:
    """``--label KEY=VALUE`` arguments checked against the definitions; ``KEY=`` gives "" (no value)."""
    values: dict[str, str] = {}
    for pair in pairs or ():
        key, separator, value = pair.partition("=")
        if not separator:
            raise CredentialError(f"Use --label KEY=VALUE, not {json.dumps(pair[:80])}.")
        validate_key(key)
        if key in values:
            raise CredentialError(f"--label {key} is given more than once.")
        values[key] = value
    return context.explicit(values, source)


def _pick(context: Context, definition: LabelDefinition) -> str:
    """Ask for one value: a listed one when values are offered, otherwise any valid typed value."""
    key = definition.key
    choices, origin = context.offered(definition)
    # A number may be typed for a position only while it cannot also be one of the values (customer IDs 10, 3 and 1).
    numbered = not any(choice.id.isdecimal() and 1 <= int(choice.id) <= len(choices) for choice in choices or ())
    description = f" - {json.dumps(definition.description)}" if definition.description else ""
    notify(f"Label {key}{description}")
    if choices:
        if origin == "catalogue":
            notify("The gateway's list is not an authorization list. Choose the approved value:")
        for index, choice in enumerate(choices, 1):
            text = choice.name or choice.description
            notify(f"{f'{index}.' if numbered else '-'} {json.dumps(choice.id)}{f' - {json.dumps(text)}' if text else ''}")
        print(f"{key} ({'number or exact value' if numbered else 'exact value'}): ", end="", file=sys.stderr, flush=True)
    else:
        if origin == "catalogue":
            notify(f"The gateway lists no values for '{key}'.")
        print(f"{key} (value): ", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline().strip()
    if not answer or len(answer) > MAX_VALUE:
        raise CredentialError(f"No value chosen for '{key}'; nothing was saved. Pass --label {key}=VALUE instead.")
    if choices:
        if numbered and answer.isascii() and answer.isdecimal() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1].id
        if any(choice.id == answer for choice in choices):
            return answer
        raise CredentialError(f"Invalid choice for '{key}'; choose a displayed value{' or number' if numbered else ''}, or pass --label {key}=VALUE.")
    return validate_value(answer, key)


def _ask(context: Context, keys: Sequence[str]) -> dict[str, str]:
    """Ask in the terminal for each key; nothing is returned (or saved) unless every answer is valid."""
    return {key: _pick(context, context.labels.get(key)) for key in keys}


def _describe_label(label: Label, definition: LabelDefinition) -> str:
    required = " (required)" if definition.required else ""
    if label.value is None:
        text = f"{label.key}{required}: no value"
    else:
        choice = definition.choice(label.value)
        name = f" ({json.dumps(choice.name)})" if choice is not None and choice.name else ""
        text = f"{label.key}{required} = {json.dumps(label.value)}{name}"
    return text + (f"  [{label.source}: {label.detail}]" if label.source is not None else "")


def _describe_labels(config: LabelConfig, attribution: Attribution) -> list[str]:
    """Each label with its value, source and detail, then the ignored values; for people, not tools."""
    lines = [
        _describe_label(attribution.get(definition.key) or Label(definition.key, None), definition)
        for definition in config.definitions
    ]
    for item in attribution.ignored:
        value = f" = {json.dumps(item.value)}" if item.value is not None else ""
        lines.append(f"Ignored: {item.key}{value}  [{item.source}: {item.detail}]: {item.reason}")
    return lines


def _assigned(labels: dict[str, str]) -> str:
    return ", ".join(f"{key}={json.dumps(value) if value else 'no value'}" for key, value in labels.items())


# Profiles and sessions


def _definitions(args: argparse.Namespace, profile: Profile) -> Profile:
    """Apply the label options of 'profile add/update' in order: --definitions, --no-label, --label, outputs."""
    if args.label is None and (args.required or args.description is not None or args.value or args.strict or args.source):
        raise CredentialError("--required, --description, --value, --strict and --source describe the label of --label KEY.")
    if args.definitions is not None:
        try:
            data = json.loads(args.definitions)
        except (ValueError, RecursionError):
            raise CredentialError('--definitions must be JSON such as {"labels": [...], "outputs": {...}}.') from None
        labels, outputs = definitions_from_dict(data, "--definitions")
        profile = dataclasses.replace(profile, labels=labels, outputs=outputs)
    for key in args.no_label or ():
        profile = without_label(profile, validate_key(key))
    if args.label is not None:
        values = tuple(Choice(value, name or None) for value, _, name in (item.partition("=") for item in args.value or ()))
        profile = with_label(profile, LabelDefinition(
            args.label, args.required, args.description, values or None, args.strict,
            tuple(args.source) if args.source else SOURCES,
        ))
    formats: dict[str, list[str]] = {}
    for item in args.output or ():
        name, separator, text = item.partition("=")
        if not separator:
            raise CredentialError(f"Use --output NAME=FORMAT, not {json.dumps(item[:80])}.")
        formats.setdefault(name, []).append(text)
    changes = [
        *((name, OutputOverride(tuple(texts))) for name, texts in formats.items()),
        *((name, OutputOverride(None, False)) for name in args.output_off or ()),
        *((name, None) for name in args.output_default or ()),
    ]
    names = [output.name for output in gateway_outputs(profile.gateway_type)]
    changed = set()
    for name, override in changes:
        if name not in names:
            raise CredentialError(f"The {profile.gateway_type} gateway has no output '{name}'; it has: {', '.join(names)}.")
        if name in changed:
            raise CredentialError(f"Output '{name}' is changed by more than one option.")
        changed.add(name)
        profile = with_output(profile, name, override)
    return profile


def profile_add(context: Context) -> None:
    args = context.args
    # Each auth kind validates its own settings and rejects ones it does not use.
    settings = {
        name: value for name, value in (("team_id", args.team_id), ("host_profile", args.host_profile)) if value is not None
    }
    profile = _definitions(args, Profile(
        args.name, args.gateway, settings, args.gateway_type, args.auth, args.allow_insecure_localhost, args.rules,
    ))
    add_profile(context.store, profile, notify)
    print(f"Added profile '{profile.name}' ({profile.gateway_type} gateway, {profile.auth_type} sign-in).")


def profile_update(context: Context) -> None:
    args = context.args

    def change(profile: Profile) -> Profile:
        if args.rules is not None or args.no_rules:
            profile = dataclasses.replace(profile, rules=args.rules)
        return _definitions(args, profile)

    changed = change(context.store.get(args.name))
    if args.rules is None and not args.no_rules and not (
        args.label or args.no_label or args.output or args.output_off or args.output_default or args.definitions is not None
    ):
        raise CredentialError(
            "Nothing to change: pass --rules, --no-rules, --label, --no-label, --output, --output-off, --output-default "
            "or --definitions."
        )
    check_profile(context.store, changed, notify, lambda: auth_for(changed, context.store, NativeKeyring).credential().secret)
    profile = context.store.update(args.name, change)
    rules = json.dumps(profile.rules) if profile.rules is not None else "no central rules"
    labels = ", ".join(definition.key for definition in profile.labels) or "none"
    print(f"Profile '{profile.name}' now uses {rules}; its own labels: {labels}. The sign-in is unchanged.")


def profile_list(context: Context) -> None:
    active, profiles = context.store.list()
    for profile in profiles:
        marker = "*" if profile.name == active else " "
        print(f"{marker} {profile.name}\t{profile.gateway}\t{profile.auth_type} {json.dumps(profile.auth, sort_keys=True)}")
    for problem in context.store.invalid().values():
        notify(problem)


def profile_show(context: Context) -> None:
    profile = context.store.get(context.args.name)
    gateway = gateway_for(profile)
    value = profile_document(profile)
    if context.args.json:
        print(json.dumps(value))
        return
    print(json.dumps(value, indent=2))
    try:
        notices = load_config(context.store, profile, gateway.outputs()).notices  # Without a credential.
    except CredentialError as error:
        notices = (f"The label configuration cannot be used: {error}",)
    for notice in notices:
        notify(notice)


def profile_remove(context: Context) -> None:
    context.profile_name = context.args.name
    was_default = context.remove_profile()
    print(f"Removed profile '{context.args.name}'.")
    if was_default:
        notify("There is no default profile now; choose one with 'vkm profile use NAME'.")


def profile_use(context: Context) -> None:
    context.store.select(context.args.name)
    print(f"Selected profile '{context.args.name}'. Running agents are unchanged.")


def login(context: Context) -> None:
    credential = context.login(no_browser=context.args.no_browser, timeout=context.args.timeout)
    print(f"Signed in as {credential.user} for '{context.profile.name}'.")


def _require_attribution(context: Context) -> None:
    """For tools that send the label headers from environment variables (Codex): no current labels, no credential.

    The tool runs this command in the folder it was started in, with the variables it sends.
    """
    require_attribution_environment(os.environ)
    directory = working_directory(os.environ, _directory(context.args))
    checkout = find_checkout(directory)
    attribution = context.resolve(directory, checkout, launch_labels(os.environ), "ignore")
    if attribution.missing:
        raise missing_error(attribution, directory, checkout)
    require_current_attribution(context.integration(), attribution, directory, os.environ)


def token(context: Context) -> None:
    if context.args.require_attribution_env:
        _require_attribution(context)
    if context.args.require_claude_gateway:
        CLAUDE.require_gateway(context.integration(labels=False), _directory(context.args), os.environ)
    if not context.args.json:
        print(context.token())
        return
    print(json.dumps(context.token_document()))


def status(context: Context) -> None:
    print(json.dumps(context.status(), indent=2))


def logout(context: Context) -> None:
    context.logout()
    print(f"Logged out of '{context.profile.name}'. Previously issued access tokens expire naturally.")


def models_list(context: Context) -> None:
    models = context.models()
    if context.args.json:
        print(json.dumps([{"id": model} for model in models], indent=2))
        return
    for model in models:
        print(model)
    notify(f"{len(models)} model(s) the gateway offers '{context.profile.name}'; pass one to --model.")


# Labels, repositories and agents


def labels_list(context: Context) -> None:
    config = context.labels
    if context.args.json:
        print(json.dumps(context.definitions(), indent=2))
        return
    for definition in config.definitions:
        kind = "required" if definition.required else "optional"
        origin = "central rules" if definition.origin == "rules" else "profile"
        description = f": {json.dumps(definition.description)}" if definition.description else ""
        print(f"{definition.key} ({kind}, {origin}){description}")
        if definition.values is not None:
            values = ", ".join(json.dumps(choice.id) for choice in definition.values)
            print(f"  values{' (strict)' if definition.strict else ''}: {values}")
        if definition.sources != SOURCES:
            print(f"  sources: {', '.join(definition.sources)}")
    context.notices()


def labels_values(context: Context) -> None:
    document = context.values_document(context.args.key)
    if context.args.json:
        print(json.dumps(document, indent=2))
        return
    key, origin = document["key"], document["source"]
    choices = document["values"]
    if choices is None:
        notify(f"'{key}' lists no values and the gateway has no catalogue for it; any valid value is accepted.")
        return
    for choice in choices:
        text = choice["name"] or choice["description"]
        print(json.dumps(choice["id"]) + (f"\t{json.dumps(text)}" if text else ""))
    if origin == "values":
        notify(f"{len(choices)} value(s) from the definition of '{key}'.")
    else:
        notify(f"{len(choices)} value(s) from the gateway's catalogue. Visibility is not authorization.")


def _no_profile_yet(context: Context) -> bool:
    """The shell hook is installed, but vkm is not set up: nothing to report on every new terminal."""
    if context.args.profile is not None:
        return False
    try:
        active, profiles = context.store.list()
    except CredentialError:
        return False
    return active is None and not profiles


def _label_environment(
    context: Context, folder: Callable[[], Path], explicit: Callable[[], Mapping[str, str | None]],
) -> dict[str, str | None]:
    """The header variables for a folder, or all of them unset (None) when it has no complete labels; never raises."""
    try:
        directory = folder()
        attribution = context.resolve(directory, find_checkout(directory), explicit(), "ignore")
        return header_environment(context.integration(), attribution)
    except Exception as error:  # noqa: BLE001 - whatever failed, no other folder's labels may stay set.
        # Missing required labels unset everything quietly, like a folder without labels on every cd.
        if not isinstance(error, CredentialError):
            notify("vkm: the labels for this directory could not be resolved; run 'vkm repo show'.")
        elif not isinstance(error, MissingLabelsError) and not _no_profile_yet(context):
            notify(f"vkm: {error}")
        values = {}
        try:
            values.update({header_variable(output.header): None for output in context.gateway.outputs()})
        except Exception:  # noqa: BLE001 - the profile may be what failed; the environment still names the variables.
            pass
        values.update({name: None for name in os.environ if re.fullmatch(HEADER_PREFIX + "[A-Z0-9_]+", name)})
        values[ATTRIBUTION_VARIABLE] = None
        return values


def codex_start(context: Context) -> int:
    """For the shell hook: 'codex -C DIR' with DIR's labels for that process, else as the user configured Codex."""
    codex = INTEGRATIONS["codex"]
    arguments = _tool_arguments(context.args.codex_args)
    start = _directory(context.args)
    values = _label_environment(context, lambda: codex.directory(arguments, start), lambda: launch_labels(os.environ))
    return codex.start(arguments, values, start)


def shell_init(context: Context) -> None:
    profile = ["--profile", context.args.profile] if context.args.profile else []
    if context.args.profile:
        context.store.get(context.args.profile)  # A wrong name fails here; without a name, the profile may be added later.
    command = (*IntegrationContext.cli, "--home", str(context.store.home))
    if context.args.terminal:
        if context.args.shell != "pwsh":
            raise CredentialError("--terminal is for PowerShell; other shells load the hook from their profile.")
        _print_pwsh_terminal([*command, "shell-init", "pwsh", *profile])
        return
    argv = [*command, "repo", "show", "--launch", "--env", context.args.shell, *profile]
    print(hook(context.args.shell, argv, (ATTRIBUTION_VARIABLE, DIRECTORY_VARIABLE)))
    print(fresh_start(context.args.shell, [*command, "codex", "start", *profile]))


def _print_pwsh_terminal(argv: list[str]) -> None:
    args = pwsh_loader(argv)
    name = "PowerShell (vkm)"
    vscode = {
        "terminal.integrated.profiles.windows": {name: {"source": "PowerShell", "args": args}},
        "terminal.integrated.defaultProfile.windows": name,
    }
    print("# Windows Terminal: Settings > your PowerShell profile > Command line (PowerShell 7: pwsh.exe instead):")
    print(f'powershell.exe {args[0]} {args[1]} "{args[2]}"')
    print("# VS Code: add to your user settings (JSON):")
    print(json.dumps(vscode, indent=2)[1:-1].strip("\n"))


def _show_explicit(context: Context) -> dict[str, str | None]:
    """'repo show' explicit labels: the launch marker's with --launch, then --label, which wins per key."""
    explicit: dict[str, str | None] = launch_labels(os.environ) if context.args.launch else {}
    explicit.update(_label_values(context, context.args.label, "explicit"))
    return explicit


def repo_show(context: Context) -> None:
    if context.args.env:
        values = _label_environment(context, lambda: _directory(context.args), lambda: _show_explicit(context))
        print(assignments(context.args.env, values))
        return
    directory = _directory(context.args)
    checkout = find_checkout(directory)
    config = context.labels
    if context.args.json:
        print(json.dumps(context.repository(directory, checkout, _show_explicit(context))))
        return
    # --label keys are checked here; marker keys this profile does not define are only listed as ignored.
    attribution = context.resolve(directory, checkout, _show_explicit(context), "ignore")
    print(f"Repository: {attribution.repository or 'none'}")
    for line in _describe_labels(config, attribution):
        print(line)
    context.notices()
    if not attribution.complete:
        raise missing_error(attribution, directory, checkout)
    config.headers(attribution)  # Exit 1 as well when the headers cannot be built.


def repo_list(context: Context) -> None:
    print(json.dumps(context.bindings(), indent=2))


def repo_bind(context: Context) -> None:
    args = context.args
    directory = _directory(args)
    checkout = find_checkout(directory)
    if not args.shared:
        checkout_origin(checkout)  # Refused before any label is checked or asked for.
    source = "file" if args.shared else "local"
    labels = _label_values(context, args.label, source)
    if not labels:
        missing = context.resolve(directory, checkout).missing
        if not missing:
            print("Every required label has a value here; pass --label KEY=VALUE to set others.")
            return
        # Only ask for what this kind of binding may set; a label's sources may exclude it.
        settable = [key for key in missing if source in context.labels.get(key).sources]
        for key in missing:
            if key not in settable:
                notify(
                    f"'{key}' cannot be set with {SOURCE_OPTIONS[source]}; "
                    f"its sources are: {', '.join(context.labels.get(key).sources)}."
                )
        if not settable:
            raise CredentialError(f"Nothing to ask: no missing required label can be set with {SOURCE_OPTIONS[source]}.")
        if not sys.stdin.isatty():
            raise CredentialError(
                f"No --label given; pass --label KEY=VALUE for {', '.join(settable)}, or run this in a terminal to choose."
            )
        labels = _ask(context, settable)
    binding = context.bind(directory, checkout, labels, shared=args.shared, replace=args.replace)
    if binding.shared:
        print(f"Wrote {binding.target} with {_assigned(binding.labels)}. Commit it to share it with your team.")
    else:
        print(f"Bound {json.dumps(binding.target)} to {_assigned(binding.labels)} for you only.")


def repo_unbind(context: Context) -> None:
    directory = _directory(context.args)
    keys = context.args.label
    repository = context.unbind(directory, find_checkout(directory), keys)
    removed = f"{', '.join(keys)} from your binding" if keys else "your binding"
    print(f"Removed {removed} for {json.dumps(repository)}.")


def _tool_arguments(arguments: list[str]) -> list[str]:
    """The arguments for the tool, without the ``--`` that ends vkm's own."""
    return arguments[1:] if arguments and arguments[0] == "--" else arguments


def run(context: Context) -> int:
    args = context.args
    profile = context.profile
    arguments = _tool_arguments(args.agent_args)
    directory = INTEGRATIONS[args.agent].directory(arguments, _directory(args))
    checkout = find_checkout(directory)
    config = context.labels
    explicit = _label_values(context, args.label, "explicit")
    attribution = context.resolve(directory, checkout, explicit)
    context.notices()
    if attribution.missing:
        # A personal binding can only answer below an explicit "no value" and for labels that accept bindings.
        bindable = all(
            attribution.get(key).source != "explicit" and "local" in config.get(key).sources for key in attribution.missing
        )
        if not bindable or checkout is None or checkout.origin is None or not sys.stdin.isatty():
            raise missing_error(attribution, directory, checkout)
        answers = _ask(context, attribution.missing)
        RepositoryStore(context.store).bind(profile.gateway, checkout.origin, answers)
        notify(f"Saved {_assigned(answers)} as your personal binding for {json.dumps(checkout.origin)}.")
        attribution = context.resolve(directory, checkout, explicit)
        if attribution.missing:
            raise missing_error(attribution, directory, checkout)
    notify(f"Labels pinned for this process (profile {profile.name}):")
    for line in _describe_labels(config, attribution):
        notify(f"  {line}")
    return launch(args.agent, context.integration(context.token()), attribution, arguments, args.model)


# Tool setup and the Claude prompt guard


def serve_api(context: Context) -> None:
    args = context.args
    proxy = None
    directory = _directory(args)
    port = args.port
    if getattr(args, "proxy", False):
        # The labels given at start are checked now; each request may still override them.
        labels = _label_values(context, args.label, "explicit")
        proxy = Proxy(context.store, directory, proxy_key(context.store), profile=args.profile, labels=labels)
        port = PROXY_PORT if port is None else port
    elif getattr(args, "label", None):
        raise CredentialError("--label sets the proxy's labels; add --proxy.")
    port = 0 if port is None else port
    if not 0 <= port <= 65535:
        raise CredentialError("--port must be between 0 and 65535.")
    browser = None if args.command == "serve" else not args.no_browser
    serve(context.store, directory, port, notify, browser=browser, proxy=proxy)


def setup_tool(context: Context) -> None:
    args = context.args
    if args.remove:
        notes = context.remove(args.tool)
    else:
        notes = context.setup(args.tool, args.model, args.replace)
        context.notices()
    for note in notes:
        print(note)


def _launched(context: Context) -> Context:
    """The profile that 'run claude' started this session with, while the session uses its gateway; else the hook's."""
    name = os.environ.get(PROFILE_VARIABLE)
    if not name or name == context.args.profile:
        return context
    launched = Context(context.store, argparse.Namespace(**{**vars(context.args), "profile": name}))
    try:
        return launched if CLAUDE.uses_gateway(launched.integration(labels=False), os.environ) else context
    except CredentialError:  # For example, the profile was removed since.
        return context


def _block(reason: str) -> None:
    print(json.dumps({"decision": "block", "reason": reason}), flush=True)


def _guard_expired() -> None:
    """Block and leave at once: Claude Code lets a prompt through when its hook takes too long."""
    _block(
        f"vkm could not check the labels within {GUARD_SECONDS} seconds, so nothing was sent. Send the prompt again; "
        "if this repeats, run 'vkm repo show' to see what is slow."
    )
    os._exit(0)


def _claude_session(context: Context):
    """What a Claude Code hook works on: the session's profile, its starting directory, checkout and labels."""
    try:
        data = json.loads(sys.stdin.read(1_048_576) or "{}")
    except (ValueError, RecursionError):
        data = {}
    # Claude reads local settings for the directory it started in, which the payload's cwd leaves after a cd.
    cwd = os.environ.get("CLAUDE_PROJECT_DIR") or (data.get("cwd") if isinstance(data, dict) else None)
    context = _launched(context)
    directory = Path(cwd).resolve() if isinstance(cwd, str) and cwd else Path.cwd().resolve()
    checkout = find_checkout(directory)
    # A session that 'run claude --label' started passes with its own labels: the launch marker is explicit.
    return context, directory, checkout, context.resolve(directory, checkout, launch_labels(os.environ), "ignore")


def claude_prepare(context: Context) -> None:
    """SessionStart hook: write the folder's label headers before the first prompt, so it is not blocked once.

    Prints nothing, because Claude Code would show it to the model, and never fails: the guard checks every prompt.
    """
    try:
        context, directory, checkout, attribution = _claude_session(context)
        if CLAUDE.prepare(context.integration(), directory, checkout, attribution, os.environ):
            time.sleep(RELOAD_SECONDS)  # Claude Code holds the first prompt until this hook is done.
    except Exception:  # noqa: BLE001 - the guard reports it with the prompt.
        pass


def claude_guard(context: Context) -> None:
    """UserPromptSubmit hook: print a block decision unless the prompt will carry the right labels.

    Fails closed: any error, or taking too long, blocks the prompt with its message instead of letting it
    through without labels.
    """
    limit = threading.Timer(GUARD_SECONDS, _guard_expired)
    limit.daemon = True
    limit.start()
    try:
        context, directory, checkout, attribution = _claude_session(context)
        reason = CLAUDE.guard(context.integration(), directory, checkout, attribution, os.environ)
    except CredentialError as error:
        reason = f"vkm: {error}"
    except Exception:  # noqa: BLE001 - a crashing guard must not let the prompt through.
        reason = "vkm could not check the labels for this prompt; run 'vkm repo show'."
    limit.cancel()
    if reason is not None:
        _block(reason)


def _profile_option(command: argparse.ArgumentParser) -> None:
    command.add_argument("--profile", help="Authentication profile; otherwise the selected default.")


def _label_option(command: argparse.ArgumentParser, text: str) -> None:
    command.add_argument("--label", action="append", metavar="KEY=VALUE", help=text)


def _definition_options(command: argparse.ArgumentParser) -> None:
    """'profile add/update': the profile's own label definitions and output overrides (docs/labels.md)."""
    command.add_argument("--label", metavar="KEY", help="Define or replace one profile label, described by the next options.")
    command.add_argument("--required", action="store_true", help="Nothing is sent while the label has no value.")
    command.add_argument("--description", help="Shown by the picker and 'labels list'.")
    command.add_argument("--value", action="append", metavar="ID[=NAME]", help="A value the picker offers; repeat for more.")
    command.add_argument("--strict", action="store_true", help="Accept only the --value ids, from any source.")
    command.add_argument(
        "--source", action="append", choices=SOURCES, help="A source that may set the label; repeat (default: all).",
    )
    command.add_argument("--no-label", action="append", metavar="KEY", help="Remove a profile label.")
    command.add_argument(
        "--output", action="append", metavar="NAME=FORMAT",
        help="Override an output, e.g. 'tags=${customer}'; repeat for one NAME to give its whole list.",
    )
    command.add_argument("--output-off", action="append", metavar="NAME", help="Switch an output off.")
    command.add_argument("--output-default", action="append", metavar="NAME", help="Return an output to its default.")
    command.add_argument(
        "--definitions", metavar="JSON", help='Replace the profile\'s labels and outputs: {"labels": [...], "outputs": {...}}.',
    )


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="vkm",
        description="Sign in to an LLM gateway and launch agents with session-local labels for attribution.",
    )
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--home", type=Path, help="Nonsecret configuration directory.")
    commands = root.add_subparsers(dest="command", required=True)

    profile = commands.add_parser("profile", help="Manage gateway and sign-in profiles.")
    profile_actions = profile.add_subparsers(dest="action", required=True)
    add = profile_actions.add_parser("add", help="Add a profile: the gateway, its sign-in kind, label rules and labels.")
    add.add_argument("name")
    add.add_argument("--gateway", required=True, help="Trusted gateway public root URL, without an API path.")
    add.add_argument("--gateway-type", choices=sorted(GATEWAYS), default="litellm", help="Gateway kind (default: litellm).")
    add.add_argument("--auth", choices=sorted(AUTH), default="litellm-sso", help="Sign-in kind (default: litellm-sso).")
    add.add_argument("--team-id", help="litellm-sso: exact LiteLLM team ID chosen at browser consent, not its display name.")
    add.add_argument(
        "--host-profile",
        help="forwarded: the profile on your local machine whose sign-in VS Code relays (default: its selected profile).",
    )
    add.add_argument("--allow-insecure-localhost", action="store_true", help="Development only.")
    add.add_argument("--rules", help="Central label rules: an HTTPS URL or an absolute file path.")
    _definition_options(add)
    add.set_defaults(handler=profile_add)
    update = profile_actions.add_parser("update", help="Change a profile's label rules, labels or outputs.")
    update.add_argument("name")
    rules = update.add_mutually_exclusive_group()
    rules.add_argument("--rules", help="Central label rules: an HTTPS URL or an absolute file path.")
    rules.add_argument("--no-rules", action="store_true", help="Stop using central label rules.")
    _definition_options(update)
    update.set_defaults(handler=profile_update)
    profile_actions.add_parser("list", help="List the profiles; * marks the selected default.").set_defaults(
        handler=profile_list,
    )
    show = profile_actions.add_parser(
        "show", help="Show a profile, its own labels and its gateway endpoints per API, without credentials.",
    )
    show.add_argument("name", nargs="?", help="Profile name; otherwise the selected default.")
    show.add_argument("--json", action="store_true", help="Print one line of JSON for other tools.")
    show.set_defaults(handler=profile_show)
    use = profile_actions.add_parser("use", help="Select the default profile for later commands.")
    use.add_argument("name")
    use.set_defaults(handler=profile_use)
    remove = profile_actions.add_parser("remove", help="Sign out of a profile and delete it.")
    remove.add_argument("name")
    remove.set_defaults(handler=profile_remove)

    command = commands.add_parser("login", help="Sign in with the profile's sign-in kind, e.g. SSO in a browser.")
    _profile_option(command)
    command.add_argument("--no-browser", action="store_true", help="Print the sign-in URL instead of opening it.")
    command.add_argument("--timeout", type=int, default=180, help="Browser callback wait in seconds.")
    command.set_defaults(handler=login)
    command = commands.add_parser("token", help="Print a current access token for credential helpers.")
    _profile_option(command)
    command.add_argument("--json", action="store_true", help="Print the token with its expiry and nonsecret context.")
    command.add_argument(
        "--require-attribution-env", action="store_true",
        help=f"Refuse unless {ATTRIBUTION_VARIABLE} is set and the session's label headers are the current ones of the "
        "directory (for tools reading the label headers from the environment).",
    )
    command.add_argument(
        REQUIRE_GATEWAY, action="store_true",
        help="For Claude Code's key helper: refuse when this folder's Claude settings send requests elsewhere than to the gateway.",
    )
    command.set_defaults(handler=token)
    command = commands.add_parser("shell-init", help="Print a shell profile hook that sets the label headers per directory.")
    command.add_argument("shell", choices=SHELLS)
    command.add_argument(
        "--terminal", action="store_true",
        help="PowerShell only: print a terminal command line that loads the hook without a script file "
        "(for machines where the execution policy blocks profiles).",
    )
    _profile_option(command)
    command.set_defaults(handler=shell_init)
    for name, handler, text in (
        ("status", status, "Show the sign-in state without printing credentials."),
        ("logout", logout, "Revoke the sign-in where possible and delete the local credential."),
    ):
        command = commands.add_parser(name, help=text)
        _profile_option(command)
        command.set_defaults(handler=handler)

    models = commands.add_parser("models", help="Show the models the gateway offers you.")
    model_actions = models.add_subparsers(dest="action", required=True)
    command = model_actions.add_parser("list", help="The model aliases you can pass to --model, as the gateway lists them.")
    _profile_option(command)
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=models_list)

    labels = commands.add_parser("labels", help="Show the labels in effect and the values they offer.")
    label_actions = labels.add_subparsers(dest="action", required=True)
    command = label_actions.add_parser("list", help="The labels in effect (central and the profile's) and their origin.")
    _profile_option(command)
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=labels_list)
    command = label_actions.add_parser(
        "values", help="A label's values: its definition's, else the gateway's catalogue (not an authorization list).",
    )
    command.add_argument("key")
    _profile_option(command)
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=labels_values)

    repo = commands.add_parser("repo", help="Show and assign the labels of a repository or folder.")
    repo_actions = repo.add_subparsers(dest="action", required=True)
    for action, handler, text in (
        ("show", repo_show, "Show the labels for a directory and their sources; exit 1 while required ones are missing."),
        ("bind", repo_bind, "Assign labels: a personal binding, or with --shared a committed .vkm file."),
        ("list", repo_list, "List your personal bindings."),
        ("unbind", repo_unbind, "Remove your personal binding for a repository, or some of its labels."),
    ):
        command = repo_actions.add_parser(action, help=text)
        _profile_option(command)
        if action != "list":
            command.add_argument("--directory", type=Path, help="Repository or folder; otherwise the current directory.")
        if action == "show":
            _label_option(command, "A label value for this check only (KEY= for no value); repeat for more.")
            command.add_argument(
                "--launch", action="store_true",
                help="Also use the --label values of the 'vkm run' launch this process belongs to (for tool plugins).",
            )
            output = command.add_mutually_exclusive_group()
            output.add_argument("--json", action="store_true", help="Print one line of JSON including the request headers.")
            output.add_argument(
                "--env", choices=SHELLS,
                help="Print statements setting the label header variables (unsetting them while labels are missing).",
            )
        if action == "bind":
            _label_option(command, "A label value; repeat for more. Without it, choose the missing required labels.")
            command.add_argument(
                "--shared", action="store_true",
                help="Write .vkm at the checkout root (or the directory outside Git) to commit for your team.",
            )
            command.add_argument("--replace", action="store_true", help="Change values your binding, or with --shared the .vkm file, already has.")
        if action == "unbind":
            command.add_argument("--label", action="append", metavar="KEY", help="Remove only this label; repeat for more.")
        command.set_defaults(handler=handler)

    command = commands.add_parser("run", help="Launch an agent with the repository's labels.")
    _profile_option(command)
    _label_option(command, "A label value for this process only (KEY= for no value); the repository's stay unchanged.")
    command.add_argument("--model", help="Gateway model alias; required for OpenCode.")
    command.add_argument("agent", choices=sorted(INTEGRATIONS))
    command.add_argument("agent_args", nargs=argparse.REMAINDER)
    command.set_defaults(handler=run)

    command = commands.add_parser("serve", help="Serve the CLI's JSON documents to local apps on 127.0.0.1 until stopped.")
    command.add_argument(
        "--port", type=int, help=f"Port on 127.0.0.1 (default: a free one; with --proxy {PROXY_PORT}, so tools keep one address).",
    )
    command.add_argument("--directory", type=Path, help="Default folder for the labels; otherwise the current directory.")
    command.add_argument(
        "--proxy", action="store_true",
        help="Also forward model requests from tools that know nothing about vkm, adding the key and the labels.",
    )
    _profile_option(command)
    _label_option(command, "With --proxy: a label value for every request (KEY= for no value); requests may override it.")
    command.set_defaults(handler=serve_api)
    command = commands.add_parser("ui", help="Open the setup page in your browser; it runs on 127.0.0.1 until stopped.")
    command.add_argument("--port", type=int, help="Port on 127.0.0.1 (default: a free one).")
    command.add_argument("--directory", type=Path, help="Folder the page starts in; otherwise the current directory.")
    command.add_argument("--no-browser", action="store_true", help="Print the page's address instead of opening it.")
    command.set_defaults(handler=serve_api)

    command = commands.add_parser("setup", help="Configure a tool once to use this CLI for credentials and labels.")
    command.add_argument("tool", choices=sorted(INTEGRATIONS))
    _profile_option(command)
    command.add_argument("--model", help="Default model alias for the tool.")
    command.add_argument("--replace", action="store_true", help="Replace another tool's credential configuration.")
    command.add_argument("--remove", action="store_true", help="Remove what setup configured; keep everything else.")
    command.set_defaults(handler=setup_tool)

    claude = commands.add_parser("claude", help="Claude Code hooks installed by 'setup claude'.")
    actions = claude.add_subparsers(dest="action", required=True)
    command = actions.add_parser(
        "guard", help="UserPromptSubmit hook: assign the labels and block prompts that would be sent without them.",
    )
    _profile_option(command)
    command.set_defaults(handler=claude_guard)
    command = actions.add_parser(
        "prepare", help="SessionStart hook: assign the labels before the first prompt.",
    )
    _profile_option(command)
    command.set_defaults(handler=claude_prepare)

    codex = commands.add_parser("codex", help="Codex start used by the hook of 'shell-init'.")
    start = codex.add_subparsers(dest="action", required=True).add_parser(
        "start", help="Start Codex as you configured it, with the labels of the folder that -C or --cd names.",
    )
    _profile_option(start)
    start.add_argument("codex_args", nargs=argparse.REMAINDER)
    start.set_defaults(handler=codex_start)

    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        store = ProfileStore(args.home.expanduser().resolve() if args.home else default_home())
        return args.handler(Context(store, args)) or 0
    except CredentialError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130
