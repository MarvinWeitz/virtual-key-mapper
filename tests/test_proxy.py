import contextlib
import http.client
import io
import json
import os
import socket
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from isolation import isolate_tool_configuration
from virtual_key_mapper.adapters import Credential
from virtual_key_mapper.labels import LabelDefinition
from virtual_key_mapper.profiles import Profile, ProfileStore
from virtual_key_mapper.proxy import KEY_FILE, Proxy, proxy_key, request_labels
from virtual_key_mapper.resolve import load_config
from virtual_key_mapper.server import Api, Server
from virtual_key_mapper.service import Service

LABELS = (LabelDefinition("customer", required=True), LabelDefinition("project"))
KEY = "vkm-test-key"
TAGS = "x-litellm-tags"


class Gateway(BaseHTTPRequestHandler):
    """A fake gateway: records each request and streams three events, or answers 429 at .../limited.

    At .../broken and .../short the answer breaks off: in chunks without the last one, or before its length.
    """

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.requests.append((self.command, self.path, dict(self.headers), body))
        self.server.repeated.append(self.headers.get_all("anthropic-beta"))
        if self.path.endswith(("/broken", "/short")):
            self.send_response(200)
            self.send_header("Connection", "close")
            chunked = self.path.endswith("/broken")
            self.send_header(*(("Transfer-Encoding", "chunked") if chunked else ("Content-Length", "500")))
            self.end_headers()
            self.wfile.write(b"5\r\nhello\r\n" if chunked else b"hello")
            return
        if self.path.endswith("/limited"):
            payload = b'{"error": {"message": "slow down"}}'
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for index in range(3):
            event = f"data: {index}\n\n".encode()
            self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    do_GET = do_DELETE = do_POST


class ProxyTests(unittest.TestCase):
    def setUp(self):
        isolate_tool_configuration(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        self.gateway.requests, self.gateway.repeated = [], []
        threading.Thread(target=self.gateway.serve_forever, daemon=True).start()
        self.addCleanup(self.gateway.server_close)
        self.addCleanup(self.gateway.shutdown)
        self.store = ProfileStore(self.home)
        self.store.add(Profile(
            "consulting", f"http://127.0.0.1:{self.gateway.server_address[1]}", {"team_id": "t"}, allow_http=True,
            labels=LABELS,
        ))
        self.work = self.home / "work"
        self.work.mkdir()
        (self.work / ".vkm").write_text('[labels]\ncustomer = "acme"\n', encoding="utf-8")
        environment = {name: value for name, value in os.environ.items() if not name.startswith(("VKM_LABEL", "VKM_LAUNCH"))}
        environment.update({"NO_PROXY": "*", "no_proxy": "*"})
        for patcher in (
            patch("virtual_key_mapper.resolve.Path.home", return_value=self.home),
            patch("virtual_key_mapper.proxy.find_checkout", return_value=None),
            patch.dict(os.environ, environment, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.auth = MagicMock()
        self.auth.credential.return_value = Credential("gateway-secret", None, "dev@example.com")
        self.auth.status.return_value = {"state": "ready"}

        def services(store, profile, notify):
            return Service(store, profile, notify=notify, keyring=None, auth_factory=self.auth_for)

        self.proxy = Proxy(self.store, self.work, KEY, services=services)
        self.server = Server(Api(self.store, self.work, services), "api-token", 0, self.proxy)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def auth_for(self, profile, *_):
        return self.auth

    def add_second_gateway(self):
        """A second profile on its own gateway, with its own key."""
        gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        gateway.requests, gateway.repeated = [], []
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        self.store.add(Profile(
            "second", f"http://127.0.0.1:{gateway.server_address[1]}", {"team_id": "t"}, allow_http=True, labels=LABELS,
        ))
        auth = MagicMock()
        auth.credential.return_value = Credential("second-secret", None, "dev@example.com")
        self.auth_for = lambda profile, *_: auth if profile.name == "second" else self.auth
        return gateway

    def raw(self, request):
        """Send a request line as it is, and return the whole answer."""
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as connection:
            connection.sendall(request.encode())
            return b"".join(iter(lambda: connection.recv(65536), b""))

    def send(self, path, *, method="POST", body=b'{"model": "m"}', key=KEY, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        self.addCleanup(connection.close)
        sent = {"Content-Type": "application/json", **{name.replace("_", "-"): value for name, value in headers.items()}}
        if key is not None:
            sent["Authorization"] = f"Bearer {key}"
        connection.request(method, path, body=body if method == "POST" else None, headers=sent)
        response = connection.getresponse()
        return response.status, dict(response.headers), response.read()

    def test_forwards_with_the_gateways_url_a_fresh_key_and_the_folders_labels(self):
        status, headers, body = self.send(
            "/openai-chat/chat/completions?stream=true", x_api_key="client-key", X_Litellm_Tags="customer:spoofed",
            Anthropic_Version="2023-06-01",
        )
        self.assertEqual((status, headers["Content-Type"]), (200, "text/event-stream"))
        self.assertEqual(body, b"data: 0\n\ndata: 1\n\ndata: 2\n\n")
        method, path, sent, received = self.gateway.requests[0]
        self.assertEqual((method, path, received), ("POST", "/v1/chat/completions?stream=true", b'{"model": "m"}'))
        sent = {name.lower(): value for name, value in sent.items()}
        self.assertEqual(sent["authorization"], "Bearer gateway-secret")
        self.assertEqual(sent["x-api-key"], "gateway-secret")
        self.assertEqual(sent[TAGS], "customer:acme")
        self.assertEqual(sent["anthropic-version"], "2023-06-01")
        self.assertNotIn(KEY, json.dumps(sent))

    def test_each_wire_protocol_has_its_own_prefix(self):
        self.assertEqual(self.send("/anthropic-messages/v1/messages")[0], 200)
        self.assertEqual(self.send("/openai-responses/responses")[0], 200)
        self.assertEqual([path for _, path, _, _ in self.gateway.requests], ["/v1/messages", "/v1/responses"])

    def test_request_headers_choose_labels_and_folder(self):
        other = self.home / "other"
        other.mkdir()
        self.send("/openai-chat/chat/completions", X_Vkm_Label="customer=globex, project=shop")
        self.send("/openai-chat/chat/completions", X_Vkm_Directory=str(other), X_Vkm_Label="customer=initech")
        tags = [{name.lower(): value for name, value in sent.items()}[TAGS] for _, _, sent, _ in self.gateway.requests]
        self.assertEqual(tags, ["customer:globex,project:shop", "customer:initech"])
        for _, _, sent, _ in self.gateway.requests:
            self.assertFalse(any(name.lower().startswith("x-vkm-") for name in sent))

    def test_nothing_is_forwarded_while_a_required_label_has_no_value(self):
        status, _, body = self.send("/openai-chat/chat/completions", X_Vkm_Label="customer=")
        self.assertEqual(status, 400)
        self.assertTrue(json.loads(body)["error"]["message"].startswith("Required labels have no value:"))
        status, _, body = self.send("/openai-chat/chat/completions", X_Vkm_Directory=str(self.home / "missing"))
        self.assertEqual(status, 400)
        self.assertEqual(self.gateway.requests, [])

    def test_only_local_clients_with_the_key_are_forwarded(self):
        for kwargs, status in (
            ({"key": None}, 401),
            ({"key": "wrong"}, 401),
            ({"Origin": "https://attacker.example"}, 403),
            ({"Host": "attacker.example"}, 403),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.send("/openai-chat/chat/completions", **kwargs)[0], status)
        self.assertEqual(self.send("/openai-chat/chat/completions", key=None, x_api_key=KEY)[0], 200)
        self.assertEqual(len(self.gateway.requests), 1)

    def test_gateway_errors_are_passed_on_and_the_credential_is_reused(self):
        self.proxy.profile = None
        status, _, body = self.send("/openai-chat/embeddings/limited")
        self.assertEqual((status, json.loads(body)), (429, {"error": {"message": "slow down"}}))
        self.send("/openai-chat/chat/completions")
        self.assertEqual(self.auth.credential.call_count, 1)

    def test_a_key_is_never_reused_for_another_profile(self):
        second = self.add_second_gateway()
        for name in ("consulting", "second", "consulting"):
            self.store.select(name)
            self.assertEqual(self.send("/openai-chat/chat/completions")[0], 200)
        self.assertEqual([sent["authorization"] for sent in self.sent(self.gateway)], ["Bearer gateway-secret"] * 2)
        self.assertEqual([sent["authorization"] for sent in self.sent(second)], ["Bearer second-secret"])

    @staticmethod
    def sent(gateway):
        return [{name.lower(): value for name, value in headers.items()} for _, _, headers, _ in gateway.requests]

    def test_only_model_requests_are_forwarded(self):
        for method, path, status in (
            ("POST", "/anthropic-messages/key/generate", 404),
            ("POST", "/anthropic-messages/v1/messages/../../key/generate", 404),
            ("POST", "/openai-chat/../../key/generate", 404),
            ("POST", "/openai-chat/chat/completions/%2e%2e/%2E%2E/key/generate", 404),
            ("POST", "/openai-chat/responses/..%2f..%2fkey/generate", 404),
            ("POST", "/openai-chat/responses/%252e%252e/%25252e%25252e/key", 404),
            ("POST", "/openai-chat/responses/..%5c..%5ckey", 404),
            ("POST", "/openai-chat/responses//key", 404),
            ("POST", "/openai-chat/responsesx", 404),
            ("GET", "/openai-chat/model/info", 404),
            ("GET", "/openai-chat", 404),
            ("POST", "/openai-chat/models", 405),
            ("DELETE", "/openai-chat/models/m", 405),
            ("PUT", "/openai-chat/responses/r", 405),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.send(path, method=method)[0], status)
        self.assertEqual(self.gateway.requests, [])
        for method, path in (
            ("GET", "/openai-chat/models"), ("GET", "/openai-chat/models/openai%2Fgpt"), ("GET", "/anthropic-messages/v1/models"),
            ("POST", "/anthropic-messages/v1/messages/count_tokens"), ("POST", "/openai-chat/embeddings"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.send(path, method=method)[0], 200)

    def test_a_stored_response_can_be_deleted(self):
        self.assertEqual(self.send("/openai-responses/responses/r1", method="DELETE")[0], 200)
        self.assertEqual(self.gateway.requests[0][:2], ("DELETE", "/v1/responses/r1"))

    def test_a_header_sent_twice_keeps_both_values(self):
        answer = self.raw(
            f"POST /anthropic-messages/v1/messages HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\nx-api-key: {KEY}\r\n"
            "Content-Length: 0\r\nAnthropic-Beta: one\r\nanthropic-beta: two,three\r\n\r\n"
        )
        self.assertIn(b" 200 ", answer.splitlines()[0])
        self.assertEqual(", ".join(self.gateway.repeated[0]), "one, two,three")

    def test_a_request_line_with_a_full_address_works_for_this_server_only(self):
        for address, status in (
            (f"http://127.0.0.1:{self.server.port}", b"200"), ("http://attacker.example", b"403"), ("http://[", b"400"),
        ):
            with self.subTest(address=address):
                answer = self.raw(
                    f"POST {address}/openai-chat/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\n"
                    f"Authorization: Bearer {KEY}\r\nContent-Length: 0\r\n\r\n"
                )
                self.assertEqual(answer.split(b" ")[1], status)
        self.assertEqual([path for _, path, _, _ in self.gateway.requests], ["/v1/chat/completions"])

    def test_an_answer_that_breaks_off_does_not_look_complete(self):
        for path in ("broken", "short"):
            with self.subTest(path=path), contextlib.redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(http.client.IncompleteRead) as caught:
                    self.send(f"/openai-chat/chat/completions/{path}")
                self.assertEqual(caught.exception.partial, b"hello")
                self.assertIn("broke off", output.getvalue())

    def test_an_unexpected_error_names_its_place_but_not_its_text(self):
        with contextlib.redirect_stderr(io.StringIO()) as output:
            with patch.object(self.proxy, "prepare", side_effect=ValueError("Bearer gateway-secret")):
                self.assertEqual(self.send("/openai-chat/chat/completions?label=x")[0], 500)
        self.assertIn("POST /openai-chat/chat/completions failed unexpectedly: ValueError", output.getvalue())
        self.assertIn("proxy.py", output.getvalue())
        self.assertNotIn("gateway-secret", output.getvalue())

    def test_the_rules_are_reused_for_a_short_time_but_labels_and_profiles_are_not(self):
        with patch("virtual_key_mapper.service.load_config", wraps=load_config) as load:
            now = [1000.0]
            self.proxy.clock = lambda: now[0]
            self.send("/openai-chat/chat/completions")
            (self.work / ".vkm").write_text('[labels]\ncustomer = "globex"\n', encoding="utf-8")
            self.send("/openai-chat/chat/completions")
            self.assertEqual(load.call_count, 1)
            self.assertEqual([sent[TAGS] for sent in self.sent(self.gateway)], ["customer:acme", "customer:globex"])
            self.store.update("consulting", lambda profile: replace(profile, labels=(LabelDefinition("customer"),)))
            self.send("/openai-chat/chat/completions")
            self.assertEqual(load.call_count, 2)
            now[0] += 31
            self.send("/openai-chat/chat/completions")
            self.assertEqual(load.call_count, 3)

    def test_the_api_still_answers_next_to_the_proxy(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/status", headers={"Authorization": "Bearer api-token"})
        self.assertEqual(connection.getresponse().status, 200)

    def test_the_key_is_made_once_and_readable_only_by_the_user(self):
        key = proxy_key(self.store)
        self.assertTrue(key.startswith("vkm-"))
        self.assertEqual(proxy_key(self.store), key)
        if os.name != "nt":
            self.assertEqual((self.home / KEY_FILE).stat().st_mode & 0o777, 0o600)

    def test_label_headers_are_parsed_like_label_options(self):
        self.assertEqual(request_labels(["customer=acme, project=", "team=x"]), {"customer": "acme", "project": "", "team": "x"})
        for values in (["customer"], ["customer=a", "customer=b"]):
            with self.subTest(values=values), self.assertRaises(Exception):
                request_labels(values)


if __name__ == "__main__":
    unittest.main()
