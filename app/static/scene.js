// The example on the sign-in page: a question is typed, then its SQL, then the answer appears.

import { byId, element } from "/static/dom.js";

// Real questions and figures from the demo shop.
const EXAMPLES = [
  {
    question: "Which products earned the most?",
    sql: "SELECT name, SUM(revenue) AS revenue\nFROM sales GROUP BY name\nORDER BY revenue DESC LIMIT 3",
    rows: [
      ["Laptop Pro 14", 183647],
      ["Headphones", 61597],
      ["USB-C Cable", 15426],
    ],
  },
  {
    question: "Which country returns the most orders?",
    sql: "SELECT country, COUNT(*) AS refunds\nFROM orders WHERE status = 'refunded'\nGROUP BY country ORDER BY refunds DESC",
    rows: [
      ["India", 9],
      ["Brazil", 8],
      ["Japan", 3],
    ],
  },
  {
    question: "How did each quarter of 2026 go?",
    sql: "SELECT quarter, SUM(revenue) AS revenue\nFROM sales WHERE year = 2026\nGROUP BY quarter ORDER BY quarter",
    rows: [
      ["Q1", 34877],
      ["Q2", 38058],
      ["Q3", 36011],
      ["Q4", 37463],
    ],
  },
];

const WORDS =
  /\b(?:SELECT|SUM|COUNT|AS|FROM|WHERE|GROUP BY|ORDER BY|DESC|LIMIT)\b|'[^']*'|\b\d+\b/g;
const TICK_MS = 28;
const READING_TIME_MS = 4500;

const question = byId("scene-question");
const sql = byId("scene-sql");
const answer = byId("scene-answer");
const pause = byId("scene-pause");

let timer = 0;
let steps = null;

function colour(text) {
  const parts = [];
  let at = 0;
  for (const { 0: word, index } of text.matchAll(WORDS)) {
    const kind = word.startsWith("'") ? "text" : /^\d/.test(word) ? "number" : "keyword";
    parts.push(text.slice(at, index), element("span", { className: kind, text: word }));
    at = index + word.length;
  }
  sql.replaceChildren(...parts, text.slice(at));
}

function showAnswer(rows) {
  const largest = Math.max(...rows.map(([, value]) => value));
  answer.replaceChildren(
    ...rows.map(([name, value]) => {
      const bar = element("span", { className: "scene-bar" });
      bar.style.setProperty("--share", value / largest);
      return element(
        "li",
        {},
        element("span", { text: name }),
        bar,
        element("strong", { text: value.toLocaleString("en") }),
      );
    }),
  );
}

function showAll({ question: text, sql: query, rows }) {
  question.textContent = text;
  colour(query);
  showAnswer(rows);
}

// Each step draws one moment and gives the time until the next one.
function* play() {
  for (let n = 0; ; n = (n + 1) % EXAMPLES.length) {
    const example = EXAMPLES[n];
    if (n || question.textContent !== example.question) {
      sql.replaceChildren();
      answer.replaceChildren();
      for (let end = 1; end <= example.question.length; end++) {
        question.textContent = example.question.slice(0, end);
        yield TICK_MS;
      }
      yield 350;
      for (let end = 2; end < example.sql.length; end += 2) {
        colour(example.sql.slice(0, end));
        yield TICK_MS;
      }
    }
    showAll(example);
    yield READING_TIME_MS;
  }
}

function tick() {
  timer = setTimeout(tick, steps.next().value);
}

function setPlaying(playing) {
  clearTimeout(timer);
  if (playing) tick();
  byId("sign-in").classList.toggle("paused", !playing);
  pause.textContent = playing ? "Pause animation" : "Play animation";
}

export function startScene() {
  showAll(EXAMPLES[0]);
  steps = play();
  let playing = !matchMedia("(prefers-reduced-motion: reduce)").matches;
  setPlaying(playing);
  pause.addEventListener("click", () => {
    playing = !playing;
    setPlaying(playing);
  });
}

export function stopScene() {
  clearTimeout(timer);
}
