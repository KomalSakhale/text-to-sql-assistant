// Draws a result as a chart when it has a clear shape: one label and one number for each row.
// Names go on the left with bars, dates go from left to right with a line. Everything else
// stays a table.

import { element, readableName, readableValue } from "/static/dom.js";

const MAX_BARS = 20;
const MAX_POINTS = 200;
const HEIGHT = 240;
const EDGE = { top: 16, right: 20, bottom: 28, left: 56 };

const isDate = (value) => /^\d{4}-\d{2}(-\d{2})?(T.*)?$/.test(value);
const isTimeName = (name) => /(^|_)(year|month|quarter|week)$/i.test(name);
const isIdName = (name) => /(^|_)(id|code|no|number)$/i.test(name);

// Returns { kind, title, points: [{ label, value, text }] }, or null if a table is better.
export function chartFor({ columns, rows, truncated }) {
  if (truncated || rows.length < 2) return null;
  const every = (i, test) => rows.every((row) => test(row[i]));
  const indexes = columns.map((_, i) => i);
  const measure = indexes.find(
    (i) =>
      every(i, (value) => typeof value === "number") &&
      !isIdName(columns[i]) &&
      !isTimeName(columns[i]),
  );
  const time = indexes.filter((i) => every(i, isDate) || isTimeName(columns[i]));
  const names = indexes.filter((i) => every(i, (value) => typeof value === "string"));
  const labels = time.length ? time : names.slice(0, 1);
  if (measure === undefined || !labels.length) return null;

  // Oldest first. Dates sort correctly as text, and years and months as numbers.
  const ordered = time.length
    ? rows.toSorted((a, b) => {
        for (const i of time) if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1;
        return 0;
      })
    : rows;
  const points = ordered.map((row) => ({
    label: labels.map((i) => shortLabel(row[i], columns[i])).join(" "),
    value: row[measure],
    text: readableValue(row[measure], columns[measure]),
  }));
  // The same label twice means that each row needs more than one label to make sense.
  if (new Set(points.map(({ label }) => label)).size < points.length) return null;
  if (points.some(({ value }) => value < 0)) return null;
  const title = `${readableName(columns[measure])} by ${labels
    .map((i) => readableName(columns[i]).toLowerCase())
    .join(" and ")}`;
  if (time.length && points.length > 2) {
    return points.length <= MAX_POINTS ? { kind: "line", title, points } : null;
  }
  return points.length <= MAX_BARS ? { kind: "bars", title, points } : null;
}

function shortLabel(value, column) {
  // The first of a month usually stands for the whole month.
  const month = /month/i.test(column) && /^(\d{4})-(\d{2})/.exec(value);
  if (month) {
    const date = new Date(Date.UTC(month[1], month[2] - 1));
    return date.toLocaleDateString("en", { month: "short", year: "numeric", timeZone: "UTC" });
  }
  return readableValue(value, column);
}

export function drawChart(chart) {
  const figure = element("figure", { className: "chart" });
  figure.append(element("figcaption", { text: chart.title }));
  figure.append(chart.kind === "bars" ? bars(chart) : line(chart));
  return figure;
}

function bars({ points }) {
  const largest = Math.max(...points.map(({ value }) => value)) || 1;
  return element(
    "ul",
    { className: "bars" },
    ...points.map(({ label, value, text }) => {
      const bar = element("span", { className: "bar" });
      bar.style.width = `${(value / largest) * 100}%`;
      return element(
        "li",
        {},
        element("span", { className: "bar-name", text: label }),
        element(
          "span",
          { className: "bar-track" },
          bar,
          element("span", { className: "bar-value", text }),
        ),
      );
    }),
  );
}

// --- Line ---

function svg(tag, attributes, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

// Round steps, such as 0, 5,000, 10,000.
function ticks(largest) {
  const rough = (largest || 1) / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((n) => n * power).find((n) => n >= rough);
  const found = [];
  for (let n = 0; n * step < largest + step; n += 1) found.push(n * step);
  return found;
}

function line({ title, points }) {
  const box = element("div", { className: "line-box", tabIndex: 0 });
  box.setAttribute("role", "img");
  const first = points[0];
  const last = points.at(-1);
  box.setAttribute(
    "aria-label",
    `${title}. From ${first.text} in ${first.label} to ${last.text} in ${last.label}. ` +
      "Use the left and right arrow keys to read each value.",
  );
  const tip = element("div", { className: "tip", hidden: true });
  tip.setAttribute("role", "status");
  const scale = ticks(Math.max(...points.map(({ value }) => value)));
  const short = new Intl.NumberFormat("en", {
    notation: scale.at(-1) >= 10_000 ? "compact" : "standard",
    maximumFractionDigits: 2,
  });
  let chosen = null;
  let place = () => {};

  function choose(index) {
    chosen = index;
    place();
  }

  function draw(width) {
    const right = width - EDGE.right;
    const bottom = HEIGHT - EDGE.bottom;
    const x = (i) => EDGE.left + (i / (points.length - 1)) * (right - EDGE.left);
    const y = (value) => bottom - (value / scale.at(-1)) * (bottom - EDGE.top);
    const picture = svg("svg", { width, height: HEIGHT, "aria-hidden": "true" });
    for (const value of scale) {
      picture.append(
        svg("line", { class: "grid", x1: EDGE.left, x2: right, y1: y(value), y2: y(value) }),
        svg("text", { x: EDGE.left - 8, y: y(value) + 4, "text-anchor": "end" }, short.format(value)),
      );
    }
    const every = Math.ceil(points.length / Math.max(2, Math.floor((right - EDGE.left) / 90)));
    points.forEach(({ label }, i) => {
      if (i % every) return;
      const anchor = i === 0 ? "start" : i === points.length - 1 ? "end" : "middle";
      picture.append(svg("text", { x: x(i), y: HEIGHT - 6, "text-anchor": anchor }, label));
    });
    const cross = svg("line", { class: "cross", y1: EDGE.top, y2: bottom });
    const dot = svg("circle", { class: "dot", r: 5 });
    const path = points.map(({ value }, i) => `${x(i)},${y(value)}`).join(" ");
    picture.append(cross, svg("polyline", { class: "line", points: path }), dot);

    place = () => {
      const at = chosen ?? points.length - 1;
      dot.setAttribute("cx", x(at));
      dot.setAttribute("cy", y(points[at].value));
      cross.setAttribute("x1", x(at));
      cross.setAttribute("x2", x(at));
      cross.setAttribute("visibility", chosen === null ? "hidden" : "visible");
      tip.hidden = chosen === null;
      if (chosen === null) return;
      tip.replaceChildren(
        element("strong", { text: points[at].text }),
        element("span", { text: points[at].label }),
      );
      const left = x(at) + 12;
      tip.style.left = `${left + tip.offsetWidth > width ? x(at) - 12 - tip.offsetWidth : left}px`;
    };
    picture.addEventListener("pointermove", (event) => {
      const along = (event.offsetX - EDGE.left) / (right - EDGE.left);
      choose(Math.round(Math.min(1, Math.max(0, along)) * (points.length - 1)));
    });
    box.replaceChildren(picture, tip);
    place();
  }

  box.addEventListener("pointerleave", () => choose(null));
  box.addEventListener("blur", () => choose(null));
  box.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const from = chosen ?? (step > 0 ? -1 : points.length);
    choose(Math.min(points.length - 1, Math.max(0, from + step)));
  });
  new ResizeObserver(([entry]) => {
    if (entry.contentRect.width > 0) draw(Math.floor(entry.contentRect.width));
  }).observe(box);
  return box;
}
