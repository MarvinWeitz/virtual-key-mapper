// Runs on the local machine (extensionKind "ui"), also for dev container and SSH windows. Remote windows ask it
// for credentials through VS Code commands; it answers with the local CLI and its OS vault.
import { execFile } from "node:child_process";
import { homedir } from "node:os";
import * as vscode from "vscode";
import { Consent, describe, remoteOf, type Remote } from "./consent";
import { answer, RunError, type Run } from "./handler";

/**
 * The local CLI. `vkm.localCommand` is application-scoped, so it is read from the local user settings in
 * every window; the main extension's machine-scoped `vkm.command` is hidden in remote windows.
 */
function localCommand(): string[] {
  const settings = vscode.workspace.getConfiguration("vkm");
  const local = settings.get<string[]>("localCommand", []);
  if (Array.isArray(local) && local.length) return local;
  const command = settings.inspect<string[]>("command")?.globalValue;
  return Array.isArray(command) && command.length ? command : ["vkm"];
}

/** Longer than one renewal can take (docs/architecture.md, "Renewal"), shorter than the relay's client waits. */
const TIMEOUT_MS = 110000;

function runner(timeout = TIMEOUT_MS): Run {
  const command = localCommand();
  return (args) => new Promise((resolve, reject) => {
    // Started in the home folder, so that no folder a window was opened from can replace the CLI.
    execFile(command[0], [...command.slice(1), ...args], { cwd: homedir(), windowsHide: true, maxBuffer: 4 << 20, timeout }, (error, stdout, stderr) => {
      if (!error) return resolve(stdout);
      const notFound = (error as NodeJS.ErrnoException).code === "ENOENT";
      reject(new RunError(notFound
        ? `Cannot run ${command[0]} on this computer; set vkm.localCommand in your user settings.`
        : String(stderr || error.message).replace(/^Error: /, "").trim()));
    });
  });
}

/**
 * The local profiles remote windows may use; empty: the local default only. Application-scoped like localCommand, so
 * neither a workspace nor the remote side can change it (`vkm.profile` would be the remote window's value).
 */
function localProfiles(): string[] {
  const names = vscode.workspace.getConfiguration("vkm").get<string[]>("localProfiles", []);
  return Array.isArray(names) ? names.filter((name) => typeof name === "string" && name.trim()).map((name) => name.trim()) : [];
}

const ALLOWED_REMOTES = "vkm.allowedRemotes";

/** The remote this window is connected to; undefined in a local window. */
function currentRemote(): Remote | undefined {
  const kind = vscode.env.remoteName;
  if (!kind) return undefined;
  const folders = (vscode.workspace.workspaceFolders ?? []).filter((folder) => folder.uri.scheme === "vscode-remote");
  return remoteOf(kind, folders.map((folder) => folder.uri.authority));
}

async function askUser(remote: Remote): Promise<boolean> {
  const answer = await vscode.window.showWarningMessage(`Let ${remote.label} use the vkm sign-in of this computer?`, {
    modal: true,
    detail: "Programs and extensions there can then get short-lived gateway keys in your name. Allow it only if you trust what runs there."
      + (remote.id === undefined ? "" : " You are asked once."),
  }, "Allow");
  return answer === "Allow";
}

export function activate(context: vscode.ExtensionContext): void {
  const memory = {
    get: () => context.globalState.get<string[]>(ALLOWED_REMOTES, []),
    set: (ids: string[]) => context.globalState.update(ALLOWED_REMOTES, ids),
  };
  const consent = new Consent(memory, askUser);
  let lastPrompt = "";
  let lastProfile = ""; // The profile whose request needed a sign-in.
  context.subscriptions.push(
    vscode.commands.registerCommand("vkm.local.request", async (request: unknown) => {
      const remote = currentRemote();
      if (remote && !(await consent.allowed(remote))) {
        const error = `Your computer does not let ${remote.label} use its sign-in. To allow it, run "Virtual Key Mapper: Choose remote windows `
          + 'that may use this sign-in" and reload the window.';
        return { ok: false, error, login: false, profile: "" };
      }
      const result = await answer(request, runner(), localProfiles());
      if (!result.ok && result.login && result.error !== lastPrompt) {
        lastPrompt = result.error; // One prompt per distinct problem.
        lastProfile = result.profile;
        void vscode.window.showWarningMessage(`vkm: ${result.error}`, "Sign in").then((action) => {
          if (action === "Sign in") vscode.commands.executeCommand("vkm.local.signIn");
        });
      }
      return result;
    }),
    vscode.commands.registerCommand("vkm.local.signIn", () =>
      vscode.window.withProgress(
        { location: vscode.ProgressLocation.Notification, title: "vkm: complete the sign-in in your browser", cancellable: false },
        async () => {
          const name = lastProfile || localProfiles()[0] || "";
          try {
            const output = await runner(15 * 60000)(["login", ...(name ? ["--profile", name] : [])]);
            lastPrompt = "";
            void vscode.window.showInformationMessage(output.trim() || "Signed in.");
          } catch (error) {
            void vscode.window.showErrorMessage(`vkm: ${(error as Error).message}`);
          }
        },
      )),
    vscode.commands.registerCommand("vkm.local.remotes", async () => {
      const current = currentRemote();
      const allowed = memory.get();
      const ids = [...new Set([...(current?.id === undefined ? [] : [current.id]), ...allowed])];
      if (!ids.length) {
        await consent.choose([]); // A window VS Code cannot name is asked about again.
        void vscode.window.showInformationMessage("vkm: no remote window is allowed to use this sign-in. You are asked when one needs it.");
        return;
      }
      const picked = await vscode.window.showQuickPick(
        ids.map((id) => ({ label: describe(id), description: id === current?.id ? "this window" : "", picked: allowed.includes(id), id })),
        { canPickMany: true, title: "Remote windows that may use the vkm sign-in of this computer" },
      );
      if (picked) await consent.choose(picked.map((item) => item.id));
    }),
  );
}

export function deactivate(): void {}
