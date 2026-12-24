// The Virtual Key Mapper setup page: talks only to the vkm server that served it, with the key vkm ui opened it with.
"use strict";

const TOOL_NAMES = { claude: "Claude Code", codex: "Codex", opencode: "OpenCode" };
const SOURCES = {
  explicit: "this request", env: "environment variable", local: "your saved labels", file: ".vkm file", rules: "central rules",
};
const STATES = {
  ready: ["Signed in", "ok"],
  "logged-out": ["Not signed in", "warn"],
  expired: ["Sign-in expired, renews on use", "ok"],
  "re-login-required": ["Sign in again", "warn"],
};

const state = { token: null, profile: null, profiles: [], definitions: [], folder: null, models: null, signedOut: false };
const $ = (selector) => document.querySelector(selector);

function element(tag, properties = {}, children = []) {
  const node = document.createElement(tag);
  Object.assign(node, properties);
  for (const child of [].concat(children)) node.append(child);
  return node;
}

// Talking to the server

// The key from the address: the link that vkm ui opens has a code that is exchanged for it once.
async function readToken() {
  const given = new URLSearchParams(location.hash.slice(1));
  const code = given.get("code");
  let token = given.get("token");
  if (!code && !token) {
    try { return sessionStorage.getItem("vkm-token"); } catch (error) { return null; }
  }
  history.replaceState(null, "", location.pathname);  // Keep the key out of the address bar and bookmarks.
  if (code) token = (await api("/session", { method: "POST", body: { code }, profile: false })).token;
  try { sessionStorage.setItem("vkm-token", token); } catch (error) { /* Private windows may refuse. */ }
  return token;
}

async function api(path, { method = "GET", body, query = {}, profile = true } = {}) {
  const params = new URLSearchParams();
  if (profile && state.profile) params.set("profile", state.profile);
  for (const [name, value] of Object.entries(query)) {
    for (const item of [].concat(value)) if (item !== undefined && item !== null) params.append(name, item);
  }
  const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const search = params.toString();
  const response = await fetch(`/api${path}${search ? `?${search}` : ""}`, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data;
  try { data = await response.json(); } catch (error) { data = { error: `The server answered ${response.status}.` }; }
  for (const text of data.messages || []) show(text, "note");
  if (!response.ok) throw new Error(data.error || `The server answered ${response.status}.`);
  return data.result;
}

function show(text, kind = "") {
  const box = element("div", { className: `message ${kind}`.trim(), textContent: text });
  $("#messages").append(box);
  if (kind !== "error") setTimeout(() => box.remove(), 12000);
}

function clearMessages() { $("#messages").replaceChildren(); }

// Runs an action with its button disabled and shows a failure as a message.
async function busy(button, action) {
  clearMessages();
  if (button) button.disabled = true;
  try { return await action(); } catch (error) { show(error.message, "error"); } finally { if (button) button.disabled = false; }
}

// Sections

function selectTab(id) {
  for (const tab of document.querySelectorAll('[role="tab"]')) {
    const selected = tab.getAttribute("aria-controls") === id;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    $(`#${tab.getAttribute("aria-controls")}`).hidden = !selected;
  }
  if (id === "tools") loadTools();
  if (id === "repositories") loadRepositories();
}

async function loadProfiles() {
  const { default: active, profiles } = await api("/profiles", { profile: false });
  state.profiles = profiles;
  if (!profiles.some((profile) => profile.name === state.profile)) state.profile = active || profiles[0]?.name || null;
  const picker = $("#profile");
  picker.replaceChildren(...profiles.map((profile) => element("option", {
    value: profile.name, textContent: profile.name + (profile.name === active ? " (default)" : ""),
    selected: profile.name === state.profile,
  })));
  $(".profile-picker").hidden = profiles.length === 0;
  $(".tabs").hidden = profiles.length === 0;
  $("#add-profile").open = profiles.length === 0;
  $("#make-default").hidden = !state.profile || state.profile === active;
  if (profiles.length === 0) {
    $("#status-card").hidden = true;
    $("#edit-profile").hidden = true;
    return;
  }
  showSettings();
  await loadStatus();
}

// The selected profile's settings: what can change without a new sign-in.
function showSettings() {
  const profile = state.profiles.find((item) => item.name === state.profile);
  $("#edit-profile").hidden = !profile;
  if (!profile) return;
  const { type, ...settings } = profile.auth;
  $("#edit-gateway").textContent = `${profile.gateway.url} (${profile.gateway.type})`;
  $("#edit-auth").textContent = [type, ...Object.entries(settings).map(([name, value]) => `${name}: ${value}`)].join(", ");
  const form = $("#edit-form");
  form.elements.rules.value = profile.rules || "";
  $("#edit-rows").replaceChildren();
  for (const definition of profile.labels) addLabelRow($("#edit-rows"), definition);
}

async function saveProfile(event) {
  event.preventDefault();
  const form = event.target;
  const rules = form.elements.rules.value.trim();
  const body = { name: state.profile, rules: rules || null, definitions: { labels: readLabels($("#edit-rows")) } };
  await busy(form.querySelector('[type="submit"]'), async () => {
    await api("/profiles/update", { method: "POST", body, profile: false });
    show(`Saved profile ${state.profile}.`);
    state.definitions = [];
    await loadProfiles();
  });
}

async function removeProfile(event) {
  const name = state.profile;
  const question = `Delete profile ${name}? You are signed out of it, and tools set up with it no longer get keys. ` +
    "Your saved repository labels stay.";
  if (!window.confirm(question)) return;
  await busy(event.target, async () => {
    const result = await api("/profiles/remove", { method: "POST", body: { name }, profile: false });
    show(`Deleted profile ${name}.`);
    if (result.was_default && state.profiles.length > 1) show("Choose a default profile with \"Use as default\".", "note");
    state.profile = null;
    await loadProfiles();
  });
}

async function loadStatus() {
  const profile = state.profiles.find((item) => item.name === state.profile);
  $("#status-card").hidden = !profile;
  if (!profile) return;
  $("#status-gateway").textContent = profile.gateway.url;
  let status;
  try {
    status = await api("/status");
  } catch (error) {
    show(error.message, "error");
    status = { state: "unknown" };
  }
  const [text, kind] = STATES[status.state] || ["Unknown", "warn"];
  const pill = $("#status-state");
  pill.textContent = text;
  pill.className = `pill ${kind}`;
  $("#status-user").textContent = status.user_id || "–";
  const signedIn = status.state === "ready" || status.state === "expired";
  state.signedOut = status.state === "logged-out" || status.state === "re-login-required";
  $("#login").hidden = signedIn;
  $("#logout").hidden = !signedIn;
  state.models = null;
}

// The values of a label as text, one "id" or "id=name" per line; names may contain commas.
function valueLine(choice) { return choice.name ? `${choice.id}=${choice.name}` : choice.id; }

// Reads the text back. ``known`` are the values it was made from: an untouched line gives the same value again,
// also when an id contains "=".
function readValues(text, known) {
  const left = [...known];
  return text.split("\n").map((line) => line.trim()).filter(Boolean).map((line) => {
    const same = left.findIndex((choice) => valueLine(choice).trim() === line);
    if (same >= 0) return left.splice(same, 1)[0];
    const ids = known.map((choice) => choice.id).filter((id) => line.startsWith(`${id}=`));
    const end = ids.length ? Math.max(...ids.map((id) => id.length)) : line.indexOf("=");
    if (end < 0) return { id: line };
    const name = line.slice(end + 1).trim();
    return name ? { id: line.slice(0, end).trim(), name } : { id: line.slice(0, end).trim() };
  });
}

// One row per label definition; ``definition`` fills it, and settings the row cannot show (sources) are kept.
function addLabelRow(container, definition = null) {
  const row = $("#label-row").content.firstElementChild.cloneNode(true);
  const field = (name) => row.querySelector(`[name="${name}"]`);
  if (definition) {
    field("key").value = definition.key;
    field("description").value = definition.description || "";
    field("values").value = (definition.values || []).map(valueLine).join("\n");
    row.dataset.values = JSON.stringify(definition.values || []);
    field("required").checked = Boolean(definition.required);
    field("strict").checked = Boolean(definition.strict);
    if (definition.sources) row.dataset.sources = JSON.stringify(definition.sources);
  }
  row.querySelector(".remove").addEventListener("click", () => row.remove());
  container.append(row);
}

function readLabels(container) {
  return [...container.querySelectorAll(".label-row")].map((row) => {
    const field = (name) => row.querySelector(`[name="${name}"]`);
    const label = { key: field("key").value.trim() };
    const description = field("description").value.trim();
    if (description) label.description = description;
    const values = readValues(field("values").value, JSON.parse(row.dataset.values || "[]"));
    if (values.length) label.values = values;
    if (field("required").checked) label.required = true;
    if (field("strict").checked) label.strict = true;
    if (row.dataset.sources) label.sources = JSON.parse(row.dataset.sources);
    return label;
  });
}

async function addProfile(event) {
  event.preventDefault();
  const form = event.target;
  const data = new FormData(form);
  const labels = readLabels($("#label-rows"));
  const body = { name: data.get("name").trim(), gateway: data.get("gateway").trim().replace(/\/+$/, "") };
  for (const name of ["team_id", "rules"]) if (data.get(name).trim()) body[name] = data.get(name).trim();
  if (labels.length) body.definitions = { labels };
  await busy(form.querySelector('[type="submit"]'), async () => {
    const profile = await api("/profiles", { method: "POST", body, profile: false });
    if (state.profiles.length === 0) await api("/profiles/default", { method: "POST", body: { name: profile.name }, profile: false });
    state.profile = profile.name;
    form.reset();
    $("#label-rows").replaceChildren();
    show(`Added profile ${profile.name}. Sign in next.`);
    await loadProfiles();
  });
}

async function login(event) {
  await busy(event.target, async () => {
    $("#login-hint").hidden = false;
    try {
      const result = await api("/login", { method: "POST", body: {} });
      show(`Signed in as ${result.user}.`);
    } finally {
      $("#login-hint").hidden = true;
    }
    await loadStatus();
  });
}

async function logout(event) {
  await busy(event.target, async () => {
    await api("/logout", { method: "POST", body: {} });
    show("Signed out. Keys already issued expire on their own.");
    await loadStatus();
  });
}

async function makeDefault(event) {
  await busy(event.target, async () => {
    await api("/profiles/default", { method: "POST", body: { name: state.profile }, profile: false });
    await loadProfiles();
  });
}

// Tools

// The models to choose from, and what to tell the user when there are none; a failure is tried again next time.
async function models() {
  if (state.signedOut) return [[], "Sign in to choose a model; the gateway lists the models you may use.", "note"];
  if (state.models === null) {
    try { state.models = (await api("/models")).map((model) => model.id); } catch (error) {
      return [[], `The list of models could not be loaded: ${error.message}`, "error"];
    }
  }
  return [state.models, state.models.length ? null : "The gateway lists no models that you may use.", "note"];
}

async function loadTools() {
  await busy(null, async () => {
    const [tools, [available, problem, kind]] = await Promise.all([api("/tools", { profile: false }), models()]);
    $("#tool-list").replaceChildren(...tools.map((tool) => toolCard(tool, available)));
    if (problem) show(problem, kind);
  });
}

function toolCard(tool, available) {
  const model = element("select", {}, [
    element("option", { value: "", textContent: "The tool's default" }),
    ...available.map((id) => element("option", { value: id, textContent: id })),
  ]);
  const replace = element("input", { type: "checkbox" });
  const notes = element("ul", { className: "notes" });
  const connect = element("button", { className: "primary", textContent: "Connect" });
  const remove = element("button", { textContent: "Disconnect" });
  const report = (lines) => notes.replaceChildren(...lines.map((line) => element("li", { textContent: line })));
  connect.addEventListener("click", () => busy(connect, async () => {
    const body = { replace: replace.checked };
    if (model.value) body.model = model.value;
    report((await api(`/setup/${tool}`, { method: "POST", body })).notes);
  }));
  remove.addEventListener("click", () => busy(remove, async () => {
    report((await api(`/setup/${tool}/remove`, { method: "POST", body: {} })).notes);
  }));
  return element("div", { className: "panel" }, [
    element("h2", { textContent: TOOL_NAMES[tool] || tool }),
    element("label", { textContent: "Model" }, [model]),
    element("label", { className: "check" }, [replace, "Replace another credential setup"]),
    element("div", { className: "actions" }, [connect, remove]),
    notes,
  ]);
}

// Repositories

async function loadRepositories() {
  await busy(null, async () => {
    state.definitions = await api("/labels");
    await openFolder(state.folder);
    await loadBindings();
  });
}

async function openFolder(path) {
  const listing = await api("/folders", { query: { directory: path }, profile: false });
  state.folder = listing.path;
  state.listing = listing;
  $("#path").value = listing.path;
  $("#up").disabled = !listing.parent;
  $("#folders").replaceChildren(...listing.folders.map((folder) => {
    const button = element("button", { type: "button" }, [
      element("span", { textContent: folder.name }), element("span", { className: "tag", textContent: folder.git ? "Git" : "" }),
    ]);
    button.addEventListener("click", () => busy(null, () => openFolder(folder.path)));
    return element("li", {}, [button]);
  }));
  if (!listing.folders.length) $("#folders").append(element("li", { className: "hint", textContent: "No subfolders." }));
  await loadLabels();
}

async function loadLabels() {
  const document_ = await api("/repository", { query: { directory: state.folder } });
  $("#repository-name").textContent = document_.repository ? `Repository ${document_.repository}` : "Not a Git repository with an origin: only a .vkm file can label it.";
  const personal = document.querySelector('[name="kind"][value="personal"]');
  personal.disabled = !document_.repository;
  if (!document_.repository) document.querySelector('[name="kind"][value="shared"]').checked = true;
  $("#unbind").disabled = !document_.repository;
  const definitions = Object.fromEntries(state.definitions.map((definition) => [definition.key, definition]));
  $("#label-values").replaceChildren(...document_.labels.map((label) => labelRow(label, definitions[label.key] || {})));
  if (!document_.labels.length) {
    $("#label-values").append(element("tr", {}, [element("td", { colSpan: 3, className: "hint", textContent: "No labels are defined for this profile." })]));
  }
  showInclude();
  $("#repository-state").textContent = document_.complete
    ? "Requests from this folder carry these labels."
    : document_.message || "Requests from this folder are blocked until the required labels have values.";
}

function labelRow(label, definition) {
  let input;
  if (definition.values) {
    input = element("select", { name: label.key }, [
      element("option", { value: "", textContent: "No value" }),
      ...definition.values.map((choice) => element("option", {
        value: choice.id, textContent: choice.name ? `${choice.name} (${choice.id})` : choice.id, selected: choice.id === label.value,
      })),
    ]);
    // Without its own entry the current value would show, and be saved, as "No value".
    if (label.value && !definition.values.some((choice) => choice.id === label.value)) {
      input.append(element("option", { value: label.value, textContent: `${label.value} (not in the list)`, selected: true }));
    }
  } else {
    input = element("input", { name: label.key, value: label.value || "", placeholder: label.description || "No value" });
  }
  input.dataset.original = label.value || "";
  // A value saved only for the user, which a .vkm file may set too.
  input.dataset.personal = String(label.source === "local" && (!definition.sources || definition.sources.includes("file")));
  input.setAttribute("aria-label", label.key);
  const name = element("td", {}, [element("span", { textContent: label.key })]);
  if (label.required) name.append(element("span", { className: "required", textContent: "required" }));
  if (label.description) name.title = label.description;
  return element("tr", {}, [name, element("td", {}, [input]), element("td", { className: "tag", textContent: label.source ? SOURCES[label.source] || label.source : "–", title: label.detail || "" })]);
}

// The labels to save: the values the user changed and, if asked for, the personal ones for the team's .vkm file.
function labelsToSave(inputs, shared, include) {
  const labels = {};
  for (const { name, value: typed, dataset } of inputs) {
    const value = typed.trim();
    const changed = value !== dataset.original && (value || shared);
    if (changed || (shared && include && dataset.personal === "true")) labels[name] = value;
  }
  return labels;
}

const labelInputs = () => [...document.querySelectorAll("#label-values [name]")];

// Offers to share the personal values only where that does something.
function showInclude() {
  const form = $("#labels-form");
  const offered = form.elements.kind.value === "shared" && labelInputs().some((input) => input.dataset.personal === "true");
  $("#include").hidden = !offered;
  if (!offered) form.elements.include.checked = false;
}

async function saveLabels(event) {
  event.preventDefault();
  const form = event.target;
  const shared = form.elements.kind.value === "shared";
  const labels = labelsToSave(labelInputs(), shared, form.elements.include.checked);
  await busy(form.querySelector('[type="submit"]'), async () => {
    if (!Object.keys(labels).length) {
      throw new Error($("#include").hidden ? "Change a value first." : "Change a value first, or tick \"Include the values saved only for me\".");
    }
    const binding = await api("/repository/bind", {
      method: "POST", body: { directory: state.folder, labels, shared, replace: form.elements.replace.checked },
    });
    show(binding.shared ? `Wrote ${binding.target}. Commit it to share it with your team.` : `Saved the labels of ${binding.target} for you.`);
    await loadLabels();
    await loadBindings();
  });
}

async function unbind(event) {
  await busy(event.target, async () => {
    const result = await api("/repository/unbind", { method: "POST", body: { directory: state.folder } });
    show(`Removed your labels for ${result.repository}.`);
    await loadLabels();
    await loadBindings();
  });
}

async function loadBindings() {
  const bindings = await api("/repositories");
  $("#bindings").replaceChildren(...bindings.map((binding) => element("li", {}, [
    element("strong", { textContent: binding.repository }),
    element("div", { className: "tag", textContent: Object.entries(binding.labels).map(([key, value]) => `${key} = ${value}`).join(", ") }),
  ])));
  if (!bindings.length) $("#bindings").append(element("li", { className: "hint", textContent: "None yet." }));
}

// Start

async function start() {
  try { state.token = await readToken(); } catch (error) { show(error.message, "error"); }
  if (!state.token) {
    $("#no-token").hidden = false;
    return;
  }
  for (const tab of document.querySelectorAll('[role="tab"]')) {
    tab.addEventListener("click", () => selectTab(tab.getAttribute("aria-controls")));
    tab.addEventListener("keydown", (event) => {
      const tabs = [...document.querySelectorAll('[role="tab"]')];
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      const next = tabs[(tabs.indexOf(tab) + step + tabs.length) % tabs.length];
      next.focus();
      selectTab(next.getAttribute("aria-controls"));
    });
  }
  $("#profile").addEventListener("change", (event) => busy(null, async () => {
    state.profile = event.target.value;
    await loadProfiles();
    const open = document.querySelector('[role="tab"][aria-selected="true"]').getAttribute("aria-controls");
    if (open !== "account") selectTab(open);
  }));
  $("#add-label").addEventListener("click", () => addLabelRow($("#label-rows")));
  $("#profile-form").addEventListener("submit", addProfile);
  $("#edit-add-label").addEventListener("click", () => addLabelRow($("#edit-rows")));
  $("#edit-form").addEventListener("submit", saveProfile);
  $("#remove-profile").addEventListener("click", removeProfile);
  $("#login").addEventListener("click", login);
  $("#logout").addEventListener("click", logout);
  $("#make-default").addEventListener("click", makeDefault);
  $("#path-form").addEventListener("submit", (event) => { event.preventDefault(); busy(null, () => openFolder($("#path").value)); });
  $("#up").addEventListener("click", () => busy(null, () => openFolder(state.listing.parent)));
  $("#home").addEventListener("click", () => busy(null, () => openFolder(state.listing.home)));
  $("#labels-form").addEventListener("submit", saveLabels);
  for (const kind of document.querySelectorAll('#labels-form [name="kind"]')) kind.addEventListener("change", showInclude);
  $("#unbind").addEventListener("click", unbind);
  selectTab("account");
  busy(null, loadProfiles);
}

start();
