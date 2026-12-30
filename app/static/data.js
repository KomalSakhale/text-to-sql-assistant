// The side panel, and the windows for adding and viewing data.

import { byId, element, readableName, resultTable } from "/static/dom.js";

const UNREACHABLE = "I cannot reach the server. Check that it is running, then try again.";

let datasets = [];
let current = null;
let onChange = () => {};

export const currentDataset = () => current;

export async function startData(changed) {
  onChange = changed;
  await refresh(localStorage.getItem("dataset"));
}

// --- Talking to the server ---

async function send(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(UNREACHABLE);
  }
  if (response.status === 204) return null;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const known = typeof body.detail === "string";
    throw new Error(known ? body.detail : "Something in the form is missing or not valid.");
  }
  return body;
}

const asJson = (method, body) => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export async function refresh(wantedId = current?.id) {
  try {
    const reply = await send("/datasets");
    const own = reply.datasets.filter((dataset) => !dataset.built_in);
    // The demo data can be removed from the list, but it returns when there is nothing else.
    const hideDemo = own.length > 0 && localStorage.getItem("hide-demo") === "yes";
    datasets = hideDemo ? own : reply.datasets;
    byId("show-demo").hidden = !hideDemo;
    byId("add-data").disabled = !reply.can_import;
    byId("add-data").title = reply.can_import ? "" : "Importing is not set up. See the README.";
    select(datasets.find((dataset) => dataset.id === wantedId) ?? datasets[0]);
  } catch (error) {
    byId("current-name").textContent = "Your data is not available";
    byId("current-info").textContent = error.message;
    byId("view-data").disabled = true;
  }
}

// --- Side panel ---

const count = (number, word) => `${number.toLocaleString("en")} ${word}${number === 1 ? "" : "s"}`;

function describe({ tables }) {
  const rows = tables.reduce((sum, table) => sum + table.rows, 0);
  return `${count(tables.length, "table")}, ${count(rows, "row")}`;
}

function select(dataset) {
  const changed = dataset.id !== current?.id;
  current = dataset;
  localStorage.setItem("dataset", dataset.id);
  byId("current-name").textContent = dataset.name;
  byId("current-info").textContent = describe(dataset);
  byId("view-data").disabled = false;
  byId("datasets").replaceChildren(
    ...datasets.map((item) => {
      const button = element(
        "button",
        { type: "button" },
        element("strong", { text: item.name }),
        element("span", { text: item.source }),
        element("span", { text: describe(item) }),
      );
      button.setAttribute("aria-current", String(item.id === dataset.id));
      button.addEventListener("click", () => {
        select(item);
        showSidebar(false);
      });
      return element("li", {}, button, ...(datasets.length > 1 || !item.built_in ? [deleteButton(item)] : []));
    }),
  );
  if (changed) onChange(dataset);
}

function deleteButton(dataset) {
  const icon = element("img", { src: "/static/bin.svg", alt: "", width: 20, height: 20 });
  const button = element("button", { type: "button", className: "delete", title: "Delete" }, icon);
  button.setAttribute("aria-label", `Delete ${dataset.name}`);
  button.addEventListener("click", () => confirmDelete(dataset));
  return button;
}

function showSidebar(open) {
  document.body.classList.toggle("sidebar-open", open);
  byId("backdrop").hidden = !open;
  byId("open-sidebar").setAttribute("aria-expanded", String(open));
}

byId("open-sidebar").addEventListener("click", () => {
  showSidebar(true);
  byId("close-sidebar").focus();
});
for (const id of ["close-sidebar", "backdrop"]) {
  byId(id).addEventListener("click", () => {
    showSidebar(false);
    byId("open-sidebar").focus();
  });
}
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") showSidebar(false);
});

// --- Theme ---

function isDark() {
  const chosen = document.documentElement.dataset.theme;
  return chosen ? chosen === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
}

function labelTheme() {
  byId("theme").textContent = isDark() ? "Light theme" : "Dark theme";
}

byId("theme").addEventListener("click", () => {
  const theme = isDark() ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("theme", theme);
  labelTheme();
});
labelTheme();

// --- Windows ---

for (const dialog of document.querySelectorAll("dialog")) {
  for (const button of dialog.querySelectorAll("[data-close]")) {
    button.addEventListener("click", () => dialog.close());
  }
  // A click on the dialog element itself is a click outside its content.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
}

// --- Adding data ---

const addDialog = byId("add-dialog");
const filesForm = byId("files-form");
const databaseForm = byId("database-form");
let chosen = [];

byId("add-data").addEventListener("click", () => {
  showSidebar(false);
  setFiles([]);
  filesForm.reset();
  showProblem(filesForm, "");
  showProblem(databaseForm, "");
  addDialog.showModal();
});

function chooseSource(useFiles) {
  filesForm.hidden = !useFiles;
  databaseForm.hidden = useFiles;
  byId("choose-files").setAttribute("aria-pressed", String(useFiles));
  byId("choose-database").setAttribute("aria-pressed", String(!useFiles));
}
byId("choose-files").addEventListener("click", () => chooseSource(true));
byId("choose-database").addEventListener("click", () => chooseSource(false));

function showProblem(form, message) {
  const box = form.querySelector(".error");
  box.textContent = message;
  box.hidden = !message;
}

function setFiles(files) {
  chosen = [...files];
  byId("chosen").replaceChildren(
    ...chosen.map((file) => {
      const size = Math.max(1, Math.round(file.size / 1024)).toLocaleString("en");
      return element("li", { text: `${file.name} (${size} KB)` });
    }),
  );
  if (chosen.length) showProblem(filesForm, "");
}

const drop = byId("drop");
byId("files").addEventListener("change", (event) => setFiles(event.target.files));
for (const type of ["dragenter", "dragover"]) {
  drop.addEventListener(type, (event) => {
    event.preventDefault();
    drop.classList.add("over");
  });
}
drop.addEventListener("dragleave", () => drop.classList.remove("over"));
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.classList.remove("over");
  if (!filesForm.querySelector("[type=submit]").disabled) setFiles(event.dataTransfer.files);
});
// A file dropped beside the box would otherwise open in the browser and lose the page.
for (const type of ["dragover", "drop"]) {
  window.addEventListener(type, (event) => event.preventDefault());
}

async function runImport(form, path, options) {
  const button = form.querySelector("[type=submit]");
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Importing…";
  showProblem(form, "");
  try {
    const dataset = await send(path, options);
    await refresh(dataset.id);
    databaseForm.reset();
    addDialog.close();
    showData(dataset);
  } catch (error) {
    showProblem(form, error.message);
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

filesForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!chosen.length) return showProblem(filesForm, "Choose at least one file first.");
  const body = new FormData();
  for (const file of chosen) body.append("files", file);
  body.append("name", byId("files-name").value);
  runImport(filesForm, "/datasets/files", { method: "POST", body });
});

databaseForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const details = Object.fromEntries(new FormData(databaseForm));
  details.port = Number(details.port);
  runImport(databaseForm, "/datasets/postgres", asJson("POST", details));
});

// --- Viewing data ---

const viewDialog = byId("view-dialog");
const tablePicker = byId("view-table");
let viewed = null;

byId("view-data").addEventListener("click", () => showData(current));

function showData(dataset) {
  viewed = dataset;
  byId("view-title").textContent = dataset.name;
  const notes = dataset.notes.length
    ? [
        element("h3", { text: "Please check" }),
        element("ul", {}, ...dataset.notes.map((text) => element("li", { text }))),
      ]
    : [];
  byId("view-notes").replaceChildren(...notes);
  tablePicker.replaceChildren(
    ...dataset.tables.map((table) =>
      element("option", { value: table.name, text: readableName(table.name) }),
    ),
  );
  byId("rules").value = dataset.rules;
  byId("rules-status").textContent = "";
  byId("rules-form").hidden = dataset.built_in;
  byId("delete-data").hidden = dataset.built_in;
  viewDialog.showModal();
  showTable();
}

async function showTable() {
  const dataset = viewed;
  const table = dataset.tables.find(({ name }) => name === tablePicker.value);
  const shown = table.rows > 20 ? ". These are the first 20." : "";
  byId("view-info").textContent =
    `${count(table.columns.length, "column")}, ${count(table.rows, "row")}${shown}`;
  let content;
  try {
    const preview = await send(`/datasets/${dataset.id}/tables/${table.name}`);
    content = resultTable(preview, "Preview");
  } catch (error) {
    content = element("p", { className: "error", text: error.message });
  }
  // The user may have moved on while this was loading.
  if (viewed === dataset && tablePicker.value === table.name) {
    byId("view-rows").replaceChildren(content);
  }
}
tablePicker.addEventListener("change", showTable);

byId("rules-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const status = byId("rules-status");
  const dataset = viewed;
  const rules = byId("rules").value.trim();
  try {
    await send(`/datasets/${dataset.id}/rules`, asJson("PUT", { rules }));
    dataset.rules = rules;
    const listed = datasets.find(({ id }) => id === dataset.id);
    if (listed) listed.rules = rules;
    status.textContent = "Saved.";
  } catch (error) {
    status.textContent = error.message;
  }
});

// --- Deleting data ---

byId("show-demo").addEventListener("click", async () => {
  localStorage.removeItem("hide-demo");
  await refresh();
  document.querySelector("#datasets [aria-current=true]")?.focus();
});

const deleteDialog = byId("delete-dialog");
const deleteForm = byId("delete-form");
let unwanted = null;

function confirmDelete(dataset) {
  unwanted = dataset;
  byId("delete-name").textContent = dataset.name;
  byId("delete-effect").textContent = dataset.built_in
    ? "This removes the practice data from your list. You can bring it back at any time."
    : "This removes the copy in this app and cannot be undone. Your original file or database is not touched.";
  showProblem(deleteForm, "");
  deleteDialog.showModal();
}

byId("delete-data").addEventListener("click", () => confirmDelete(viewed));

deleteForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = deleteForm.querySelector("[type=submit]");
  button.disabled = true;
  try {
    if (unwanted.built_in) localStorage.setItem("hide-demo", "yes");
    else await send(`/datasets/${unwanted.id}`, { method: "DELETE" });
    deleteDialog.close();
    viewDialog.close();
    await refresh();
    // The button that opened this window is gone, so the focus needs a new place.
    document.querySelector("#datasets [aria-current=true]")?.focus();
  } catch (error) {
    showProblem(deleteForm, error.message);
  } finally {
    button.disabled = false;
  }
});
