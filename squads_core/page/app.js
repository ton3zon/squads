// The Squads page: a small script of our own (no third-party code).
// - Views come from the server as HTML and go into <main>. The address's #hash says which view.
// - Forms with data-post, and buttons with data-post, send a POST; the answer replaces <main>.
// - Buttons with data-confirm need a second click.
// - Elements with data-refresh="<view>" reload themselves every data-every seconds, unless
//   you're typing in them.
// - Gauges' bars (span[data-width]) get their width here: the page's CSP allows no inline styles.
// - A shared document (.doc-body[data-comment]) gets a 💬 button by each part: it opens a comment
//   box with that part quoted.
// - Signing in: inside Element (a widget) with an OpenID token from Element; otherwise with a Matrix
//   login. Either way the server gives a token, sent as a Bearer header.
"use strict";

const BASE = "/squads";
const KEY = "squads-page-token";
const params = new URLSearchParams(location.search);
const widgetId = params.get("widgetId");
const parentOrigin = (() => {
  try { return params.get("parentUrl") ? new URL(params.get("parentUrl")).origin : null; } catch { return null; }
})();
// Inside Element the page asks Element who is signed in every time it opens, and keeps the answer only
// in memory: Element shares this address, so a sign-in stored here could belong to another account.
const inWidget = !!(widgetId && parentOrigin);
let token = inWidget ? null : localStorage.getItem(KEY);
let skipHash = false;

const main = () => document.getElementById("main");

function setToken(value) {
  token = value;
  if (!inWidget) {
    if (value) localStorage.setItem(KEY, value); else localStorage.removeItem(KEY);
  }
  document.getElementById("signout").hidden = !value || inWidget;
  if (!value) document.getElementById("who").textContent = "";
}

async function request(method, path, body) {
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const res = await fetch(BASE + path, { method, headers, body });
  if (res.status === 401) {
    setToken(null);
    await signIn();
    return null;
  }
  return res;
}

async function show(path, method = "GET", body = null, target = null) {
  let res;
  try {
    res = await request(method, path, body);
  } catch (e) {
    (target || main()).insertAdjacentHTML("afterbegin", '<p class="flash warn">Squads core did not answer. Try again.</p>');
    return;
  }
  if (!res) return;
  const into = target || main();
  into.innerHTML = await res.text();
  document.getElementById("nav-accounts").hidden = res.headers.get("X-Squads-Admin") !== "1";
  document.getElementById("who").textContent = res.headers.get("X-Squads-User") || "";
  const needs = res.headers.get("X-Squads-Needs");  // what waits on you, on the tab
  const badge = document.getElementById("needs-count");
  badge.textContent = needs || "";
  badge.hidden = !needs || needs === "0";
  const loc = res.headers.get("X-Squads-Location");
  if (!target) {
    if (loc && loc !== location.hash) { skipHash = true; location.hash = loc; }
    window.scrollTo(0, 0);
  }
  stampRefresh(into);
  gauges(into);
  commentable(into);
}

// A gauge's bar: its width from data-width (a percentage), set through the DOM, which the CSP allows
function gauges(root) {
  root.querySelectorAll("[data-width]").forEach((bar) => {
    const share = Math.max(0, Math.min(100, Number(bar.dataset.width) || 0));
    bar.style.width = share + "%";
  });
}

// Comment on one part of a shared document
function commentable(root) {
  root.querySelectorAll(".doc-body[data-comment]").forEach((body) => {
    [...body.children].forEach((part) => {
      const block = document.createElement("div");
      block.className = "doc-block";
      part.replaceWith(block);
      block.appendChild(part);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "comment-on small";
      button.title = "Comment on this part";
      button.textContent = "💬";
      button.addEventListener("click", () => {
        const dialog = document.getElementById("doc-comment-dialog");
        const quote = part.textContent.replace(/\s+/g, " ").trim().slice(0, 600);
        dialog.querySelector("[data-quote]").textContent = quote;
        const form = dialog.querySelector("form");
        form.elements.quote.value = quote;
        form.elements.text.value = "";
        dialog.showModal();
        form.elements.text.focus();
      });
      block.appendChild(button);
    });
  });
}

function route() {
  const hash = location.hash.replace(/^#/, "") || "/squads";
  show("/v" + hash);
}

window.addEventListener("hashchange", () => {
  if (skipHash) { skipHash = false; return; }
  route();
});

// forms and buttons

function armed(button) {
  if (!button.hasAttribute("data-confirm")) return true;
  if (button.dataset.armed) return true;
  button.dataset.armed = "1";
  const label = button.textContent;
  button.textContent = button.getAttribute("data-confirm") || "Sure? Click again";
  button.classList.add("armed");
  setTimeout(() => { delete button.dataset.armed; button.textContent = label; button.classList.remove("armed"); }, 4000);
  return false;
}

document.addEventListener("submit", (e) => {
  const form = e.target.closest("form[data-post]");
  if (!form) return;
  e.preventDefault();
  const dialog = form.closest("dialog");
  if (dialog) dialog.close();
  const submitter = e.submitter;
  if (submitter && !armed(submitter)) return;
  // a button can post somewhere else than its form (Cancel next to Give)
  const url = (submitter && submitter.dataset.post) || form.dataset.post;
  show(url, "POST", new URLSearchParams(new FormData(form)));
});

// The bot form's Tools: ticking or unticking a server means "Just these"
document.addEventListener("change", (e) => {
  const box = e.target;
  if (box.type !== "checkbox" || !box.name.startsWith("tool:") || !box.form) return;
  const chosen = box.form.querySelector('input[name="tools_mode"][value="chosen"]');
  if (chosen) chosen.checked = true;
});

// Remove a bot: a popup asking whether to keep its conversation; imported ones always are.
const KEEP_HINT = {
  imported: "It came from your CLI, so it stays yours.",
  other: "Unticked, its conversation is erased. Kept, it stays in Tokenia: bring it back into a squad " +
         "(Add a bot › carry on a conversation) or open it in a terminal.",
};

document.addEventListener("click", (e) => {
  const opener = e.target.closest("button[data-remove]");
  if (opener) {
    const dialog = document.getElementById("remove-bot");
    const form = dialog.querySelector("form");
    const imported = opener.hasAttribute("data-imported");
    form.dataset.post = `/v/squad/${opener.dataset.squad}/bot/${opener.dataset.remove}/remove`;
    dialog.querySelector("[data-name]").textContent = opener.dataset.remove;
    form.elements.keep.checked = imported;
    form.elements.keep.disabled = imported;  // the server keeps an imported one's anyway
    dialog.querySelector("[data-hint]").textContent = imported ? KEEP_HINT.imported : KEEP_HINT.other;
    dialog.showModal();
    return;
  }
  const closer = e.target.closest("[data-close]");
  if (closer) closer.closest("dialog").close();
});

document.addEventListener("click", (e) => {
  const button = e.target.closest("button[data-post]");
  if (!button || button.form) return;
  e.preventDefault();
  if (!armed(button)) return;
  show(button.dataset.post, "POST", new URLSearchParams());
});

document.getElementById("signout").addEventListener("click", async () => {
  await fetch(BASE + "/auth/logout", { method: "POST", headers: { Authorization: "Bearer " + token } });
  setToken(null);
  showLogin();
});

// live parts

function stampRefresh(root) {
  root.querySelectorAll("[data-refresh]").forEach((el) => { el.dataset.loaded = String(Date.now()); });
}

setInterval(() => {
  if (document.hidden || !token) return;
  document.querySelectorAll("[data-refresh]").forEach((el) => {
    const every = 1000 * Number(el.dataset.every || 10);
    if (Date.now() - Number(el.dataset.loaded || 0) < every) return;
    if (el.contains(document.activeElement) && document.activeElement !== document.body) return;
    if (el.querySelector("[data-armed]")) return;
    el.dataset.loaded = String(Date.now());
    show(el.dataset.refresh, "GET", null, el);
  });
}, 1000);

// signing in

function showLogin(message) {
  main().innerHTML = document.getElementById("login").innerHTML;
  const error = document.getElementById("login-error");
  if (message) { error.textContent = message; error.hidden = false; }
  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    const res = await fetch(BASE + "/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    const answer = await res.json().catch(() => ({}));
    if (!res.ok) { error.textContent = answer.error || "Could not sign in."; error.hidden = false; return; }
    setToken(answer.token);
    route();
  });
}

async function signIn() {
  if (inWidget) {
    const t = await widgetToken();
    if (t) { setToken(t); route(); return; }
    showLogin("Element didn't confirm who you are. Allow the widget to verify your identity, or sign in here.");
    return;
  }
  showLogin();
}

// Element's widget API (postMessage): just enough to ask for an OpenID token.

const replies = new Map();
let ready;
const handshake = new Promise((resolve) => { ready = resolve; });

window.addEventListener("message", (ev) => {
  if (!parentOrigin || ev.origin !== parentOrigin || ev.source !== window.parent) return;
  const m = ev.data;
  if (!m || typeof m !== "object") return;
  if (m.api === "toWidget") {
    let response = {};
    if (m.action === "capabilities") response = { capabilities: [] };
    else if (m.action === "supported_api_versions") response = { supported_versions: ["0.0.1", "0.0.2"] };
    else if (m.action === "notify_capabilities") ready();
    else if (m.action === "openid_credentials" && replies.has("openid")) replies.get("openid")(m.data);
    window.parent.postMessage({ ...m, response }, parentOrigin);
    if (m.action === "capabilities") setTimeout(ready, 500);
  } else if (m.api === "fromWidget" && m.response && replies.has(m.requestId)) {
    replies.get(m.requestId)(m.response);
    replies.delete(m.requestId);
  }
});

function askElement(action, data) {
  return new Promise((resolve) => {
    const requestId = "squads-" + Math.random().toString(36).slice(2);
    replies.set(requestId, resolve);
    window.parent.postMessage({ api: "fromWidget", widgetId, requestId, action, data }, parentOrigin);
    setTimeout(() => resolve(null), 120000);
  });
}

async function widgetToken() {
  await Promise.race([handshake, new Promise((r) => setTimeout(r, 5000))]);
  let creds = await askElement("get_openid", {});
  if (creds && creds.state === "request") {  // Element asks the user first
    creds = await new Promise((resolve) => { replies.set("openid", resolve); setTimeout(() => resolve(null), 120000); });
  }
  if (!creds || creds.state !== "allowed" || !creds.access_token) return null;
  const res = await fetch(BASE + "/auth/openid", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ access_token: creds.access_token }),
  });
  return res.ok ? (await res.json()).token : null;
}

// start

setToken(token);
if (token) route(); else signIn();
