import assert from "node:assert/strict";
import { test } from "node:test";
import { Consent, describe, remoteOf, type Remote } from "../src/consent";

const hex = (text: string) => Buffer.from(text).toString("hex");

/** A user who gives `answers` in turn; `asked` holds the remotes in question. */
function user(...answers: boolean[]) {
  const asked: string[] = [];
  let stored: readonly string[] = [];
  const memory = { get: () => stored, set: async (ids: string[]) => void (stored = ids) };
  const ask = async (remote: Remote) => {
    asked.push(remote.label);
    return answers.shift() ?? assert.fail("asked too often");
  };
  return { asked, memory, ask, consent: new Consent(memory, ask) };
}

test("remotes are named as the user knows them", () => {
  assert.equal(describe(`dev-container+${hex("/home/me/shop")}`), "dev container /home/me/shop");
  assert.equal(describe(`dev-container+${hex('{"hostPath":"C:\\\\work\\\\shop","localDocker":false}')}`), "dev container C:\\work\\shop");
  assert.equal(describe(`dev-container+${hex("/srv/shop")}@ssh-remote+build`), "dev container /srv/shop@ssh-remote+build");
  assert.equal(describe("ssh-remote+cafe"), "SSH host cafe", "a host name that looks like hex stays as it is");
  assert.equal(describe("wsl+Ubuntu"), "WSL distribution Ubuntu");
  assert.equal(describe("tunnel+box"), "tunnel box");
});

test("a window without remote folders, or with folders of another remote, has no id", () => {
  assert.equal(remoteOf("wsl", ["wsl+Ubuntu", "wsl+Ubuntu"]).id, "wsl+Ubuntu");
  assert.deepEqual(remoteOf("wsl", []), { id: undefined, label: "this WSL distribution window" });
  assert.equal(remoteOf("dev-container", ["ssh-remote+trusted"]).id, undefined);
  assert.equal(remoteOf("ssh-remote", ["ssh-remote+a", "ssh-remote+b"]).id, undefined);
});

test("each remote is asked about once, and 'Allow' is remembered for other windows", async () => {
  const { asked, memory, ask, consent } = user(true, false);
  const shop = remoteOf("ssh-remote", ["ssh-remote+shop"]);
  assert.deepEqual(await Promise.all([consent.allowed(shop), consent.allowed(shop)]), [true, true]);
  assert.equal(await new Consent(memory, ask).allowed(shop), true);
  assert.deepEqual(asked, ["SSH host shop"]);
  const other = remoteOf("ssh-remote", ["ssh-remote+other"]);
  assert.deepEqual([await consent.allowed(other), await consent.allowed(other)], [false, false]);
  assert.deepEqual(asked, ["SSH host shop", "SSH host other"]);
  assert.deepEqual(memory.get(), ["ssh-remote+shop"]);
});

test("the user can take an answer back", async () => {
  const { memory, consent } = user(true, false, true);
  const shop = remoteOf("ssh-remote", ["ssh-remote+shop"]);
  assert.equal(await consent.allowed(shop), true);
  await consent.choose([]);
  assert.equal(await consent.allowed(shop), false);
  await consent.choose([shop.id!]);
  assert.equal(await consent.allowed(shop), true, "allowed in the list, without a question");
  assert.deepEqual(memory.get(), [shop.id]);
});

test("a window VS Code cannot name is allowed only while it is open", async () => {
  const { memory, ask, consent } = user(true, false);
  const unnamed = remoteOf("dev-container", []);
  assert.deepEqual([await consent.allowed(unnamed), await consent.allowed(unnamed)], [true, true]);
  assert.deepEqual(memory.get(), []);
  assert.equal(await new Consent(memory, ask).allowed(unnamed), false);
});
