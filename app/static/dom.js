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

function readableValue(value, column) {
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
