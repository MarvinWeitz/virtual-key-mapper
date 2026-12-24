# Changelog

What changed in each release of Virtual Key Mapper (the `virtual-key-mapper` package and
the two VS Code extensions), newest first. Add your change under "Unreleased" in the same
pull request. To release, raise the version and rename "Unreleased" to that version and
the date.

## Unreleased

- A label can name the LiteLLM customer each request is charged to, for gateways that use
  LiteLLM's Customer Management. It is off by default and tags are sent as before; switch it on with
  `vkm profile update NAME --output 'customer=${customer}'` or in the central rules. Run
  `vkm setup codex` and `vkm setup opencode` again once so they can send it.
- Security, Windows: vkm no longer runs a `git.exe`, `ssh.exe` or tool that lies in the folder you
  are in. Windows looks there before `PATH`, so a repository with its own `git.exe` could have run
  it as soon as you entered the folder with the shell hook.
- Claude Code sends your first prompt in a new repository or worktree right away, also with
  `claude -p` in scripts: vkm now sets the labels when the session starts, which takes about 2 seconds
  longer that one time. Before, vkm blocked that prompt once and asked you to send it again; that
  still happens when the labels change during a session. Run `vkm setup claude` again to get this.
- Headers you set in `ANTHROPIC_CUSTOM_HEADERS` in your Claude Code user settings, or a repository in
  its own, are sent along with the labels again. The file vkm writes in each repository hid them, and
  so did `vkm run claude`.
- Claude Code no longer sends a prompt without its labels when vkm's label check is slow, crashes or
  cannot start (for example after the Python that vkm was installed with is gone): the prompt is
  blocked. Run `vkm setup claude` again to get this. A check that takes too long to be stopped by
  vkm itself needs Claude Code 2.1.295 or newer.
- A repository can no longer send your gateway key to another server. When a repository's Claude
  settings name another address or provider, vkm gives Claude Code no key there and blocks the
  prompt with a message that names the file. `vkm run claude` uses your gateway in such a repository.
  Run `vkm setup claude` again to get this too.
- Codex no longer keeps old labels: with the shell hook, each start of `codex` uses the folder's
  current labels, also right after `vkm repo bind` or a changed `.vkm` file. When the labels are not
  those of the folder Codex starts in, for example in a script that changes the folder, Codex gets no
  key instead of booking to the wrong customer; use `vkm run codex` in scripts. Open a new terminal
  after the update. A Codex that is already running keeps its labels until you start it again.
- `codex -C DIR` (with the shell hook) and `vkm run codex -- -C DIR` use the labels of `DIR`, not those
  of the folder you start Codex in.
- `vkm setup codex --replace` replaces another model provider in Codex's configuration; before, the
  option had no effect. `vkm setup codex --remove` puts the replaced one back.
- The shell hook no longer prints an error in every new terminal while you have no profile yet, and
  works as soon as you add one.
- In PowerShell, the hook's `codex` passes on piped input, as in `Get-Content prompt.txt | codex exec -`.
- The README says which Codex version vkm needs: 0.161 or newer.
- A central rules server that hangs no longer delays every prompt and folder change by 20 seconds:
  after a failed request vkm works with the last good copy of the rules for 5 minutes before it asks
  again. That copy is now also used when something other than a web server answers, such as a
  misconfigured proxy; this ended in a Python error before.
- New agent skill `vkm-setup`: a coding agent can now set up vkm for you. It checks the
  installation, adds your gateway profile, has you sign in, connects Claude Code, Codex, OpenCode
  or other tools through the local proxy, and assigns a repository's labels. Install it as the
  plugin `virtual-key-mapper` from the cbs agentic marketplace, or with
  `npx skills add cbs-consulting/virtual-key-mapper`.
- `vkm profile remove NAME` signs out of a profile and deletes it. The setup page can delete a
  profile too, and edit its labels (description, values to choose from, required) and its label
  rules under "Profile settings". Value names may contain commas ("Acme, Inc."), and saving labels
  never changes a value you did not touch.
  rules under "Profile settings".
- `vkm setup TOOL --remove` also works after the profile is deleted, and the README explains how to
  uninstall vkm.
- `vkm profile remove` also deletes a profile on a computer without a credential vault, and one that
  is invalid in `profiles.json`. An invalid profile no longer blocks the others: `vkm profile list`
  names it and says what is wrong.
- The path of a central rules file may contain spaces.
- When a file cannot be read or written, the message names that file instead of the configuration
  folder.
- `vkm serve --proxy` lets tools that know nothing about vkm use the gateway: point their base URL
  at `http://127.0.0.1:47474/openai-chat` (or `openai-responses`, `anthropic-messages`) with the
  key from `proxy.key`. Each request gets a fresh gateway key and the labels of the request, the
  `--label` values or the folder; it is refused while a required label has no value. Only model
  requests are forwarded, a changed default profile applies at once with its own key, and an answer
  that the gateway breaks off does not look finished.
  `--label` values or the folder; it is refused while a required label has no value.
- When you choose a label value in the terminal and the values are numbers, such as customer IDs, you
  type the value itself. Before, typing `1` could pick the first entry of the list instead of the
  value `1`.
- `vkm repo bind --shared` changes a value that the `.vkm` file already has only with `--replace`, as
  a personal binding does.
- `.vkm` files are readable for other accounts that use the same checkout, such as a dev container's.
- On macOS and Linux, another user's `.vkm` in a folder anyone can write to, such as `/tmp`, no longer
  labels your repositories.
- A label that LiteLLM would silently remove, such as one named `litellm`, is refused with a message.
- More than 16 labels in the central rules and your profile together no longer block every request:
  optional profile labels that do not fit are left out, with a notice.
- `vkm ui` opens a setup page in your browser: add your gateway, sign in, connect Claude Code,
  Codex and OpenCode with a model from the list, and assign the labels of your repositories without
  the command line. It runs on your computer only, until you stop it, and the link it opens works
  once, so other users of the computer cannot use it.
- `vkm serve` gives local apps and scripts the same information as the commands over HTTP on
  `127.0.0.1`: a current token, a folder's labels and request headers, the labels and their
  values, the models and the sign-in state. Each start makes a new token that only you can read.
- `vkm serve` also makes changes: add and select profiles, sign in and out, set up and remove
  tools, and assign or remove a repository's labels, with the same checks as the commands.
- Claude Code, Codex and OpenCode also get their key when vkm is installed with
  `pip install --user`. Run `vkm setup TOOL` once more to update an existing setup.
- Codex and the VS Code extensions wait for a slow key renewal instead of giving up after 30 or 60
  seconds. For Codex, run `vkm setup codex` once more.
- You no longer have to sign in again after the gateway answers a key renewal with an incomplete
  response. A sign-in that fails in the browser shows the gateway's reason.
- OpenCode shows a clear message when it cannot read vkm's answer, and vkm starts a little faster.
- `vkm models list [--json]` prints the model aliases the gateway offers you, the names to pass
  to `--model` (Codex cannot list them itself). `vkm setup opencode` uses the same list.
- Claude Code lists your gateway's models: `vkm setup claude` and `vkm run claude` turn on Claude
  Code's gateway model discovery, so `/model` in the CLI and the VS Code extension shows the models
  your key may use, as Copilot Chat does. `--model` is optional and only sets the starting model;
  `setup claude --remove` turns discovery off again unless you set it yourself.
- [docs/network.md](docs/network.md) lists what the CLI, the extensions and the tools connect to,
  for firewall, proxy and TLS inspection rules.
- Copilot Chat follows `vkm profile use` within 30 seconds, and the key, the gateway and the labels of
  a request always belong to the same profile. Before, the new profile's key went to the old gateway
  until a refresh.
- The local sign-in extension asks once before a dev container, SSH host or WSL distribution gets a
  gateway key. "Choose remote windows that may use this sign-in" shows and changes your answers.
- `vkm.profile` can no longer be set by a workspace, only in your user or remote settings, so a
  repository cannot send your prompts to another of your gateways.
- The VS Code extensions start `vkm` in your home folder, so a file in the repository can never run in
  its place.
- Copilot Chat reports an answer that breaks off instead of showing it as complete, passes on images
  in tool results (or tells the model they were left out while `vkm.imageInput` is off), and offers
  "Sign in" only when a sign-in helps.
- Dev containers and SSH hosts without `XDG_RUNTIME_DIR` get their sign-in also when another user has
  taken the relay's folder in `/tmp`.
- The Marketplace pages of both extensions show this changelog, and the link to the labels reference works.

## 0.1.2 - 2026-10-23

- The local sign-in extension `cbs-consulting.vkm-host` is now called "Virtual Key Mapper: host
  sign-in": the Marketplace still holds the old display name for the removed `vkm-local`. Messages
  that ask you to install it name its ID.

## 0.1.1 - 2026-10-23

- The local sign-in extension is now `cbs-consulting.vkm-host` (file `vkm-host.vsix`): the
  Marketplace no longer lists `cbs-consulting.vkm-local` and does not accept its name again.
  Uninstall `vkm-local` and install `vkm-host`; the settings (`vkm.localCommand`,
  `vkm.localProfiles`) stay the same.

## 0.1.0 - 2026-10-22

- First public version, under the name Virtual Key Mapper: the command is `vkm`, the
  package `virtual-key-mapper`, the repository file `.vkm` and the environment variables
  `VKM_*`. The VS Code extensions are `cbs-consulting.vkm` (Copilot Chat) and
  `cbs-consulting.vkm-local` (local sign-in for dev containers, SSH and WSL).
- Licensed under the Apache License 2.0.
- Published on PyPI (`virtual-key-mapper`) by a release workflow with one shared version; the
  VS Code extensions (`cbs-consulting.vkm`, `cbs-consulting.vkm-local`) are attached to each
  GitHub release and uploaded to the Visual Studio Marketplace by hand.
- Labels: requests carry key/value labels such as
  `customer = "acme"` and `project = "webshop"`, defined in the central rules document
  (version `"2.0"`) or the profile, with required labels, allowed values and per-label
  sources. Each label is resolved on its own from `--label KEY=VALUE`, `VKM_LABEL_<KEY>`,
  `vkm repo bind --label`, a `.vkm` `[labels]` table or a central rule. Gateway adapters
  declare outputs; LiteLLM sends `x-litellm-tags` (default `KEY:VALUE` per label,
  overridable with `${KEY}` formats) and spend-log metadata with all labels and their
  sources. New `vkm labels list|values`; `profile add/update --label/--output`;
  "Assign labels" and a status bar with all label values in VS Code. See
  [docs/labels.md](docs/labels.md).
