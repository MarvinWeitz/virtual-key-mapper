// Which remote windows may use this computer's sign-in: each one is asked about once. No vscode import, so it is testable.
// A dev container is defined by the repository that is opened, so opening one must not be enough to get a key.

/** `id` names the remote across windows and restarts; undefined when VS Code does not tell which one it is. */
export interface Remote {
  id: string | undefined;
  label: string;
}

const KINDS: Record<string, string> = {
  "dev-container": "dev container", "attached-container": "container", "ssh-remote": "SSH host", wsl: "WSL distribution",
};

/** The folder, host or container name inside a hex-encoded authority such as `dev-container+7b22...`, if it has one. */
function decoded(hex: string): string | undefined {
  const text = Buffer.from(hex, "hex").toString("utf8");
  if (/^([/\\]|[A-Za-z]:[/\\])/.test(text)) return text;
  try {
    const value = JSON.parse(text);
    return [value?.hostPath, value?.hostName, value?.containerName].find((name) => typeof name === "string");
  } catch {
    return undefined;
  }
}

/** A remote's id as the user knows it, e.g. "dev container /home/me/shop". */
export function describe(id: string): string {
  const [, kind, name] = /^([^+]*)\+?([^]*)$/.exec(id)!;
  const readable = name.replace(/^(?:[0-9a-f]{2})+(?=@|$)/i, (hex) => decoded(hex) ?? hex);
  return [KINDS[kind] ?? kind, readable].filter(Boolean).join(" ");
}

/** This window's remote, from its kind (`vscode.env.remoteName`) and the authorities of its remote folders. */
export function remoteOf(kind: string, authorities: readonly string[]): Remote {
  const [id, ...others] = new Set(authorities);
  if (id === undefined || others.length || id.split("+")[0] !== kind) return { id: undefined, label: `this ${KINDS[kind] ?? kind} window` };
  return { id, label: describe(id) };
}

/** The ids of the allowed remotes, kept on this computer. */
export interface Memory {
  get(): readonly string[];
  set(ids: string[]): PromiseLike<void>;
}

export class Consent {
  /** Open questions and this window's answers that are not remembered: every "no", and a "yes" for an unnamed remote. */
  private readonly answers = new Map<string, Promise<boolean>>();

  constructor(private readonly memory: Memory, private readonly ask: (remote: Remote) => PromiseLike<boolean>) {}

  /** Whether `remote` may use the sign-in; concurrent requests share one question. */
  allowed(remote: Remote): Promise<boolean> {
    if (remote.id !== undefined && this.memory.get().includes(remote.id)) return Promise.resolve(true);
    const key = remote.id ?? "";
    let answer = this.answers.get(key);
    if (!answer) {
      answer = this.question(remote, key);
      this.answers.set(key, answer);
      answer.catch(() => this.answers.delete(key));
    }
    return answer;
  }

  private async question(remote: Remote, key: string): Promise<boolean> {
    const yes = await this.ask(remote);
    if (yes && remote.id !== undefined) {
      await this.memory.set([...new Set([...this.memory.get(), remote.id])]);
      this.answers.delete(key); // From now on the memory decides, so the user can take it back.
    }
    return yes;
  }

  /** The user's new list of allowed remotes; everything else is asked about again. */
  async choose(ids: string[]): Promise<void> {
    this.answers.clear();
    await this.memory.set(ids);
  }
}
