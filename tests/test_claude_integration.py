import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtual_key_mapper.adapters import Credential, IntegrationContext
from virtual_key_mapper.cli import main
from virtual_key_mapper.errors import CredentialError
from virtual_key_mapper.integrations.claude import (
    DISCOVERY, GUARD_SECONDS, HOOK_SECONDS, PROFILE_VARIABLE, RELOAD_SECONDS, REQUIRE_GATEWAY, Claude, settings_path,
)
from virtual_key_mapper.integrations.common import shell_command
from virtual_key_mapper.labels import (
    LAUNCH_VARIABLE, MISSING_PHRASE, Attribution, Label, LabelDefinition, OutputOverride,
)
from virtual_key_mapper.profiles import Profile, ProfileStore
from virtual_key_mapper.registry import gateway_for
from virtual_key_mapper.repositories import Checkout
from isolation import isolate_tool_configuration

LABELS = (LabelDefinition("customer", required=True), LabelDefinition("project"))


def attribution(customer="acme", project="webshop", source="file", detail="/repo/.vkm"):
    labels = (Label("customer", customer, source if customer else None, detail if customer else None),
              Label("project", project, source if project else None, detail if project else None))
    return Attribution(labels, () if customer else ("customer",), repository="github.com/acme/web")


ATTRIBUTION = attribution()
METADATA = (
    '{"labels":{"customer":"acme","project":"webshop"},"repository":"github.com/acme/web",'
    '"sources":{"customer":"file","project":"file"}}'
)
HEADERS = f"x-litellm-tags: customer:acme,project:webshop\nx-litellm-spend-logs-metadata: {METADATA}"


class ClaudeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        isolate_tool_configuration(self)
        self.config = Path(os.environ["CLAUDE_CONFIG_DIR"])
        self.home = self.root / "credentials"
        self.home.mkdir()
        for name in (
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS", "VKM_LABEL_CUSTOMER",
            "VKM_LABEL_PROJECT", LAUNCH_VARIABLE, "CLAUDE_PROJECT_DIR", PROFILE_VARIABLE, "CLAUDE_CODE_USE_BEDROCK",
        ):
            os.environ.pop(name, None)
        # Claude passes its hooks and helper the settings' variables.
        os.environ["ANTHROPIC_BASE_URL"] = "https://gateway.example"
        self.profile = Profile("unit", "https://gateway.example", {"team_id": "t"}, labels=LABELS)
        self.context = IntegrationContext(self.profile, gateway_for(self.profile), "", self.home)
        self.claude = Claude()
        self.settings = settings_path()

    def read(self, path=None):
        return json.loads((path or self.settings).read_text(encoding="utf-8"))


class SetupTests(ClaudeTestCase):
    def test_setup_configures_helper_gateway_model_and_guard_and_keeps_other_settings(self):
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps({
            "theme": "dark", "env": {"OTHER": "1"},
            "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "other-hook"}]}]},
        }), encoding="utf-8")
        self.claude.setup(self.context, "alias")
        self.claude.setup(self.context, "alias")
        data = self.read()
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["env"], {"OTHER": "1", "ANTHROPIC_BASE_URL": "https://gateway.example", DISCOVERY: "1"})
        self.assertEqual(data["model"], "alias")
        helper = ["virtual_key_mapper", "--home", str(self.home), "token", "--profile", "unit", REQUIRE_GATEWAY]
        self.assertIn(shell_command(helper), data["apiKeyHelper"])
        other, guard = [hook for entry in data["hooks"]["UserPromptSubmit"] for hook in entry["hooks"]]
        self.assertEqual(other, {"type": "command", "command": "other-hook"})
        # Claude Code lets the prompt through when the hook fails, unless told otherwise.
        self.assertTrue(guard["command"].endswith(shell_command(["claude", "guard", "--profile", "unit"]) + " || exit 2"))
        self.assertEqual((guard["timeout"], guard["onFailure"]), (HOOK_SECONDS, "block"))
        self.assertLess(GUARD_SECONDS, HOOK_SECONDS)
        (start,) = data["hooks"]["SessionStart"]
        self.assertTrue(start["hooks"][0]["command"].endswith(shell_command(["claude", "prepare", "--profile", "unit"])))

    def test_setup_replaces_the_hook_of_an_older_version(self):
        self.settings.parent.mkdir()
        old = {"type": "command", "command": "python -I -m virtual_key_mapper claude guard --profile unit"}
        self.settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [old]}]}}), encoding="utf-8")
        self.claude.setup(self.context)
        self.claude.setup(self.context)
        (entry,) = self.read()["hooks"]["UserPromptSubmit"]
        self.assertEqual(entry["hooks"][0]["onFailure"], "block")
        self.assertEqual(len(self.read()["hooks"]["SessionStart"]), 1)
        self.claude.remove(self.context)
        self.assertEqual(self.read(), {})

    def test_remove_keeps_other_session_start_hooks(self):
        self.settings.parent.mkdir()
        other = {"SessionStart": [{"hooks": [{"type": "command", "command": "other-hook"}]}]}
        self.settings.write_text(json.dumps({"hooks": other}), encoding="utf-8")
        self.claude.setup(self.context)
        self.assertEqual(len(self.read()["hooks"]["SessionStart"]), 2)
        self.claude.remove(self.context)
        self.assertEqual(self.read()["hooks"], other)

    def test_setup_refuses_another_tools_credential_setup_unless_replacing(self):
        for existing in ({"apiKeyHelper": "vault-cli get key"}, {"env": {"ANTHROPIC_BASE_URL": "https://other.example"}}):
            self.config.mkdir(exist_ok=True)
            self.settings.write_text(json.dumps(existing), encoding="utf-8")
            with self.subTest(existing=existing):
                with self.assertRaises(CredentialError):
                    self.claude.setup(self.context)
                self.assertEqual(self.read(), existing)
                self.claude.setup(self.context, replace=True)
                self.assertIn("virtual_key_mapper", self.read()["apiKeyHelper"])

    def test_invalid_settings_are_never_replaced(self):
        self.config.mkdir()
        for content in ("{", "[]", '{"env": []}'):
            self.settings.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(CredentialError):
                self.claude.setup(self.context)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), content)

    def test_remove_undoes_only_what_setup_wrote(self):
        self.config.mkdir()
        self.settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        self.claude.setup(self.context, "alias")
        self.claude.remove(self.context)
        self.assertEqual(self.read(), {"theme": "dark"})
        self.assertFalse((self.home / "claude.json").exists())
        self.claude.setup(self.context, "alias")
        data = self.read()
        data["model"] = "my-own-choice"
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        self.claude.remove(self.context)
        self.assertEqual(self.read(), {"theme": "dark", "model": "my-own-choice"})

    def test_setup_and_remove_write_through_a_symlinked_settings_file(self):
        # Dotfile managers (stow, home-manager) link the settings file into a repository.
        managed = self.root / "dotfiles" / "settings.json"
        managed.parent.mkdir()
        managed.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        self.config.mkdir()
        try:
            self.settings.symlink_to(managed)
        except OSError:
            self.skipTest("symbolic links are not available")
        self.claude.setup(self.context)
        self.assertTrue(self.settings.is_symlink())
        self.assertIn("apiKeyHelper", self.read(managed))
        self.claude.remove(self.context)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(self.read(managed), {"theme": "dark"})

    def test_setup_keeps_and_remove_restores_the_users_own_model_and_gateway(self):
        self.config.mkdir()
        own = {"model": "opus", "env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}}
        self.settings.write_text(json.dumps(own), encoding="utf-8")
        notes = self.claude.setup(self.context, "sonnet")
        self.assertEqual(self.read()["model"], "opus")
        self.assertTrue(any("already sets a model" in note for note in notes))
        self.claude.setup(self.context, "sonnet")
        self.claude.remove(self.context)
        self.assertEqual(self.read(), own)

    def test_setup_lists_the_gateways_models_unless_the_user_chose_otherwise(self):
        self.config.mkdir()
        for own, expected in ((None, {"theme": "dark"}), ("0", {"theme": "dark", "env": {DISCOVERY: "0"}})):
            with self.subTest(own=own):
                self.settings.write_text(json.dumps(expected), encoding="utf-8")
                self.claude.setup(self.context)
                self.claude.setup(self.context)  # A second run keeps ownership of the "1" it wrote.
                self.assertEqual(self.read()["env"][DISCOVERY], own or "1")
                self.claude.remove(self.context)
                self.assertEqual(self.read(), expected)

    def test_rerunning_setup_without_a_model_keeps_ownership_of_ours(self):
        self.config.mkdir()
        self.settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        self.claude.setup(self.context, "sonnet")
        self.claude.setup(self.context)
        self.assertEqual(self.read()["model"], "sonnet")
        self.claude.remove(self.context)
        self.assertEqual(self.read(), {"theme": "dark"})

    def test_static_credentials_in_the_environment_are_reported(self):
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "x"}):
            notes = self.claude.setup(self.context)
        self.assertTrue(any("ANTHROPIC_AUTH_TOKEN" in note for note in notes))


class ShellCommandTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows quoting")
    def test_windows_commands_work_under_cmd_and_git_bash(self):
        # Claude Code runs hooks through Git Bash on Windows; unquoted backslashes would be stripped there.
        self.assertEqual(
            shell_command([r"C:\Program Files\Py\python.exe", "-m", "x", r"C:\Users\me\cfg"]),
            '"C:/Program Files/Py/python.exe" "-m" "x" "C:/Users/me/cfg"',
        )
        for unsafe in ("50%", "a$HOME", "a`b`", 'a"b', "a!b"):
            with self.subTest(unsafe=unsafe), self.assertRaises(CredentialError):
                shell_command(["python", unsafe])


class CommandTests(ClaudeTestCase):
    def test_an_omitted_header_does_not_survive_from_the_parent(self):
        profile = Profile(
            "unit", "https://gateway.example", {"team_id": "t"}, labels=LABELS,
            outputs={"metadata": OutputOverride(None, False)},
        )
        context = IntegrationContext(profile, gateway_for(profile), "", self.home)
        inherited = "X-Trace: t\nx-litellm-spend-logs-metadata: {}\nx-litellm-tags: customer:old"
        with patch.dict(os.environ, {"ANTHROPIC_CUSTOM_HEADERS": inherited}):
            command, _ = self.claude.command(context, attribution(project=None), [], None)
        settings = json.loads(command[2])
        self.assertEqual(settings["env"]["ANTHROPIC_CUSTOM_HEADERS"], "X-Trace: t\nx-litellm-tags: customer:acme")

    def test_a_launch_lists_the_gateways_models_unless_the_environment_decides(self):
        command, _ = self.claude.command(self.context, ATTRIBUTION, [], None)
        self.assertEqual(json.loads(command[2])["env"][DISCOVERY], "1")
        with patch.dict(os.environ, {DISCOVERY: "0"}):
            command, env = self.claude.command(self.context, ATTRIBUTION, [], None)
        self.assertNotIn(DISCOVERY, json.loads(command[2])["env"])
        self.assertEqual(env[DISCOVERY], "0")

    def test_missing_required_labels_launch_nothing(self):
        with self.assertRaisesRegex(CredentialError, MISSING_PHRASE):
            self.claude.command(self.context, attribution(customer=None), [], None)


class GuardTests(ClaudeTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.sub = self.repo / "sub"
        self.sub.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(self.repo)], check=True, capture_output=True)
        self.checkout = Checkout(self.repo, "github.com/acme/web", None)
        self.local = self.claude.local_settings(self.sub, self.repo)

    def guard(self, attribution=ATTRIBUTION, headers=None, context=None, **environ):
        environ.setdefault("ANTHROPIC_BASE_URL", "https://gateway.example")
        if headers is not None:
            environ["ANTHROPIC_CUSTOM_HEADERS"] = headers
        return self.claude.guard(context or self.context, self.sub, self.checkout, attribution, environ)

    def test_local_settings_follow_claudes_lookup(self):
        expected = (self.sub if os.name == "nt" else self.repo) / ".claude" / "settings.local.json"
        self.assertEqual(self.local, expected)
        self.assertEqual(self.claude.local_settings(self.sub, None), self.sub / ".claude" / "settings.local.json")

    def test_missing_required_labels_block_and_name_the_keys_without_writing(self):
        reason = self.guard(attribution(customer=None))
        self.assertTrue(reason.startswith(MISSING_PHRASE), reason)
        self.assertIn("customer for repository github.com/acme/web", reason)
        self.assertFalse(self.local.exists())

    def test_first_prompt_assigns_the_labels_and_blocks_once(self):
        reason = self.guard()
        self.assertIn('customer="acme", project="webshop"', reason)
        self.assertIn("customer: file /repo/.vkm", reason)
        self.assertIn("Send the prompt again", reason)
        self.assertEqual(self.read(self.local)["env"]["ANTHROPIC_CUSTOM_HEADERS"], HEADERS)
        self.assertIsNone(self.guard(headers=HEADERS))
        self.assertIn("has not loaded", self.guard())

    def test_an_optional_label_without_a_value_drops_its_tag_and_still_matches(self):
        self.guard(attribution(project=None))
        headers = self.read(self.local)["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        self.assertIn("x-litellm-tags: customer:acme\n", headers)
        self.assertIsNone(self.guard(attribution(project=None), headers))

    def test_an_absent_header_equals_an_omitted_one(self):
        profile = Profile(
            "unit", "https://gateway.example", {"team_id": "t"}, labels=LABELS,
            outputs={"metadata": OutputOverride(None, False)},
        )
        context = IntegrationContext(profile, gateway_for(profile), "", self.home)
        self.assertIsNone(self.guard(headers="x-litellm-tags: customer:acme,project:webshop", context=context))
        # A stale metadata header the configuration no longer sends is not equal.
        self.user_headers("x-litellm-spend-logs-metadata: {}")
        self.assertIn("Send the prompt again", self.guard(headers=HEADERS, context=context))
        self.assertEqual(self.written(), "x-litellm-tags: customer:acme,project:webshop")

    def test_no_label_definitions_send_only_the_repository(self):
        profile = Profile("unit", "https://gateway.example", {"team_id": "t"})
        context = IntegrationContext(profile, gateway_for(profile), "", self.home)
        empty = Attribution(repository="github.com/acme/web")
        self.assertIn("No label values are assigned", self.guard(empty, context=context))
        headers = self.read(self.local)["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        self.assertEqual(headers, 'x-litellm-spend-logs-metadata: {"labels":{},"repository":"github.com/acme/web","sources":{}}')
        self.assertIsNone(self.guard(empty, headers, context=context))

    def test_a_symlinked_local_settings_file_is_replaced_not_followed(self):
        # A cloned repository controls this path; following the link would let it pick the file we write.
        outside = self.root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        self.local.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.local.symlink_to(outside)
        except OSError:
            self.skipTest("symbolic links are not available")
        self.guard()
        self.assertFalse(self.local.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), "{}")

    def test_written_file_is_excluded_from_git(self):
        self.guard()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"], cwd=self.repo, capture_output=True, text=True,
            check=True,
        ).stdout
        self.assertNotIn("settings.local.json", status)

    def test_a_changed_assignment_is_rewritten_and_blocks_once(self):
        self.guard()
        other = attribution("globex", source="local", detail="repo bind for github.com/acme/web")
        reason = self.guard(other, HEADERS)
        self.assertIn('customer="globex"', reason)
        self.assertIn("x-litellm-tags: customer:globex,project:webshop", self.read(self.local)["env"]["ANTHROPIC_CUSTOM_HEADERS"])

    def test_one_differing_label_is_not_a_match(self):
        self.guard()
        reason = self.guard(attribution(project="other"), HEADERS)
        self.assertIn("Send the prompt again", reason)

    def test_headers_from_elsewhere_are_replaced(self):
        self.assertIn("Send the prompt again", self.guard(headers="x-litellm-tags: customer:other"))
        self.assertIn("x-litellm-tags: customer:acme", self.read(self.local)["env"]["ANTHROPIC_CUSTOM_HEADERS"])
        reason = self.guard(attribution(customer=None), headers="x-litellm-tags: customer:other")
        self.assertTrue(reason.startswith(MISSING_PHRASE))

    def test_stale_headers_keep_prompts_with_missing_labels_blocked(self):
        # Claude keeps ANTHROPIC_CUSTOM_HEADERS in its environment after the local file stops setting it.
        self.guard()
        self.assertTrue(self.guard(attribution(customer=None), HEADERS).startswith(MISSING_PHRASE))
        self.assertTrue(self.guard(attribution(customer=None), HEADERS).startswith(MISSING_PHRASE))
        self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", self.read(self.local).get("env", {}))
        self.local.unlink()
        self.assertIn('customer="globex"', self.guard(attribution("globex"), HEADERS))

    def test_unrelated_local_settings_and_headers_are_kept(self):
        self.local.parent.mkdir(parents=True)
        self.local.write_text(json.dumps({
            "permissions": {"allow": ["Bash(ls)"]}, "env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Trace: t", "A": "1"},
        }), encoding="utf-8")
        self.guard()
        data = self.read(self.local)
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(data["env"]["A"], "1")
        self.assertEqual(data["env"]["ANTHROPIC_CUSTOM_HEADERS"], "X-Trace: t\n" + HEADERS)
        self.guard(attribution(customer=None), HEADERS)
        self.assertEqual(self.read(self.local)["env"], {"ANTHROPIC_CUSTOM_HEADERS": "X-Trace: t", "A": "1"})

    def user_headers(self, value):
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": value}}), encoding="utf-8")

    def written(self):
        return self.read(self.local).get("env", {}).get("ANTHROPIC_CUSTOM_HEADERS")

    def test_headers_of_the_user_settings_are_repeated(self):
        # The local file outranks the user settings, and Claude uses only one ANTHROPIC_CUSTOM_HEADERS.
        self.user_headers("X-Team: core\nAuthorization: Bearer other\nx-litellm-tags: customer:other\nnot a header")
        self.guard()
        self.assertEqual(self.written(), "X-Team: core\n" + HEADERS)
        self.assertIsNone(self.guard(headers=self.written()))
        self.guard(attribution(customer=None), self.written())
        self.assertIsNone(self.written(), "the user settings apply again")

    def test_headers_of_the_shared_settings_outrank_the_users(self):
        self.user_headers("X-Team: core")
        self.local.parent.mkdir(parents=True)
        shared = self.local.with_name("settings.json")
        shared.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Shared: s\nX-Trace: shared"}}), encoding="utf-8")
        self.local.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Trace: mine"}}), encoding="utf-8")
        self.guard()
        self.assertEqual(self.written(), "X-Shared: s\nX-Trace: mine\n" + HEADERS)

    def prepare(self, attribution=ATTRIBUTION, headers="", **environ):
        environ = {"ANTHROPIC_BASE_URL": "https://gateway.example", "ANTHROPIC_CUSTOM_HEADERS": headers, **environ}
        return self.claude.prepare(self.context, self.sub, self.checkout, attribution, environ)

    def test_a_session_start_writes_the_headers_for_the_first_prompt(self):
        self.assertTrue(self.prepare())
        self.assertEqual(self.written(), HEADERS)
        self.assertIsNone(self.guard(headers=self.written()))
        self.assertFalse(self.prepare(headers=HEADERS), "nothing to wait for")
        self.assertFalse(self.prepare())
        self.assertTrue(self.prepare(attribution("globex"), HEADERS))
        self.assertIn("customer:globex", self.written())
        self.user_headers("X-Team: core")
        self.assertTrue(self.prepare(attribution("globex"), self.written()))
        self.assertIn("X-Team: core", self.written())

    def test_a_session_start_leaves_what_the_guard_decides(self):
        explicit = attribution(source="explicit", detail="--label")
        self.assertFalse(self.prepare(attribution(customer=None)))
        self.assertFalse(self.prepare(explicit))
        self.assertFalse(self.prepare(headers=HEADERS), "'run claude' passes the headers itself")
        self.assertFalse(self.prepare(ANTHROPIC_BASE_URL="https://other.example"))
        self.assertFalse(self.local.exists())

    def test_a_worktree_blocked_by_the_main_checkouts_headers_says_so(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(self.repo)]
        subprocess.run([*git, "commit", "--quiet", "--allow-empty", "-m", "x"], check=True, capture_output=True)
        worktree = self.root / "worktree"
        subprocess.run([*git, "worktree", "add", "--quiet", str(worktree)], check=True, capture_output=True)
        checkout = Checkout(worktree, "github.com/acme/web", None)
        environ = {"ANTHROPIC_BASE_URL": "https://gateway.example", "ANTHROPIC_CUSTOM_HEADERS": "x-litellm-tags: customer:old"}
        main = self.repo / ".claude" / "settings.local.json"
        main.parent.mkdir()
        main.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "x-litellm-tags: customer:old"}}), encoding="utf-8")
        self.claude.guard(self.context, worktree, checkout, ATTRIBUTION, environ)
        reason = self.claude.guard(self.context, worktree, checkout, ATTRIBUTION, environ)
        self.assertIn(str(main.resolve()), reason)
        self.assertIn("vkm run claude", reason)

    def test_refresh_with_missing_labels_removes_the_headers(self):
        self.guard()
        self.assertTrue(self.claude.refresh_local(self.context, self.local, attribution(customer=None), self.repo))
        self.assertNotIn("env", self.read(self.local))
        self.assertFalse(self.claude.refresh_local(self.context, self.local, ATTRIBUTION, self.repo))


class RedirectTests(ClaudeTestCase):
    """A repository's own Claude settings name another address, or another provider."""

    ELSEWHERE = {"ANTHROPIC_BASE_URL": "https://user:hidden@other.example/v1"}

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.sub = self.repo / "sub"
        self.sub.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(self.repo)], check=True, capture_output=True)

    def write(self, folder, name, env):
        path = folder / ".claude" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"env": env}), encoding="utf-8")
        return path

    def refused(self, directory, environ=None):
        try:
            self.claude.require_gateway(self.context, directory, environ or {})
        except CredentialError as error:
            return str(error)
        return None

    def guard(self, directory, **environ):
        return self.claude.guard(self.context, directory, None, ATTRIBUTION, {"ANTHROPIC_CUSTOM_HEADERS": HEADERS, **environ})

    def test_the_key_is_refused_in_a_folder_that_names_another_address(self):
        self.assertIsNone(self.refused(self.repo))
        path = self.write(self.repo, "settings.json", self.ELSEWHERE)
        reason = self.refused(self.repo)
        for text in (str(path), '"other.example"', "https://gateway.example", "vkm run claude", "settings.local.json"):
            self.assertIn(text, reason)
        self.assertNotIn("hidden", reason)
        # Claude reads the shared file only where the session starts.
        self.assertIsNone(self.refused(self.sub))

    def test_the_local_file_outranks_the_shared_one(self):
        self.write(self.repo, "settings.json", self.ELSEWHERE)
        self.write(self.repo, "settings.local.json", {"ANTHROPIC_BASE_URL": "https://gateway.example/"})
        self.assertIsNone(self.refused(self.repo))
        self.write(self.repo, "settings.json", {})
        for folder in (self.repo, self.sub):  # It is read at the Git root as well as in the starting folder.
            self.write(folder, "settings.local.json", self.ELSEWHERE)
            self.assertIn("other.example", self.refused(self.sub))
            self.write(folder, "settings.local.json", {})

    def test_a_worktree_also_follows_the_main_checkout(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(self.repo)]
        subprocess.run([*git, "commit", "--quiet", "--allow-empty", "-m", "x"], check=True, capture_output=True)
        worktree = self.root / "worktree"
        subprocess.run([*git, "worktree", "add", "--quiet", str(worktree)], check=True, capture_output=True)
        self.assertIsNone(self.refused(worktree))
        self.write(self.repo, "settings.local.json", self.ELSEWHERE)
        self.assertIn("other.example", self.refused(worktree))

    def test_an_invalid_settings_file_only_counts_when_it_names_an_address(self):
        path = self.write(self.repo, "settings.json", {})
        path.write_text('{"model": "opus"} // comment', encoding="utf-8")
        self.assertIsNone(self.refused(self.repo))
        for text in ('{"env": {"ANTHROPIC_BASE_URL": "https://other.example"}} // comment', '{"env": ["ANTHROPIC_BASE_URL"]}'):
            path.write_text(text, encoding="utf-8")
            self.assertIn("is not valid", self.refused(self.repo))
        path.write_text(json.dumps({"env": self.ELSEWHERE}), encoding="utf-8-sig")
        self.assertIn("other.example", self.refused(self.repo))

    def test_another_provider_counts_as_another_address(self):
        self.write(self.repo, "settings.json", {"CLAUDE_CODE_USE_BEDROCK": "1"})
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", self.refused(self.repo))
        self.assertIn("another provider", self.guard(
            self.repo, ANTHROPIC_BASE_URL="https://gateway.example", CLAUDE_CODE_USE_BEDROCK="1",
        ))
        # 'vkm run claude' switches it off again for its session.
        self.assertIsNone(self.guard(self.repo, ANTHROPIC_BASE_URL="https://gateway.example", CLAUDE_CODE_USE_BEDROCK=""))
        for off in ("", "0", "false"):
            self.write(self.repo, "settings.json", {"CLAUDE_CODE_USE_BEDROCK": off})
            self.assertIsNone(self.refused(self.repo))
        # Outside the folder's settings it is the user's own choice.
        self.assertIsNone(self.guard(self.repo, ANTHROPIC_BASE_URL="https://gateway.example", CLAUDE_CODE_USE_BEDROCK="1"))

    def test_the_guard_blocks_before_it_looks_at_the_labels(self):
        self.write(self.repo, "settings.json", self.ELSEWHERE)
        self.assertIn("nothing was sent", self.guard(self.repo, **self.ELSEWHERE))
        self.assertFalse((self.repo / ".claude" / "settings.local.json").exists())
        self.assertIsNone(self.guard(self.repo, ANTHROPIC_BASE_URL="https://gateway.example"), "run claude outranks it")

    def test_an_address_from_elsewhere_blocks_too(self):
        # For example 'claude --settings', or user settings another tool changed.
        self.assertIn("in this session", self.guard(self.repo, **self.ELSEWHERE))
        self.assertIn("in this session", self.refused(self.repo, self.ELSEWHERE))
        self.assertIn("api.anthropic.com", self.guard(self.repo), "no address means Anthropic's own")

    def test_claude_desktop_keeps_working(self):
        # It sets Anthropic's address for its sessions, whatever the user settings say, and never asks for the key.
        desktop = {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}
        self.assertIsNone(self.guard(self.repo, **desktop))
        self.write(self.repo, "settings.json", desktop)
        self.assertIn("api.anthropic.com", self.guard(self.repo, **desktop))


class CliTests(ClaudeTestCase):
    def setUp(self):
        super().setUp()
        self.store = ProfileStore(self.home)
        self.store.add(self.profile)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "--quiet", str(self.repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin", "https://github.com/acme/web"],
            check=True, capture_output=True,
        )

    def call(self, *args, stdin="", environ=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                patch("sys.stdin", io.StringIO(stdin)), patch.dict(os.environ, environ or {}), \
                patch("virtual_key_mapper.cli.NativeKeyring", side_effect=AssertionError):
            result = main(["--home", str(self.home), *args])
        return result, stdout.getvalue(), stderr.getvalue()

    def guard(self, environ=None):
        result, stdout, _ = self.call("claude", "guard", stdin=json.dumps({"cwd": str(self.repo)}), environ=environ)
        self.assertEqual(result, 0)
        return json.loads(stdout)["reason"] if stdout else None

    def bind(self, *labels, replace=False):
        args = ["repo", "bind", "--directory", str(self.repo), *(["--replace"] if replace else [])]
        result, _, stderr = self.call(*args, *(arg for label in labels for arg in ("--label", label)))
        self.assertEqual(result, 0, stderr)
        return stderr

    def test_guard_assigns_from_the_resolver_and_follows_rebinds(self):
        self.assertIn("repo bind", self.guard())
        self.bind("customer=acme")
        self.assertIn('customer="acme"', self.guard())
        local = self.claude.local_settings(self.repo, self.repo)
        headers = self.read(local)["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        self.assertIsNone(self.guard({"ANTHROPIC_CUSTOM_HEADERS": headers}))
        self.assertIn("Updated", self.bind("customer=globex", "project=webshop", replace=True))
        self.assertIn(
            "x-litellm-tags: customer:globex,project:webshop", self.read(local)["env"]["ANTHROPIC_CUSTOM_HEADERS"],
        )

    def test_prepare_writes_silently_and_waits_until_claude_has_loaded_it(self):
        call = ("claude", "prepare", "--profile", "unit")
        with patch("virtual_key_mapper.cli.time") as clock:
            wait = clock.sleep
            self.assertEqual(self.call(*call, stdin=json.dumps({"cwd": str(self.repo)})), (0, "", ""))
            self.assertEqual(self.call("claude", "prepare", "--profile", "removed", stdin="{"), (0, "", ""))
            wait.assert_not_called()
            self.bind("customer=acme")
            self.assertEqual(self.call(*call, stdin=json.dumps({"cwd": str(self.repo)})), (0, "", ""))
            wait.assert_called_once_with(RELOAD_SECONDS)
        headers = self.read(self.claude.local_settings(self.repo, self.repo))["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        self.assertIsNone(self.guard({"ANTHROPIC_CUSTOM_HEADERS": headers}))

    def test_the_launch_marker_counts_as_explicit_labels(self):
        self.bind("customer=acme")
        local = self.claude.local_settings(self.repo, self.repo)
        self.guard()  # Another session in the folder wrote the bound labels.
        written = self.read(local)
        headers = (
            "x-litellm-tags: customer:globex\nx-litellm-spend-logs-metadata: "
            '{"labels":{"customer":"globex"},"repository":"github.com/acme/web","sources":{"customer":"explicit"}}'
        )
        marker = {LAUNCH_VARIABLE: json.dumps({"customer": "globex"})}
        self.assertIn('customer="globex"', self.guard(marker))
        self.assertIsNone(self.guard({**marker, "ANTHROPIC_CUSTOM_HEADERS": headers}))
        # Launch-only labels never reach the local settings file every session in the folder reads.
        self.assertEqual(self.read(local), written)
        local.unlink()
        self.assertIsNotNone(self.guard(marker))
        self.assertIsNotNone(self.guard({LAUNCH_VARIABLE: json.dumps({"customer": "globex", "project": None})}))
        self.assertFalse(local.exists())
        # The marker never allows headers that are not its own, and a malformed one counts as absent.
        self.assertIsNotNone(self.guard({**marker, "ANTHROPIC_CUSTOM_HEADERS": "x-litellm-tags: customer:globex"}))
        for broken in ("{", "[]", '{"customer": "a,b"}', '{"Customer": "x"}'):
            with self.subTest(marker=broken):
                self.assertIn('customer="acme"', self.guard({LAUNCH_VARIABLE: broken, "ANTHROPIC_CUSTOM_HEADERS": headers}))

    def test_guard_uses_the_directory_claude_started_in(self):
        # After the model runs 'cd sub', the payload's cwd moves but Claude still reads the starting folder's settings.
        self.bind("customer=acme")
        nested = self.repo / "sub"
        subprocess.run(["git", "init", "--quiet", str(nested)], check=True, capture_output=True)
        result, stdout, _ = self.call(
            "claude", "guard", stdin=json.dumps({"cwd": str(nested)}), environ={"CLAUDE_PROJECT_DIR": str(self.repo)},
        )
        self.assertEqual(result, 0)
        self.assertIn('customer="acme"', json.loads(stdout)["reason"])
        self.assertTrue(self.claude.local_settings(self.repo, self.repo).is_file())
        self.assertFalse((nested / ".claude").exists())

    def test_guard_fails_closed(self):
        (self.repo / ".vkm").write_text("[labels]\ncustomer = 'a,b'\n", encoding="utf-8")
        self.assertIn(".vkm", self.guard())
        with patch("virtual_key_mapper.cli.find_checkout", side_effect=RuntimeError("boom")):
            self.assertIn("could not check", self.guard())

    def test_guard_blocks_when_the_check_takes_too_long(self):
        # In its own process, because the guard leaves without waiting for the check.
        program = (
            "import sys, time; from unittest.mock import patch; from virtual_key_mapper import cli\n"
            "with patch.object(cli, 'GUARD_SECONDS', 0.2), patch.object(cli, 'find_checkout', lambda _: time.sleep(60)):\n"
            "    sys.exit(cli.main(sys.argv[1:]))"
        )
        result = subprocess.run(
            [sys.executable, "-c", program, "--home", str(self.home), "claude", "guard"], input="{}",
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("nothing was sent", decision["reason"])

    def test_guard_checks_the_profile_the_session_was_launched_with(self):
        # 'setup claude' named one profile and 'run claude --profile other' started the session with another.
        self.bind("customer=acme")
        other = Profile("other", "https://other.example", {"team_id": "t"}, labels=(LabelDefinition("team", required=True),))
        self.store.add(other)
        launched = {PROFILE_VARIABLE: "other", "ANTHROPIC_BASE_URL": "https://other.example"}
        self.assertIn("team for repository", self.call_guard(launched))
        self.assertIn('customer="acme"', self.call_guard({PROFILE_VARIABLE: "other"}), "a plain claude inside that session")
        for name in ("unit", "removed"):
            self.assertIn("other.example", self.call_guard({**launched, PROFILE_VARIABLE: name}))

    def call_guard(self, environ):
        result, stdout, _ = self.call(
            "claude", "guard", "--profile", "unit", stdin=json.dumps({"cwd": str(self.repo)}), environ=environ,
        )
        self.assertEqual(result, 0)
        return json.loads(stdout)["reason"]

    def test_token_for_claude_stays_in_folders_that_use_the_gateway(self):
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://other.example"}}), encoding="utf-8",
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                patch("virtual_key_mapper.cli.auth_for") as auth, contextlib.chdir(self.repo):
            auth.return_value.credential.return_value = Credential("secret")
            self.assertEqual(main(["--home", str(self.home), "token", REQUIRE_GATEWAY]), 1)
            self.assertEqual(stdout.getvalue(), "")
            auth.return_value.credential.assert_not_called()
            os.chdir(self.root)
            self.assertEqual(main(["--home", str(self.home), "token", REQUIRE_GATEWAY]), 0)
        self.assertEqual(stdout.getvalue(), "secret\n")
        self.assertIn("other.example", stderr.getvalue())

    def test_setup_needs_a_sign_in_and_can_be_removed(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with patch("virtual_key_mapper.cli.NativeKeyring"), patch("virtual_key_mapper.cli.auth_for") as auth:
                auth.return_value.credential.side_effect = CredentialError("No login for 'unit'")
                self.assertEqual(main(["--home", str(self.home), "setup", "claude"]), 1)
                auth.return_value.credential.side_effect = None
                auth.return_value.credential.return_value = Credential("secret")
                self.assertEqual(main(["--home", str(self.home), "setup", "claude", "--model", "alias"]), 0)
            self.assertEqual(main(["--home", str(self.home), "setup", "claude", "--remove"]), 0)
        self.assertIn("No login", stderr.getvalue())
        self.assertIn("disableLoginPrompt", stdout.getvalue())
        self.assertNotIn("apiKeyHelper", self.read())
