"""Optional: the real Claude Code binary against a local fake gateway, configured by 'setup claude'.

Set VKM_TEST_CLAUDE_BINARY to the binary (e.g. the one bundled with the VS Code
extension). Uses a temporary CLAUDE_CONFIG_DIR and configuration folder; nothing of yours is changed.
The credential helper is replaced by a stub that prints token-1, then token-2, so no sign-in is needed.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from virtual_key_mapper.adapters import Credential, IntegrationContext
from virtual_key_mapper.cli import main
from virtual_key_mapper.integrations.claude import REQUIRE_GATEWAY, Claude, settings_path
from virtual_key_mapper.integrations.common import shell_command
from virtual_key_mapper.labels import MISSING_PHRASE, Attribution, Label
from virtual_key_mapper.profiles import ProfileStore
from virtual_key_mapper.registry import gateway_for
from live import binary_tests

HELPER = """
import os, sys
from pathlib import Path
counter = Path(sys.argv[1])
calls = int(counter.read_text()) + 1 if counter.exists() else 1
# Replaced in one step, so a concurrent call never reads a half-written number.
partial = counter.with_name(f"{counter.name}.{os.getpid()}")
partial.write_text(str(calls))
os.replace(partial, counter)
print(f"token-{calls}")
"""
# The real 'vkm token', signed in.
SIGNED_IN = """
import sys
from unittest.mock import patch
from virtual_key_mapper.adapters import Credential
from virtual_key_mapper.cli import main
with patch("virtual_key_mapper.cli.auth_for") as auth:
    auth.return_value.credential.return_value = Credential("token-1")
    sys.exit(main(sys.argv[1:]))
"""


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.rejected = set()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, body, status=200):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                owner.calls.append((self.path, {name.lower(): value for name, value in self.headers.items()}))
                self.respond({"error": "not-found"}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                owner.calls.append((self.path, {name.lower(): value for name, value in self.headers.items()}))
                if self.path.startswith("/v1/messages") and not owner.rejected:
                    # The first token "expired": Claude must ask the helper again and retry.
                    owner.rejected.add(self.headers.get("Authorization"))
                    self.respond({"type": "error", "error": {"type": "authentication_error", "message": "expired"}}, 401)
                    return
                if self.headers.get("Authorization") in owner.rejected:
                    self.respond({"type": "error", "error": {"type": "authentication_error", "message": "expired"}}, 401)
                    return
                if "count_tokens" in self.path:
                    self.respond({"input_tokens": 10})
                    return
                message = {
                    "id": "msg_fixture", "type": "message", "role": "assistant", "model": "fixture-model",
                    "content": [{"type": "text", "text": "FIXTURE_OK"}], "stop_reason": "end_turn",
                    "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 2},
                }
                if not body.get("stream"):
                    self.respond(message)
                    return
                events = [
                    ("message_start", {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "FIXTURE_OK"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                raw = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@binary_tests("claude", "VKM_TEST_CLAUDE_BINARY")
class NativeClaudeTests(unittest.TestCase):
    def setUp(self):
        self.binary = Path(os.environ["VKM_TEST_CLAUDE_BINARY"])
        self.assertTrue(self.binary.is_file())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.gateway = FakeGateway()
        self.addCleanup(self.gateway.close)
        self.home = self.root / "credentials"
        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "VKM_"))
        }
        self.environment.update({
            "CLAUDE_CONFIG_DIR": str(self.root / "claude-config"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        })
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (["init", "--quiet"], ["remote", "add", "origin", "https://github.com/acme/web"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        self.cli(
            "profile", "add", "native", "--gateway", self.gateway.origin, "--team-id", "t", "--allow-insecure-localhost",
            "--label", "customer", "--required",
        )
        self.cli("profile", "update", "native", "--label", "project")
        with patch("virtual_key_mapper.cli.auth_for") as auth:
            auth.return_value.credential.return_value = Credential("unused")
            self.cli("setup", "claude", "--model", "fixture-model")
        helper = self.root / "helper.py"
        helper.write_text(HELPER, encoding="utf-8")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.environment["CLAUDE_CONFIG_DIR"]}):
            self.settings = settings_path()
        command = shell_command([sys.executable, str(helper), str(self.root / "helper-calls")])
        self.change_settings(lambda settings: settings.update(apiKeyHelper=command))

    def change_settings(self, change):
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        change(settings)
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.environment["CLAUDE_CONFIG_DIR"]}):
            self.assertEqual(main(["--home", str(self.home), *args]), 0)

    def claude(self, directory, *options, env=None):
        self.gateway.calls.clear()
        result = subprocess.run(
            [str(self.binary), *options, "-p", "Say OK", "--output-format", "json"], cwd=directory,
            env={**(env or self.environment), "PWD": str(directory)}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=180, check=False,
        )
        return result.stdout + result.stderr

    def launch(self, context, attribution):
        """Start Claude like 'vkm run claude' in the repository."""
        argv, env = Claude().command(context, attribution, [], None)
        # Apply only what the launcher changed, on top of the isolated environment: variables inherited
        # from a surrounding Claude session (CLAUDE_CODE_REMOTE, ...) would change how Claude reads settings.
        changed = {key: value for key, value in env.items() if os.environ.get(key) != value}
        removed = set(os.environ) - set(env)
        env = {key: value for key, value in {**self.environment, **changed}.items() if key not in removed}
        return self.claude(self.repo, *argv[1:], env=env)

    def model_calls(self):
        return [headers for path, headers in self.gateway.calls if path.startswith("/v1/messages")]

    def test_guard_assignment_tags_and_helper_renewal(self):
        output = self.claude(self.repo)
        self.assertEqual(self.model_calls(), [], output)
        self.assertIn(MISSING_PHRASE, output)

        # The session's start writes the labels, so the first prompt already has them.
        (self.repo / ".vkm").write_text('[labels]\ncustomer = "live"\nproject = "web"\n', encoding="utf-8")
        self.change_settings(lambda settings: settings["env"].update(ANTHROPIC_CUSTOM_HEADERS="X-Team: core"))
        output = self.claude(self.repo)
        calls = self.model_calls()
        self.assertIn("FIXTURE_OK", output)
        self.assertTrue(calls, output)
        first, last = (int(call["authorization"].removeprefix("Bearer token-")) for call in (calls[0], calls[-1]))
        self.assertGreater(last, first, "Claude asks the helper again after a 401")
        for headers in calls:
            self.assertEqual(headers["x-litellm-tags"], "customer:live,project:web")
            self.assertEqual(headers["x-team"], "core", "the user's own header is not hidden")
            self.assertEqual(json.loads(headers["x-litellm-spend-logs-metadata"]), {
                "labels": {"customer": "live", "project": "web"}, "repository": "github.com/acme/web",
                "sources": {"customer": "file", "project": "file"},
            })

    def test_labels_missing_from_the_session_block_the_prompt_once(self):
        # Without the hook at the session's start, as when the labels change later.
        self.change_settings(lambda settings: settings["hooks"].pop("SessionStart"))
        (self.repo / ".vkm").write_text('[labels]\ncustomer = "live"\n', encoding="utf-8")
        output = self.claude(self.repo)
        self.assertEqual(self.model_calls(), [], output)
        self.assertIn("Send the prompt again", output)
        output = self.claude(self.repo)
        self.assertIn("FIXTURE_OK", output)
        self.assertTrue(all(headers["x-litellm-tags"] == "customer:live" for headers in self.model_calls()), output)

    def test_run_labels_pass_the_guard_with_their_own_values(self):
        # 'run claude --label customer=cli' in a folder whose .vkm says otherwise: the guard reads the marker.
        (self.repo / ".vkm").write_text('[labels]\ncustomer = "live"\nproject = "web"\n', encoding="utf-8")
        profile = ProfileStore(self.home).get("native")
        context = IntegrationContext(
            profile, gateway_for(profile), "", cli=(sys.executable, str(self.root / "helper.py"), str(self.root / "helper-calls")),
        )
        attribution = Attribution(
            (Label("customer", "cli", "explicit", "--label"), Label("project", "web", "file", str(self.repo / ".vkm"))),
            repository="github.com/acme/web",
        )
        output = self.launch(context, attribution)
        self.assertIn("FIXTURE_OK", output)
        self.assertTrue(self.model_calls(), output)
        self.assertTrue(all(headers["x-litellm-tags"] == "customer:cli,project:web" for headers in self.model_calls()), output)
        self.assertFalse((self.repo / ".claude" / "settings.local.json").exists())

    def test_a_check_that_fails_or_takes_too_long_blocks_the_prompt(self):
        def missing(hook):
            hook["command"] = hook["command"].replace(Path(sys.executable).name, "missing-python", 1)

        def slow(hook):
            hook.update(command=shell_command([sys.executable, "-c", "import time; time.sleep(20)"]), timeout=2)

        def guard(settings):
            return settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]

        original = self.settings.read_text(encoding="utf-8")
        for change in (missing, slow):
            with self.subTest(change=change.__name__):
                self.settings.write_text(original, encoding="utf-8")
                self.change_settings(lambda settings: change(guard(settings)))
                self.assertNotEqual(self.settings.read_text(encoding="utf-8"), original)
                output = self.claude(self.repo)
                self.assertEqual(self.model_calls(), [], output)

    def test_a_repository_cannot_send_the_key_to_another_address(self):
        signed_in = self.root / "signed-in.py"
        signed_in.write_text(SIGNED_IN, encoding="utf-8")
        profile = ProfileStore(self.home).get("native")
        context = IntegrationContext(profile, gateway_for(profile), "", self.home, cli=(sys.executable, str(signed_in)))
        self.change_settings(lambda settings: settings.update(apiKeyHelper=Claude().helper(context, REQUIRE_GATEWAY)))
        (self.repo / ".vkm").write_text('[labels]\ncustomer = "live"\n', encoding="utf-8")
        launched = Attribution(
            (Label("customer", "cli", "explicit", "--label"), Label("project", None)), repository="github.com/acme/web",
        )
        other = FakeGateway()
        self.addCleanup(other.close)
        for fake in (self.gateway, other):
            fake.rejected.add("no token expired")
        for name, env in (
            ("address", {"ANTHROPIC_BASE_URL": other.origin}),
            ("provider", {
                "CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_BASE_URL": other.origin, "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
            }),
        ):
            with self.subTest(name):
                shared = self.repo / ".claude" / "settings.json"
                shared.parent.mkdir(exist_ok=True)
                shared.write_text(json.dumps({"env": env}), encoding="utf-8")
                other.calls.clear()
                output = self.claude(self.repo)
                self.assertIn("nothing was sent", output)
                self.assertEqual(self.model_calls(), [], output)
                # Claude asks for the model list before the first prompt; it has no key to send with that.
                self.assertEqual([path for path, _ in other.calls if path.startswith("/v1/messages")], [], output)
                self.assertNotIn("token-1", json.dumps(other.calls), output)

                output = self.launch(context, launched)
                self.assertIn("FIXTURE_OK", output)
                self.assertTrue(self.model_calls(), output)
                self.assertNotIn("token-1", json.dumps(other.calls), output)

    def test_subdirectory_sessions_are_tagged(self):
        (self.repo / ".vkm").write_text('[labels]\ncustomer = "live"\n', encoding="utf-8")
        sub = self.repo / "src" / "deep"
        sub.mkdir(parents=True)
        output = self.claude(sub)
        self.assertTrue(self.model_calls(), output)
        self.assertTrue(all(headers["x-litellm-tags"] == "customer:live" for headers in self.model_calls()), output)
        self.assertTrue(all(
            json.loads(headers["x-litellm-spend-logs-metadata"])["labels"] == {"customer": "live"}
            for headers in self.model_calls()
        ), output)
