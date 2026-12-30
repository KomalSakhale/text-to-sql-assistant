// Speaking instead of typing. The browser itself turns speech into text, and the words go into
// the text box, so that the user can check them before sending.

const Recognition = window.SpeechRecognition ?? window.webkitSpeechRecognition;

const LISTENING = "Listening… Speak now. Click the microphone again to stop.";
const PROBLEMS = {
  unsupported: "This browser cannot turn speech into text. Please use Chrome or Edge, or type.",
  "not-allowed": "The microphone is blocked. Allow it for this page in your browser, then try again.",
  "service-not-allowed": "Your browser does not allow speech to text here. Please type instead.",
  "audio-capture": "I cannot find a microphone. Check that it is connected, then try again.",
  "no-speech": "I did not hear anything. Click the microphone and try again.",
  network: "Your browser could not reach its speech service. Try again, or type instead.",
  other: "Speech to text did not work. Try again, or type instead.",
};

// Returns a function that stops listening and ignores any words still on their way.
export function startVoice({ button, input, status }) {
  let current = null; // the recognition that is listening, or null

  function show(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function finish(message = "") {
    current = null;
    button.setAttribute("aria-pressed", "false");
    show(message);
  }

  function cancel() {
    const old = current;
    finish();
    old?.abort();
  }

  function listen() {
    const recognition = new Recognition();
    const before = input.value.trimEnd();
    let problem = "";
    recognition.lang = navigator.language || "en-US";
    recognition.interimResults = true;

    recognition.addEventListener("result", (event) => {
      if (current !== recognition) return;
      const spoken = Array.from(event.results, (result) => result[0].transcript).join("").trim();
      const text = before && spoken ? `${before} ${spoken}` : before || spoken;
      input.value = text.slice(0, input.maxLength);
      input.scrollTop = input.scrollHeight;
    });
    recognition.addEventListener("error", (event) => {
      problem = PROBLEMS[event.error] ?? PROBLEMS.other;
    });
    recognition.addEventListener("end", () => {
      if (current !== recognition) return;
      const heard = input.value.trimEnd() !== before;
      finish(problem || (heard ? "Check the words, then press Send." : PROBLEMS["no-speech"]));
      // On a touch screen this would open the keyboard, which the user chose not to use.
      if (heard && !matchMedia("(pointer: coarse)").matches) input.focus();
    });

    current = recognition;
    button.setAttribute("aria-pressed", "true");
    show(LISTENING);
    try {
      recognition.start();
    } catch (error) {
      console.error(error);
      finish(PROBLEMS.other);
    }
  }

  button.addEventListener("click", () => {
    if (!Recognition) show(PROBLEMS.unsupported);
    else if (current) current.stop(); // keeps what was said so far
    else listen();
  });

  // Typing takes over, so that late words do not replace what is being typed.
  input.addEventListener("input", cancel);

  return cancel;
}
