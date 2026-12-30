// Signing in, creating an account and signing out.

import { byId, sendForm } from "/static/dom.js";

const form = byId("sign-in-form");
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

function enter(username, onSignedIn) {
  byId("sign-in").hidden = true;
  for (const id of ["sidebar", "page"]) byId(id).hidden = false;
  byId("username").textContent = username;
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
    enter(reply.username, onSignedIn);
  });
  byId("sign-out").addEventListener("click", async () => {
    await fetch("/session", { method: "DELETE" }).catch(() => {});
    // Loading the page again also clears the chat from the screen and from memory.
    location.reload();
  });

  let session = { username: null, can_sign_up: true };
  try {
    const response = await fetch("/session");
    if (response.ok) session = await response.json();
  } catch {
    // Signing in shows the problem.
  }
  if (session.username) return enter(session.username, onSignedIn);
  show(false);
  byId("switch-line").hidden = !session.can_sign_up;
  byId("sign-in").hidden = false;
  form.elements.username.focus();
}
