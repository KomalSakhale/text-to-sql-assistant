// The chat: sending questions, answering clarifications and showing replies.

import { currentDataset, refresh, startData } from "/static/data.js";
import { element, resultTable } from "/static/dom.js";
import { startVoice } from "/static/voice.js";

const REQUEST_TIMEOUT_MS = 180_000;
const SLOW_AFTER_MS = 12_000;
const MAX_TEXT = 1000; // the API's limit for each piece of text

const PROBLEMS = {
  404: "That data no longer exists. Choose other data on the left.",
  422: "I could not read that message. Please shorten or reword it and try again.",
  502: "The AI service is not available right now. Please try again in a moment.",
  503: "I cannot reach the database right now. Please try again in a moment.",
  504: "That question took too long to work out. Try a narrower one, such as a single year or product.",
  unreachable: "I cannot reach the server. Check that it is running and that you are connected.",
  timeout: "This is taking too long, so I stopped waiting. Please try again.",
  other: "Something went wrong. Please try again.",
};

const page = {
  welcome: document.getElementById("welcome"),
  examples: document.getElementById("examples"),
  messages: document.getElementById("messages"),
  replying: document.getElementById("replying"),
  form: document.getElementById("form"),
  input: document.getElementById("input"),
  label: document.getElementById("input-label"),
  send: document.getElementById("send"),
};

const stopVoice = startVoice({
  button: document.getElementById("mic"),
  input: page.input,
  status: document.getElementById("voice-status"),
});

// The clarification being answered: { question, clarifications, asked, close }, or null.
let pending = null;
// The request being waited for: an AbortController, or null.
let running = null;

function addMessage(kind, ...children) {
  const message = element("div", { className: `message ${kind}` }, ...children);
  page.welcome.hidden = true;
  page.messages.append(message);
  message.scrollIntoView({ block: "nearest" });
  return message;
}

function addUserMessage(text) {
  addMessage(
    "from-user",
    element("span", { className: "visually-hidden", text: "You: " }),
    element("p", { text }),
  );
}

// --- Sending ---

function setPending(next) {
  pending?.close();
  pending = next;
  page.replying.hidden = !next;
  page.label.textContent = next ? "Your answer" : "Your question";
  page.input.placeholder = next
    ? "Choose an option above, or type or speak your answer"
    : "Type or speak your question";
}

function setRunning(controller) {
  running = controller;
  page.send.disabled = Boolean(controller);
  page.messages.setAttribute("aria-busy", String(Boolean(controller)));
  for (const button of page.messages.querySelectorAll("button.retry")) {
    button.disabled = Boolean(controller);
  }
}

function submit(text) {
  text = text.trim();
  if (!text || running) return false;
  if (!currentDataset()) {
    // Still loading, or the list could not be loaded. The text stays in the box.
    refresh();
    return false;
  }
  addUserMessage(text);
  if (pending) answerClarification(text);
  else ask({ dataset: currentDataset().id, question: text, clarifications: [] });
  return true;
}

function answerClarification(answer) {
  const { dataset, question, clarifications, asked } = pending;
  setPending(null);
  // The server keeps nothing, so the original question goes back with every answer so far.
  ask({
    dataset,
    question,
    clarifications: [
      ...clarifications,
      { question: asked.slice(0, MAX_TEXT), answer: answer.slice(0, MAX_TEXT) },
    ],
  });
}

async function ask(request) {
  const controller = new AbortController();
  setRunning(controller);
  const progress = element("p", { text: "Working on your question…" });
  const loading = addMessage("from-assistant loading", progress);
  const slow = setTimeout(() => {
    progress.textContent = "Still working. The AI service is slow right now…";
  }, SLOW_AFTER_MS);
  const timer = setTimeout(() => controller.abort("timeout"), REQUEST_TIMEOUT_MS);

  let show;
  try {
    const response = await fetch("/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
      signal: controller.signal,
    });
    if (response.ok) {
      const reply = await response.json();
      show = () => showReply(reply, request);
    } else {
      show = () => showProblem(PROBLEMS[response.status] ?? PROBLEMS.other, request);
    }
  } catch (error) {
    if (controller.signal.reason === "new chat") return;
    const timedOut = controller.signal.aborted;
    const kind = timedOut ? "timeout" : error instanceof TypeError ? "unreachable" : "other";
    show = () => showProblem(PROBLEMS[kind], request);
  } finally {
    clearTimeout(timer);
    clearTimeout(slow);
    loading.remove();
    if (running === controller) setRunning(null);
  }

  try {
    show();
  } catch (error) {
    console.error(error);
    showProblem(PROBLEMS.other, request);
  }
}

// --- Showing replies ---

function showReply(reply, request) {
  switch (reply.status) {
    case "answered":
      return showAnswer(reply);
    case "needs_clarification":
      return showClarification(reply, request);
    case "unanswerable":
      return showProblem(
        "I cannot answer that from this data. I can only look things up, not change them.",
        null,
        reply.message,
      );
    case "blocked":
      return showProblem(
        "I did not run that, because it needs something I am not allowed to do. Your data has not been changed.",
        null,
        reply.reason,
      );
    case "failed":
      return showProblem(
        "I could not work out how to answer that. Try asking it in a different way.",
        request,
      );
    default:
      return showProblem(PROBLEMS.other, request);
  }
}

function showProblem(text, retryRequest, detail) {
  const parts = [element("p", { text })];
  if (detail) parts.push(element("p", { className: "note", text: detail }));
  if (retryRequest) {
    const retry = element("button", { type: "button", className: "retry", text: "Try again" });
    retry.addEventListener("click", () => {
      if (running) return;
      retry.remove();
      setPending(null);
      focusAfterClick();
      ask(retryRequest);
    });
    parts.push(retry);
  }
  addMessage("from-assistant problem", ...parts);
}

function showClarification(reply, request) {
  const buttons = reply.options.map((option) => {
    const button = element(
      "button",
      { type: "button" },
      element("strong", { text: option.label }),
      element("span", { className: "meaning", text: option.meaning }),
    );
    button.addEventListener("click", () => {
      if (running) return;
      button.setAttribute("aria-pressed", "true");
      addUserMessage(option.label);
      focusAfterClick();
      // The meaning goes too, so the choice is exact.
      answerClarification(`${option.label}: ${option.meaning}`);
    });
    return button;
  });
  const group = element("div", { className: "options" }, ...buttons);
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", reply.question);

  addMessage("from-assistant", element("p", { className: "answer", text: reply.question }), group);
  setPending({
    ...request,
    asked: reply.question,
    close: () => buttons.forEach((button) => (button.disabled = true)),
  });
}

function showAnswer(reply) {
  const parts = [element("p", { className: "answer", text: reply.answer })];
  if (reply.rows.length) parts.push(resultTable(reply));
  if (reply.truncated) {
    parts.push(
      element("p", {
        className: "note",
        text: `Only the first ${reply.rows.length} rows are shown. There are more.`,
      }),
    );
  }
  parts.push(explanation(reply));
  addMessage("from-assistant", ...parts);
}

function explanation({ assumptions, sql }) {
  const details = element("details", {}, element("summary", { text: "How I got this" }));
  if (assumptions.length) {
    details.append(
      element("h3", { text: "What I assumed" }),
      element("ul", {}, ...assumptions.map((text) => element("li", { text }))),
    );
  }
  details.append(
    element("h3", { text: "Database query (SQL)" }),
    element("pre", {}, element("code", { text: sql })),
  );
  return details;
}

// --- Page controls ---

// The clicked button is about to be disabled or removed, so the focus needs a new place.
// On a touch screen the text box would open the keyboard, so use the message list there.
function focusAfterClick() {
  const target = matchMedia("(pointer: coarse)").matches ? page.messages : page.input;
  target.focus({ preventScroll: true });
}

page.form.addEventListener("submit", (event) => {
  event.preventDefault();
  stopVoice();
  if (submit(page.input.value)) page.input.value = "";
});

page.input.addEventListener("keydown", (event) => {
  // isComposing: Enter also confirms a word in Japanese, Chinese and Korean keyboards.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    page.form.requestSubmit();
  }
});

page.examples.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (button && submit(button.textContent)) focusAfterClick();
});

document.getElementById("ask-something-else").addEventListener("click", () => {
  setPending(null);
  page.input.focus();
});

function clearChat() {
  stopVoice();
  running?.abort("new chat");
  setRunning(null);
  setPending(null);
  page.messages.replaceChildren();
  page.welcome.hidden = false;
  page.input.value = "";
}

document.getElementById("new-chat").addEventListener("click", () => {
  clearChat();
  page.input.focus();
});

// Runs at the start and whenever other data is chosen. Old answers would be misleading then.
startData((dataset) => {
  clearChat();
  page.examples.replaceChildren(
    ...dataset.examples.map((text) =>
      element("li", {}, element("button", { type: "button", text })),
    ),
  );
});
