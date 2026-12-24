"""Everything that starts ``vkm token`` waits longer than the slowest renewal, and each layer longer than the one inside it."""

import re
import unittest
from pathlib import Path

from virtual_key_mapper.auth import forwarded
from virtual_key_mapper.auth.litellm_sso import LOCK_WAIT_SECONDS
from virtual_key_mapper.integrations.codex import TOKEN_TIMEOUT_MS
from virtual_key_mapper.transport import REQUEST_TIMEOUT_SECONDS

ROOT = Path(__file__).parents[1]


def extension_limit(path: str, pattern: str) -> float:
    return int(re.search(pattern, (ROOT / "vscode-extension" / path).read_text(encoding="utf-8"))[1]) / 1000


class TimeLimitTests(unittest.TestCase):
    def test_callers_outlast_the_slowest_renewal(self):
        renewal = LOCK_WAIT_SECONDS + 2 * REQUEST_TIMEOUT_SECONDS
        local = extension_limit("local/src/extension.ts", r"TIMEOUT_MS = (\d+);")
        extension = extension_limit("src/cli.ts", r"TIMEOUT_MS = (\d+);")
        relay = extension_limit("src/agent.ts", r"setTimeout\((\d+),")
        self.assertLess(renewal, local)
        self.assertLess(local, forwarded.TIMEOUT_SECONDS)
        for caller in (extension, relay, TOKEN_TIMEOUT_MS / 1000):
            self.assertLess(forwarded.TIMEOUT_SECONDS, caller)
