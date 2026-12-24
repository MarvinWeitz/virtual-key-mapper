"""The setup page's save logic, run in Node.js without a browser; skipped where Node.js is missing."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from live import unavailable

PAGE = Path(__file__).resolve().parents[1] / "src" / "virtual_key_mapper" / "ui" / "app.js"
# Loads the page's script with a document that has nothing in it: without a key the page only shows a hint.
RUNNER = """
const vm = require("vm"), fs = require("fs");
const [page, name, values] = JSON.parse(fs.readFileSync(0, "utf8"));
const context = vm.createContext({
  document: { querySelector: () => ({}), querySelectorAll: () => [] }, location: { hash: "" }, URLSearchParams,
  sessionStorage: { getItem: () => null },
});
vm.runInContext(fs.readFileSync(page, "utf8"), context);
process.stdout.write(JSON.stringify(context[name](...values)));
"""


def field(name, value, original, personal=False):
    return {"name": name, "value": value, "dataset": {"original": original, "personal": str(personal).lower()}}


class PageTests(unittest.TestCase):
    def call(self, name, *values):
        node = shutil.which("node")
        if node is None:
            unavailable(self, "node", "Node.js is not installed")
        result = subprocess.run(
            [node, "-e", RUNNER], input=json.dumps([str(PAGE), name, values]), capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_untouched_values_are_read_back_as_they_were(self):
        values = [{"id": "acme", "name": "Acme, Inc."}, {"id": "a=b"}, {"id": "a", "name": "b"}, {"id": "k=v", "name": "x=y"}, {"id": "plain"}]
        text = "\n".join(value["id"] + (f"={value['name']}" if "name" in value else "") for value in values)
        self.assertEqual(self.call("readValues", text, values), values)

    def test_changed_and_new_values_are_read_from_their_lines(self):
        known = [{"id": "acme", "name": "Acme"}, {"id": "k=v", "name": "Old"}]
        self.assertEqual(
            self.call("readValues", " acme = Acme, Inc. \n\nk=v=New\nglobex\r\ninitech=\n", known),
            [{"id": "acme", "name": "Acme, Inc."}, {"id": "k=v", "name": "New"}, {"id": "globex"}, {"id": "initech"}],
        )

    def test_only_changed_values_are_saved(self):
        fields = [field("customer", "initech", "initech"), field("project", " shop ", ""), field("team", "", "web")]
        self.assertEqual(self.call("labelsToSave", fields, True, False), {"project": "shop", "team": ""})
        self.assertEqual(self.call("labelsToSave", fields, False, False), {"project": "shop"})

    def test_personal_values_are_shared_only_when_asked(self):
        fields = [field("customer", "acme", "acme", personal=True), field("project", "shop", "shop")]
        self.assertEqual(self.call("labelsToSave", fields, True, False), {})
        self.assertEqual(self.call("labelsToSave", fields, True, True), {"customer": "acme"})
        self.assertEqual(self.call("labelsToSave", fields, False, True), {})


if __name__ == "__main__":
    unittest.main()
