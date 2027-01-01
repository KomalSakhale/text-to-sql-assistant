// Signing in, creating an account, replacing a forgotten password, and signing out.

import { setAccount } from "/static/account.js";
import { setUploadLimit } from "/static/data.js";
import { byId, sendForm } from "/static/dom.js";
import { startScene, stopScene } from "/static/scene.js";

const form = byId("sign-in-form");
const SIGN_UP = "#sign-up"; // opens the page with the form for a new account

// The three things that the form can do.
const MODES = {
  signIn: {
    title: "Sign in",
    button: "Sign in",
    path: "/session",
    password: "Password",
    switchText: "New here?",
    switchTo: "signUp",
    switchButton: "Create an account",
  },
  signUp: {
    title: "Create your account",
    button: "Create account",
    path: "/users",
    password: "Password",
    switchText: "Already have an account?",
    switchTo: "signIn",
    switchButton: "Sign in",
  },
  reset: {
    title: "Choose a new password",
    button: "Save and sign in",
    path: "/password-reset",
    password: "New password",
    switchText: "Remembered it?",
    switchTo: "signIn",
    switchButton: "Sign in",
  },
};
let mode = MODES.signIn;
let canSignUp = true;

function show(name) {
  mode = MODES[name];
  const isNew = name !== "signIn";
  const { password, recovery_code: code } = form.elements;
  byId("sign-in-title").textContent = mode.title;
  byId("sign-in-submit").textContent = mode.button;
  byId("password-label").textContent = mode.password;
  byId("switch-text").textContent = mode.switchText;
  byId("switch").textContent = mode.switchButton;
  byId("switch-line").hidden = name === "signIn" && !canSignUp;
  byId("password-hint").hidden = !isNew;
  byId("forgot-line").hidden = isNew;
  byId("reset-hint").hidden = byId("code-field").hidden = name !== "reset";
  code.disabled = name !== "reset";
  code.required = name === "reset";
  // Tells password managers whether to fill in a password or suggest one.
  password.autocomplete = isNew ? "new-password" : "current-password";
  password.value = "";
  form.querySelector(".error").hidden = true;
}

function enter(session, onSignedIn) {
  const { username, guest, can_sign_up, can_share, max_import_mb } = session;
  stopScene();
  byId("opening").hidden = true;
  setUploadLimit(max_import_mb);
  byId("sign-in").hidden = true;
  for (const id of ["sidebar", "page"]) byId(id).hidden = false;
  byId("username").textContent = username;
  byId("open-account").hidden = guest;
  byId("guest-label").hidden = !guest;
  byId("sign-out").textContent = guest ? "Leave" : "Sign out";
  byId("add-data").hidden = guest;
  byId("guest-sign-up").hidden = !(guest && can_sign_up);
  document.body.classList.toggle("no-sharing", !can_share);
  onSignedIn();
  setAccount(session);
}

export async function startAuth(onSignedIn) {
  byId("switch").addEventListener("click", () => {
    show(mode.switchTo);
    form.elements.username.focus();
  });
  byId("forgot").addEventListener("click", () => {
    show("reset");
    const { username, recovery_code: code } = form.elements;
    (username.value ? code : username).focus();
  });
  byId("show-password").addEventListener("click", ({ target }) => {
    const shown = form.elements.password.type === "password";
    form.elements.password.type = shown ? "text" : "password";
    target.textContent = shown ? "Hide" : "Show";
    target.setAttribute("aria-pressed", shown);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(form));
    const reply = await sendForm(form, mode.path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!reply) return;
    form.reset();
    enter(reply, onSignedIn);
  });
  const guestForm = byId("guest-form");
  guestForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const reply = await sendForm(guestForm, "/guest", { method: "POST" }, "Opening the demo…");
    if (reply) enter(reply, onSignedIn);
  });
  const leave = async () => {
    await fetch("/session", { method: "DELETE" }).catch(() => {});
    // Loading the page again also clears the chat from the screen and from memory.
    location.reload();
  };
  byId("sign-out").addEventListener("click", leave);
  byId("guest-sign-up").addEventListener("click", () => {
    location.hash = SIGN_UP;
    leave();
  });

  let session = { username: null, can_sign_up: true, can_be_guest: false, can_share: true };
  try {
    const response = await fetch("/session");
    if (response.ok) session = await response.json();
  } catch {
    // Signing in shows the problem.
  }
  if (session.username) return enter(session, onSignedIn);
  const wantsAccount = location.hash === SIGN_UP && session.can_sign_up;
  history.replaceState(null, "", location.pathname);
  canSignUp = session.can_sign_up;
  show(wantsAccount ? "signUp" : "signIn");
  byId("guest-account-hint").hidden = !session.can_sign_up;
  guestForm.hidden = !session.can_be_guest;
  byId("opening").hidden = true;
  byId("sign-in").hidden = false;
  startScene();
  // A free database sleeps. This wakes it while the visitor is still reading.
  fetch("/health").catch(() => {});
  (session.can_be_guest && !wantsAccount ? byId("try-demo") : form.elements.username).focus();
}
