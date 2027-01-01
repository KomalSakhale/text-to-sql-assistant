// Everything shown on the page that comes from the LLM, a database or an imported file is
// untrusted. It is only ever inserted as text, through element().

export function element(tag, { text, ...properties } = {}, ...children) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  Object.assign(node, properties);
  node.append(...children);
  return node;
}

export const byId = (id) => document.getElementById(id);

// Here 401 means a wrong password or code, not that a sign-in ran out.
const SIGN_IN_PATHS = ["/session", "/password-reset"];
const UNREACHABLE = "I cannot reach the server. Check that it is running, then try again.";

// The sign-in ran out, or it was ended in another tab. Loading again shows the sign-in page.
export function checkSignedIn(response) {
  if (response.status === 401) location.reload();
}

// fetch cannot tell how much of an upload has been sent, so this is the older way to send one.
function upload(path, { method, body, onProgress }) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open(method, path);
    request.upload.addEventListener("progress", ({ loaded, total }) => onProgress(loaded / total));
    request.addEventListener("load", () => {
      const { status, responseText } = request;
      resolve(new Response(status === 204 ? null : responseText, { status }));
    });
    request.addEventListener("error", reject);
    request.send(body);
  });
}

export async function send(path, options) {
  let response;
  try {
    response = await (options?.onProgress ? upload(path, options) : fetch(path, options));
  } catch {
    throw new Error(UNREACHABLE);
  }
  if (!SIGN_IN_PATHS.includes(path)) checkSignedIn(response);
  if (response.status === 204) return null;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const known = typeof body.detail === "string";
    throw new Error(known ? body.detail : "Something in the form is missing or not valid.");
  }
  return body;
}

export function showProblem(form, message) {
  const box = form.querySelector(".error");
  box.textContent = message;
  box.hidden = !message;
}

// Sends a form's request with its button switched off. Returns the reply, or null after
// showing the problem in the form.
export async function sendForm(form, path, options, busyText) {
  const button = form.querySelector("[type=submit]");
  const label = button.textContent;
  button.disabled = true;
  if (busyText) button.textContent = busyText;
  showProblem(form, "");
  try {
    return (await send(path, options)) ?? {};
  } catch (error) {
    showProblem(form, error.message);
    return null;
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

export function resultTable({ columns, rows }, caption = "Result") {
  const numeric = columns.map((_, i) => rows.some((row) => typeof row[i] === "number"));
  const className = (i) => (numeric[i] ? "number" : "");

  const head = columns.map((name, i) =>
    element("th", { scope: "col", className: className(i), text: readableName(name) }),
  );
  const body = rows.map((row) =>
    element(
      "tr",
      {},
      ...row.map((value, i) =>
        element("td", { className: className(i), text: readableValue(value, columns[i]) }),
      ),
    ),
  );
  const table = element(
    "table",
    {},
    element("caption", { className: "visually-hidden", text: caption }),
    element("thead", {}, element("tr", {}, ...head)),
    element("tbody", {}, ...body),
  );
  // Focusable, so that a wide or long table can be scrolled with the keyboard.
  const box = element("div", { className: "table-box", tabIndex: 0 }, table);
  box.setAttribute("role", "region");
  box.setAttribute("aria-label", `${caption} table`);
  return box;
}

export function readableName(name) {
  const words = name.replaceAll("_", " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function readableValue(value, column) {
  if (value === null) return "–";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") {
    // No thousands separator in years, ids and phone numbers: 2026, not 2,026.
    const useGrouping = !/(^|[_ ])(id|year|month|quarter|week|day|phone|mobile|code|pin|zip)$/i.test(
      column,
    );
    return value.toLocaleString("en", {
      minimumFractionDigits: Number.isInteger(value) ? 0 : 2,
      maximumFractionDigits: 2,
      useGrouping,
    });
  }
  if (Array.isArray(value)) return value.map((item) => readableValue(item, column)).join(", ");
  // A date that arrived as a timestamp at midnight.
  return String(value).replace(/^(\d{4}-\d{2}-\d{2})T00:00:00(\+00:00|Z)?$/, "$1");
}
