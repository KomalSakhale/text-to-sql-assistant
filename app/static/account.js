// The account window: a new password, and the code that replaces a forgotten one.

import { byId, sendForm } from "/static/dom.js";

const codeDialog = byId("code-dialog");
let account = null;

export function setAccount(session) {
  account = session;
  byId("account-name").textContent = session.username;
  showRecovery();
  if (session.recovery_code) showCode(session.recovery_code);
}

function showRecovery() {
  byId("recovery-missing").hidden = account.guest || account.has_recovery_code;
  byId("recovery-state").textContent = account.has_recovery_code
    ? "You have a recovery code. If you lost it, make a new one. The old one then stops working."
    : "You have no recovery code yet. Without one, a forgotten password cannot be replaced.";
}

function showCode(code) {
  byId("code").textContent = code;
  byId("code-status").textContent = "";
  codeDialog.showModal();
}

byId("code-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("code").textContent);
    byId("code-status").textContent = "Copied. Paste it somewhere safe.";
  } catch {
    byId("code-status").textContent = "Copying did not work. Please select the code yourself.";
  }
});

byId("code-download").addEventListener("click", () => {
  const text =
    `Recovery code for ${account.username} at ${location.origin}\r\n\r\n` +
    `${byId("code").textContent}\r\n\r\nKeep it private. It works once.\r\n`;
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
  link.download = "recovery-code.txt";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  byId("code-status").textContent = "Saved as recovery-code.txt in your downloads.";
});

codeDialog.addEventListener("close", () => {
  byId("code").textContent = "";
});

function openAccount() {
  for (const form of [byId("password-form"), byId("recovery-form")]) {
    form.reset();
    form.querySelector(".error").hidden = true;
  }
  byId("password-status").textContent = "";
  byId("account-dialog").showModal();
}
byId("open-account").addEventListener("click", openAccount);
byId("recovery-missing").addEventListener("click", openAccount);

const asJson = (method, form) => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(Object.fromEntries(new FormData(form))),
});

byId("password-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  byId("password-status").textContent = "";
  if (!(await sendForm(form, "/account/password", asJson("PUT", form)))) return;
  form.reset();
  byId("password-status").textContent = "Your password is changed. Other browsers are signed out.";
});

byId("recovery-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const reply = await sendForm(form, "/account/recovery-code", asJson("POST", form));
  if (!reply) return;
  form.reset();
  account = { ...account, has_recovery_code: true };
  showRecovery();
  byId("account-dialog").close();
  showCode(reply.recovery_code);
});
