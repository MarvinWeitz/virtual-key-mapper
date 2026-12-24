// activate() with a stand-in `vscode` module: a remote window gets nothing before the user allows it.
import assert from "node:assert/strict";
import Module from "node:module";
import { test } from "node:test";

const TOKEN = '{"access_token":"t","expires_at":null,"profile":"work","user":null}';

/** The companion in a window connected to `authority`; `user` holds the clicks on "Allow" and the questions asked. */
function open(authority: string | undefined, stored: Record<string, unknown> = {}) {
  const user = { allow: false, questions: [] as string[], pick: (items: any[]): any[] | undefined => items };
  const commands: Record<string, (...args: any[]) => any> = {};
  const vscode = {
    env: { remoteName: authority?.split("+")[0] },
    ProgressLocation: {},
    window: {
      showWarningMessage: async (message: string) => (user.questions.push(message), user.allow ? "Allow" : undefined),
      showInformationMessage: async () => undefined,
      showQuickPick: async (items: any[]) => user.pick(items),
    },
    workspace: {
      workspaceFolders: authority ? [{ uri: { scheme: "vscode-remote", authority } }] : [],
      getConfiguration: () => ({
        get: (name: string, fallback: unknown) =>
          (name === "localCommand" ? [process.execPath, "-e", `console.log(${JSON.stringify(TOKEN)})`, "--"] : fallback),
        inspect: () => undefined,
      }),
    },
    commands: { registerCommand: (name: string, handler: (...args: any[]) => any) => ((commands[name] = handler), { dispose() {} }) },
  };
  const load = (Module as any)._load;
  (Module as any)._load = function (request: string, ...rest: unknown[]) {
    return request === "vscode" ? vscode : load.call(this, request, ...rest);
  };
  try {
    delete require.cache[require.resolve("../src/extension")];
    require("../src/extension").activate({
      subscriptions: [],
      globalState: { get: (key: string, fallback: unknown) => stored[key] ?? fallback, update: async (key: string, value: unknown) => void (stored[key] = value) },
    });
  } finally {
    (Module as any)._load = load;
  }
  return { user, commands, stored, request: () => commands["vkm.local.request"]({ operation: "token", profile: "" }) };
}

test("a remote window gets a key only after the user allows it, and is then remembered", async () => {
  const window = open("ssh-remote+build");
  const refused = await window.request();
  assert.deepEqual([refused.ok, refused.login, refused.result], [false, false, undefined]);
  assert.match(refused.error, /does not let SSH host build use its sign-in/);
  assert.equal((await window.request()).ok, false);
  assert.deepEqual(window.user.questions, ["Let SSH host build use the vkm sign-in of this computer?"]);

  const reloaded = open("ssh-remote+build", window.stored);
  reloaded.user.allow = true;
  assert.equal((await reloaded.request()).result.access_token, "t");
  const later = open("ssh-remote+build", window.stored);
  assert.equal((await later.request()).ok, true);
  assert.deepEqual(later.user.questions, []);

  later.user.pick = () => []; // The user unticks it.
  await later.commands["vkm.local.remotes"]();
  assert.equal((await later.request()).ok, false);
});

test("a refused window can be allowed in the list, and closing the list changes nothing", async () => {
  const window = open("wsl+Ubuntu");
  await window.request();
  window.user.pick = () => undefined;
  await window.commands["vkm.local.remotes"]();
  assert.equal((await window.request()).ok, false);
  window.user.pick = (items) => items;
  await window.commands["vkm.local.remotes"]();
  assert.equal((await window.request()).ok, true);
  assert.equal(window.user.questions.length, 1);
});

test("a local window is not asked about", async () => {
  const window = open(undefined);
  assert.equal((await window.request()).ok, true);
  assert.deepEqual(window.user.questions, []);
});
