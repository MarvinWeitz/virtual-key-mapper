# Changelog

What changed in each release of Virtual Key Mapper (the `virtual-key-mapper` package and
the two VS Code extensions), newest first. Add your change under "Unreleased" in the same
pull request. To release, raise the version and rename "Unreleased" to that version and
the date.

## Unreleased

- New agent skill `vkm-setup`: a coding agent can now set up vkm for you. It checks the
  installation, adds your gateway profile, has you sign in, connects Claude Code, Codex, OpenCode
  or other tools through the local proxy, and assigns a repository's labels. Install it as the
  plugin `virtual-key-mapper` from the cbs agentic marketplace, or with
  `npx skills add cbs-consulting/virtual-key-mapper`.
- `vkm profile remove NAME` signs out of a profile and deletes it. The setup page can delete a
  profile too, and edit its labels (description, values to choose from, required) and its label
  rules under "Profile settings".
- `vkm serve --proxy` lets tools that know nothing about vkm use the gateway: point their base URL
  at `http://127.0.0.1:47474/openai-chat` (or `openai-responses`, `anthropic-messages`) with the
  key from `proxy.key`. Each request gets a fresh gateway key and the labels of the request, the
  `--label` values or the folder; it is refused while a required label has no value.
- `vkm ui` opens a setup page in your browser: add your gateway, sign in, connect Claude Code,
  Codex and OpenCode with a model from the list, and assign the labels of your repositories without
  the command line. It runs on your computer only, until you stop it.
- `vkm serve` gives local apps and scripts the same information as the commands over HTTP on
  `127.0.0.1`: a current token, a folder's labels and request headers, the labels and their
  values, the models and the sign-in state. Each start makes a new token that only you can read.
- `vkm serve` also makes changes: add and select profiles, sign in and out, set up and remove
  tools, and assign or remove a repository's labels, with the same checks as the commands.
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
