// Signing in, creating an account and signing out.

import { byId, sendForm } from "/static/dom.js";

const form = byId("sign-in-form");
const SIGN_UP = "#sign-up"; // opens the page with the form for a new account
let creating = false;

function show(isNew) {
  creating = isNew;
  byId("sign-in-title").textContent = isNew ? "Create your account" : "Sign in";
  byId("sign-in-submit").textContent = isNew ? "Create account" : "Sign in";
  byId("switch-text").textContent = isNew ? "Already have an account?" : "New here?";
  byId("switch").textContent = isNew ? "Sign in" : "Create an account";
  byId("password-hint").hidden = !isNew;
  // Tells password managers whether to fill in a password or suggest one.
  form.elements.password.autocomplete = isNew ? "new-password" : "current-password";
  form.querySelector(".error").hidden = true;
}

function enter({ username, guest, can_sign_up, can_share }, onSignedIn) {
  byId("sign-in").hidden = true;
  for (const id of ["sidebar", "page"]) byId(id).hidden = false;
  byId("username").textContent = guest ? "guest" : username;
  byId("sign-out").textContent = guest ? "Leave" : "Sign out";
  byId("add-data").hidden = guest;
  byId("guest-sign-up").hidden = !(guest && can_sign_up);
  document.body.classList.toggle("no-sharing", !can_share);
  onSignedIn();
}

export async function startAuth(onSignedIn) {
  byId("switch").addEventListener("click", () => {
    show(!creating);
    form.elements.username.focus();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(form));
    const reply = await sendForm(form, creating ? "/users" : "/session", {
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
  show(wantsAccount);
  byId("guest-account-hint").hidden = !session.can_sign_up;
  byId("switch-line").hidden = !session.can_sign_up;
  guestForm.hidden = !session.can_be_guest;
  byId("sign-in").hidden = false;
  (session.can_be_guest && !wantsAccount ? byId("try-demo") : form.elements.username).focus();
}
