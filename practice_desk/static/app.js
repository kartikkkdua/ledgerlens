// Practice Desk front end. Plain JS, no build step.
// All document text is inserted with textContent (never innerHTML): uploaded
// content is data, not markup.
"use strict";

const S = { me: null, clients: [], route: {}, chat: {}, poll: null, docsCache: {} };

// ---------------------------------------------------------------- helpers --
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "style") el.setAttribute("style", v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
async function api(path, opts = {}) {
  const o = { credentials: "same-origin", ...opts };
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers = { "Content-Type": "application/json" }; delete o.json; }
  const r = await fetch(path, o);
  const ct = r.headers.get("content-type") || "";
  const body = ct.includes("json") ? await r.json() : await r.text();
  if (!r.ok) { const e = new Error((body && body.detail) || r.statusText); e.status = r.status; throw e; }
  return body;
}
function toast(msg) {
  const t = h("div", { class: "toast" }, msg); document.body.appendChild(t); setTimeout(() => t.remove(), 4000);
}
const fmtTime = (t) => t ? new Date(t * 1000).toLocaleTimeString() : "";
const money = (v) => v === null || v === undefined ? "—" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const qty = (v) => v === null || v === undefined ? "—" : String(v);
function badge(kind, text) { return h("span", { class: "badge b-" + kind }, text || kind); }
function statusBadge(d) {
  if (d.status === "processing") return badge("processing", `Processing · ${d.stage}${d.progress ? " " + d.progress : ""}`);
  if (d.status === "queued") return badge("queued", d.stage === "index" ? "Queued · index" : "Queued");
  if (d.status === "failed") return badge("failed", `Failed at ${d.error_stage}`);
  return badge("ready", "Ready");
}
function parseHash() {
  const [path, qs] = location.hash.replace(/^#/, "").split("?");
  const parts = path.split("/").filter(Boolean);
  const params = new URLSearchParams(qs || "");
  const r = { view: "home" };
  if (parts[0] === "c") {
    r.client = parts[1]; r.view = parts[2] || "docs";
    if (parts[2] === "d") { r.view = "doc"; r.doc = parts[3]; r.page = parseInt(parts[5] || "1", 10); }
  } else if (parts[0] === "firm") r.view = "firm";
  else if (parts[0] === "ops") r.view = "ops";
  r.hl = params.get("hl") ? params.get("hl").split(",").map(Number) : null;
  r.tab = params.get("tab") || null;
  return r;
}
function go(hash) { if (location.hash === hash) render(); else location.hash = hash; }

// ------------------------------------------------------------------ boot --
window.addEventListener("hashchange", render);
boot();
async function boot() {
  try { S.me = await api("/api/me"); } catch (e) { S.me = null; }
  render();
}

async function render() {
  clearInterval(S.poll); S.poll = null;
  const root = document.getElementById("app");
  root.replaceChildren();
  if (!S.me) { root.appendChild(loginView()); return; }
  S.route = parseHash();
  try { S.clients = await api("/api/clients"); } catch (e) { S.clients = []; }
  const client = S.clients.find((c) => c.id === S.route.client);
  root.appendChild(topBar(client));
  const main = h("div", { class: "main" });
  root.appendChild(h("div", { class: "layout" }, sidebar(), main));
  if (S.route.view === "home") {
    if (S.clients.length) { go(`#/c/${S.clients[0].id}/docs`); return; }
    main.appendChild(h("div", { class: "card" }, h("h2", {}, "No client workspaces yet"),
      h("p", { class: "muted" }, S.me.firm.role === "owner" || S.me.firm.role === "admin"
        ? "Create a client workspace from the sidebar to start uploading documents."
        : "Ask a firm owner or admin to assign you to a client workspace.")));
    return;
  }
  if (S.route.view === "firm") return firmView(main);
  if (S.route.view === "ops") return opsView(main);
  if (S.route.client && !client) {
    // the server decides; show its exact answer (403 = same firm, not assigned; 404 = not in this firm)
    let msg = "This client workspace is not available to you.";
    try { await api(`/api/clients/${S.route.client}/documents`); } catch (e) { msg = `${e.status}: ${e.message}`; }
    main.appendChild(h("div", { class: "card denied" }, h("h2", {}, "Access denied"), h("p", {}, msg),
      h("p", { class: "muted" }, `Signed in to ${S.me.firm.name} as ${S.me.user.email} (${S.me.firm.role}).`)));
    return;
  }
  main.appendChild(h("div", { class: "row", style: "margin-bottom:6px" }, h("h2", { class: "grow" }, client.name)));
  main.appendChild(h("div", { class: "tabs" },
    h("a", { href: `#/c/${client.id}/docs`, class: S.route.view === "docs" ? "active" : "" }, "Documents"),
    h("a", { href: `#/c/${client.id}/ask`, class: S.route.view === "ask" ? "active" : "" }, "Ask"),
    S.route.view === "doc" ? h("a", { class: "active" }, "Inspect") : null));
  if (S.route.view === "docs") return docsView(main, client);
  if (S.route.view === "ask") return askView(main, client);
  if (S.route.view === "doc") return docView(main, client);
}

function topBar(client) {
  const firmSel = S.me.firms.length > 1 ? h("select", {
    onchange: async (e) => { await api("/api/auth/switch-firm", { method: "POST", json: { firm_id: e.target.value } }); S.me = await api("/api/me"); go("#/"); },
  }, ...S.me.firms.map((f) => h("option", { value: f.id, selected: f.id === S.me.firm.id }, f.name))) : null;
  return h("div", { class: "top" },
    h("span", { class: "brand" }, "Practice Desk"),
    h("div", { class: "ctx" },
      h("span", { class: "pill" }, "Firm: ", h("b", {}, S.me.firm.name)), firmSel,
      h("span", { class: "pill client" }, "Client: ", h("b", {}, client ? client.name : "—"))),
    h("span", { class: "user" }, `${S.me.user.name} · ${S.me.firm.role}`),
    h("button", { onclick: async () => { await api("/api/auth/logout", { method: "POST" }); S.me = null; location.hash = ""; render(); } }, "Sign out"));
}

function sidebar() {
  const admin = ["owner", "admin"].includes(S.me.firm.role);
  const side = h("div", { class: "side" }, h("h4", {}, "Client workspaces"));
  for (const c of S.clients) {
    const d = c.documents || {};
    const counts = `${d.ready || 0} ready` + ((d.queued || 0) + (d.processing || 0) ? ` · ${(d.queued || 0) + (d.processing || 0)} processing` : "") + (d.failed ? ` · ${d.failed} failed` : "");
    side.appendChild(h("a", { class: "item" + (c.id === S.route.client ? " active" : ""), href: `#/c/${c.id}/docs` },
      c.name, h("div", { class: "counts" }, counts)));
  }
  if (!S.clients.length) side.appendChild(h("p", { class: "muted", style: "padding:0 10px" }, "No workspaces assigned."));
  if (admin) {
    side.appendChild(h("div", { style: "margin-top:14px" },
      h("h4", {}, "Firm"),
      h("a", { class: "item" + (S.route.view === "firm" ? " active" : ""), href: "#/firm" }, "Members & clients"),
      h("a", { class: "item" + (S.route.view === "ops" ? " active" : ""), href: "#/ops" }, "Queue & latency")));
  }
  return side;
}

// ----------------------------------------------------------------- login --
function loginView() {
  const err = h("p", { style: "color:var(--bad)" });
  const email = h("input", { type: "email", autocomplete: "username" });
  const pw = h("input", { type: "password", autocomplete: "current-password" });
  const login = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault(); err.textContent = "";
    try { await api("/api/auth/login", { method: "POST", json: { email: email.value, password: pw.value } }); S.me = await api("/api/me"); render(); }
    catch (x) { err.textContent = x.message; }
  } }, h("h2", {}, "Sign in"), h("label", {}, "Email"), email, h("label", {}, "Password"), pw,
    h("div", { style: "margin-top:12px" }, h("button", { class: "primary", type: "submit" }, "Sign in")), err,
    h("p", { class: "muted", style: "font-size:12px" }, "Demo accounts: owner@abacuslane.example, maya@abacuslane.example, dev@abacuslane.example, juniper.user@client.example, solo@brightwater.example."));
  const s = { name: h("input"), firm: h("input"), email: h("input", { type: "email" }), pw: h("input", { type: "password", minlength: 8 }) };
  const err2 = h("p", { style: "color:var(--bad)" });
  const signup = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault(); err2.textContent = "";
    try { await api("/api/auth/signup", { method: "POST", json: { name: s.name.value, firm_name: s.firm.value, email: s.email.value, password: s.pw.value } }); S.me = await api("/api/me"); render(); }
    catch (x) { err2.textContent = x.message; }
  } }, h("h2", {}, "Start a practice"), h("p", { class: "muted" }, "Creates a new firm with you as owner. A solo accountant is a one-person firm. Signing up never joins an existing firm."),
    h("label", {}, "Your name"), s.name, h("label", {}, "Practice / firm name"), s.firm, h("label", {}, "Email"), s.email,
    h("label", {}, "Password (8+ characters)"), s.pw, h("div", { style: "margin-top:12px" }, h("button", { class: "primary", type: "submit" }, "Create practice")), err2);
  const demo = h("div", { class: "card demo", style: "display:none" });
  api("/api/demo/accounts").then((accounts) => {
    if (!accounts.length) return;
    demo.style.display = "";
    demo.append(h("h2", {}, "Try the demo"),
      h("p", { class: "muted" }, "Sign in with one click as any demo account; no password needed. Use separate browser windows (or a private window) to be two people at once."),
      ...accounts.map((a) => h("div", { class: "row", style: "margin-top:8px;flex-wrap:wrap" },
        h("button", { class: "primary", onclick: async () => {
          try { await api("/api/auth/demo-login", { method: "POST", json: { email: a.email } }); S.me = await api("/api/me"); render(); }
          catch (x) { toast(x.message); }
        } }, `Sign in as ${a.name}`),
        h("span", { class: "muted", style: "font-size:13px" }, `${a.firm} · ${a.can}`))));
  }).catch(() => {});
  return h("div", { class: "login" }, demo, login, signup);
}

// ------------------------------------------------------------- documents --
async function docsView(main, client) {
  const list = h("div");
  const sim = h("select", { title: "Demo only: inject a failure to show recovery" },
    h("option", { value: "" }, "Normal processing"),
    h("option", { value: "transient_once:extract" }, "Demo: fail extraction once, then retry"),
    h("option", { value: "transient_once:index" }, "Demo: fail indexing once, then retry"),
    h("option", { value: "partial_once:index" }, "Demo: crash mid-index (partial write), then retry"));
  const input = h("input", { type: "file", multiple: true, accept: ".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg", style: "display:none" });
  const out = h("div", { class: "muted", style: "margin-top:8px;font-size:13px" });
  async function send(files) {
    if (!files.length) return;
    const fd = new FormData();
    for (const f of files) fd.append("files", f);
    if (sim.value) fd.append("simulate", sim.value);
    out.textContent = `Uploading ${files.length} file(s)…`;
    try {
      const r = await api(`/api/clients/${client.id}/documents`, { method: "POST", body: fd });
      out.replaceChildren(...r.results.map((x) => h("div", {},
        x.rejected ? `✗ ${x.filename}: rejected (${x.code}) — ${x.message}`
          : x.duplicate ? `= ${x.filename}: same bytes already in this workspace → existing document ${x.document_id} (no duplicate created)`
            : `✓ ${x.filename}: accepted as ${x.document_id} (queued)`)));
      load();
    } catch (e) { out.textContent = "Upload failed: " + e.message; }
  }
  input.addEventListener("change", () => send([...input.files]));
  const drop = h("div", { class: "drop",
    ondragover: (e) => { e.preventDefault(); drop.classList.add("over"); },
    ondragleave: () => drop.classList.remove("over"),
    ondrop: (e) => { e.preventDefault(); drop.classList.remove("over"); send([...e.dataTransfer.files]); } },
    h("div", {}, "Drop PDF, PNG or JPEG files here, or ", h("button", { class: "link", onclick: () => input.click() }, "choose files"), "."),
    h("div", { class: "muted", style: "font-size:12px;margin-top:4px" }, "Up to 50 documents per client workspace, 20 MB and 60 pages per file. Uploads are acknowledged at once and processed in the background."),
    h("div", { class: "row", style: "justify-content:center;margin-top:8px" }, sim), input, out);
  main.appendChild(drop);
  main.appendChild(h("div", { style: "margin-top:14px" }, list));

  async function load() {
    let docs;
    try { docs = await api(`/api/clients/${client.id}/documents`); } catch (e) { list.textContent = e.message; return; }
    const t = h("table", {}, h("tr", {}, h("th", {}, "File"), h("th", {}, "Type"), h("th", {}, "Status"), h("th", { class: "num" }, "Pages"), h("th", {}, "Uploaded"), h("th", {}, "")));
    for (const d of docs) {
      const failed = d.status === "failed";
      t.appendChild(h("tr", {},
        h("td", {}, h("a", { href: `#/c/${client.id}/d/${d.id}/p/1` }, d.filename), h("div", { class: "mono muted" }, d.id)),
        h("td", {}, d.doc_type || "—"),
        h("td", {}, statusBadge(d), failed ? h("div", { style: "font-size:12px;color:var(--bad)" }, `${d.error_code}: ${d.error_message}`) : null),
        h("td", { class: "num" }, d.page_count || "—"),
        h("td", {}, fmtTime(d.created_at)),
        h("td", {}, h("div", { class: "row" },
          failed && d.retryable ? h("button", { onclick: async () => { await api(`/api/documents/${d.id}/retry`, { method: "POST" }); load(); } }, "Retry") : null,
          h("button", { onclick: async () => { if (!confirm(`Delete ${d.filename}?`)) return; try { await api(`/api/documents/${d.id}`, { method: "DELETE" }); load(); } catch (e) { toast(e.message); } } }, "Delete")))));
    }
    list.replaceChildren(docs.length ? t : h("p", { class: "muted" }, "No documents yet."));
    const busy = docs.some((d) => d.status === "queued" || d.status === "processing");
    clearInterval(S.poll); S.poll = busy ? setInterval(load, 2000) : null;
  }
  load();
}

// ------------------------------------------------------------- inspector --
async function docView(main, client) {
  const { doc: docId, page } = S.route;
  let d, ext = null;
  try { d = await api(`/api/documents/${docId}`); }
  catch (e) { main.appendChild(h("div", { class: "card denied" }, h("h2", {}, "Access denied"), h("p", {}, `${e.status}: ${e.message}`))); return; }
  try { ext = await api(`/api/documents/${docId}/extraction`); } catch (e) { ext = null; }
  const pageCount = d.page_count || (ext ? ext.page_count : 1) || 1;
  const pg = Math.min(Math.max(1, page || 1), pageCount);
  const base = `#/c/${client.id}/d/${docId}/p/`;
  const head = h("div", { class: "row", style: "margin-bottom:10px;flex-wrap:wrap" },
    h("b", {}, d.filename), statusBadge(d), h("span", { class: "muted" }, ext ? `${ext.doc_type} · ${pageCount} page(s)` : ""),
    h("span", { class: "grow" }),
    ext ? h("a", { href: `/api/documents/${docId}/extraction`, target: "_blank" }, "JSON export") : null,
    h("a", { href: `/api/documents/${docId}/file`, target: "_blank" }, "Original file"));
  main.appendChild(head);
  if (d.status === "failed") main.appendChild(h("div", { class: "card", style: "border-color:var(--bad);margin-bottom:10px" },
    h("b", {}, `Failed during ${d.error_stage}`), ` — ${d.error_code}: ${d.error_message}`,
    h("div", { class: "muted" }, d.retryable ? "Retryable: use Retry on the Documents tab." : "Not retryable: the file itself is unreadable.")));

  const img = h("img", { alt: `page ${pg}` });
  const pageEl = h("div", { class: "page" }, img);
  const boxes = [];
  function clearBoxes(cls) { for (const b of [...pageEl.querySelectorAll(".hl" + (cls ? "." + cls : ""))]) b.remove(); }
  function box(bb, cls) {
    if (!bb) return;
    const el = h("div", { class: "hl " + (cls || ""), style: `left:${bb[0] * 100}%;top:${bb[1] * 100}%;width:${(bb[2] - bb[0]) * 100}%;height:${(bb[3] - bb[1]) * 100}%` });
    pageEl.appendChild(el); boxes.push(el); return el;
  }
  if (d.status !== "failed" || d.page_count) img.src = `/api/documents/${docId}/pages/${pg}/image`;
  img.onerror = () => { pageEl.replaceChildren(h("div", { class: "muted", style: "padding:30px;text-align:center" }, "No page image (file could not be rendered).")); };
  if (S.route.hl) img.onload = () => { const el = box(S.route.hl); el && el.scrollIntoView({ block: "center" }); };
  const nav = h("div", { class: "row", style: "margin-bottom:6px" },
    h("button", { disabled: pg <= 1, onclick: () => go(base + (pg - 1)) }, "‹ Prev"),
    h("span", {}, `Page ${pg} of ${pageCount}`),
    h("button", { disabled: pg >= pageCount, onclick: () => go(base + (pg + 1)) }, "Next ›"),
    ext && ext.pages[pg - 1] ? h("span", { class: "muted", style: "font-size:12px" },
      `${ext.pages[pg - 1].method}${ext.pages[pg - 1].rotation ? ` · rotated ${ext.pages[pg - 1].rotation}°` : ""}${ext.pages[pg - 1].mean_confidence !== null ? ` · mean conf ${ext.pages[pg - 1].mean_confidence}` : ""}`) : null);
  const right = h("div");
  main.appendChild(h("div", { class: "viewer" }, h("div", { class: "pagebox" }, nav, pageEl), right));

  const tabsDef = [["transcript", "Transcript"], ["data", "Structured data"], ["warnings", `Warnings${ext ? ` (${ext.warnings.filter((w) => w.severity !== "info").length})` : ""}`], ["timeline", "Processing"], ["json", "JSON"]];
  let tab = S.route.tab || (ext ? "transcript" : "timeline");
  const tabBar = h("div", { class: "tabs" });
  const body = h("div");
  right.append(tabBar, body);
  function show(t) {
    tab = t;
    tabBar.replaceChildren(...tabsDef.map(([k, label]) => h("a", { href: "javascript:void 0", class: k === tab ? "active" : "", onclick: () => show(k) }, label)));
    body.replaceChildren(); clearBoxes("soft"); clearBoxes("warn");
    if (t === "timeline") return body.appendChild(timeline(d));
    if (!ext) return body.appendChild(h("p", { class: "muted" }, `No extraction yet (status: ${d.status}).`));
    if (t === "transcript") body.appendChild(transcript(ext, pg, box, clearBoxes));
    if (t === "data") body.appendChild(structured(ext, client, docId, pg, box));
    if (t === "warnings") body.appendChild(warningsList(ext, client, docId, pg, box));
    if (t === "json") body.appendChild(h("pre", { class: "json" }, JSON.stringify(ext, null, 2)));
  }
  show(tab);
  if (d.status === "queued" || d.status === "processing") S.poll = setInterval(async () => {
    const n = await api(`/api/documents/${docId}`); if (n.status !== d.status || n.stage !== d.stage || n.progress !== d.progress) render();
  }, 2000);
}

function timeline(d) {
  const t = h("table", {}, h("tr", {}, h("th", {}, "Time"), h("th", {}, "Stage"), h("th", {}, "Event"), h("th", {}, "Detail")));
  for (const e of d.events) t.appendChild(h("tr", {}, h("td", {}, fmtTime(e.at)), h("td", {}, e.stage || ""), h("td", {}, e.event), h("td", { style: "font-size:12px" }, e.detail || "")));
  const jobs = h("table", {}, h("tr", {}, h("th", {}, "Job stage"), h("th", {}, "Status"), h("th", {}, "Attempts"), h("th", {}, "Last error")));
  for (const j of d.jobs) jobs.appendChild(h("tr", {}, h("td", {}, j.stage), h("td", {}, j.status), h("td", {}, `${j.attempts}/${j.max_attempts}`), h("td", { style: "font-size:12px" }, j.last_error || "")));
  return h("div", { class: "stack" }, h("div", { class: "mono muted" }, `id ${d.id} · sha256 ${d.sha256.slice(0, 16)}…`), jobs, t);
}

function transcript(ext, pg, box, clearBoxes) {
  const p = ext.pages[pg - 1];
  if (!p) return h("p", {}, "No such page.");
  const wrap = h("div", { class: "lines card" });
  for (const l of p.lines) {
    const el = h("div", { class: `line ${l.kind}${l.flagged ? " flagged" : ""}${l.handwritten ? " hand" : ""}`, title: `${l.section || ""} · conf ${l.confidence}`,
      onclick: () => { clearBoxes("soft"); [...wrap.querySelectorAll(".sel")].forEach((x) => x.classList.remove("sel")); el.classList.add("sel"); const b = box(l.bbox, "soft"); b && b.scrollIntoView({ block: "nearest" }); } },
      h("span", { class: "k" }, l.handwritten ? "handwritten" : l.kind.replace("_", " ")),
      h("span", { class: "t" }, l.text),
      l.flagged ? badge(l.flag_reason === "illegible" ? "illegible" : "review", l.flag_reason) : null);
    wrap.appendChild(el);
  }
  return h("div", {}, h("p", { class: "muted", style: "font-size:12px" }, "Reading order. Two-column boxes are read left column first; table rows keep their column order. Click a line to see it on the page."), wrap);
}

function citeLink(client, docId, page, bbox, label) {
  return h("a", { class: "cite", href: `#/c/${client.id}/d/${docId}/p/${page}` + (bbox ? `?hl=${bbox.join(",")}` : "") }, label || `p.${page}`);
}

function structured(ext, client, docId, pg, box) {
  const out = h("div", { class: "stack" });
  const inv = ext.invoice;
  if (inv) {
    out.appendChild(h("div", { class: "card" }, h("h3", {}, ext.doc_type === "credit_note" ? "Credit note" : "Invoice"),
      h("table", {}, ...[["Vendor (seller)", inv.vendor], ["Number", inv.number], ["Date", inv.date], ["Currency", inv.currency]].map(([k, v]) =>
        h("tr", {}, h("th", { style: "width:160px" }, k), h("td", {}, v === null ? h("span", { class: "muted" }, "not found (null)") : v))))));
  }
  if (ext.parties.length) {
    const t = h("table", {}, h("tr", {}, h("th", {}, "Role"), h("th", {}, "Name"), h("th", {}, "GSTIN"), h("th", {}, "Evidence")));
    for (const p of ext.parties) {
      const c = p.citations || {};
      t.appendChild(h("tr", {}, h("td", {}, p.role), h("td", {}, p.name || "—", p.aliases.length ? h("div", { class: "muted", style: "font-size:12px" }, "alias: " + p.aliases.join(", ")) : null),
        h("td", { class: "mono" }, p.gstin || "—", p.gstin && p.gstin_format_valid === false ? h("div", {}, badge("review", "not GSTIN format")) : null, p.gstin_raw ? h("div", { class: "muted" }, "OCR read: " + p.gstin_raw) : null),
        h("td", {}, c.name ? citeLink(client, docId, c.name.page, c.name.bbox, `name p.${c.name.page}`) : null, c.gstin ? citeLink(client, docId, c.gstin.page, c.gstin.bbox, `GSTIN p.${c.gstin.page}`) : null)));
    }
    out.appendChild(h("div", { class: "card" }, h("h3", {}, "Parties (roles kept separate)"), t));
  }
  if (inv) {
    const t = h("table", {}, h("tr", {}, h("th", {}, "#"), h("th", {}, "Description"), h("th", { class: "num" }, "Qty"), h("th", {}, "UoM"), h("th", { class: "num" }, "Unit price"), h("th", { class: "num" }, "Amount"), h("th", {}, "")));
    for (const it of inv.line_items) {
      t.appendChild(h("tr", { class: "clickable", onclick: () => { if (it.page !== pg) go(`#/c/${client.id}/d/${docId}/p/${it.page}?tab=data&hl=${it.bbox.join(",")}`); else box(it.bbox, "soft"); } },
        h("td", {}, it.index), h("td", {}, it.description || "—", it.handwritten ? badge("review", "handwritten") : null),
        h("td", { class: "num" }, qty(it.quantity)), h("td", {}, it.uom || ""), h("td", { class: "num" }, money(it.unit_price)), h("td", { class: "num" }, money(it.amount)),
        h("td", {}, `p.${it.page}`, it.missing.length ? h("div", {}, badge("review", "missing: " + it.missing.join(", "))) : null, it.corroborated ? h("div", {}, badge("info", "OCR checked by arithmetic")) : null)));
    }
    const tot = inv.totals;
    const trow = (label, e) => e ? h("tr", { class: "clickable", onclick: () => go(`#/c/${client.id}/d/${docId}/p/${e.page}?tab=data&hl=${(e.bbox || []).join(",")}`) }, h("td", {}, label), h("td", {}, e.label), h("td", { class: "num" }, money(e.value)), h("td", {}, `p.${e.page}`)) : null;
    const totals = h("table", {}, h("tr", {}, h("th", {}, "Kind"), h("th", {}, "Printed label"), h("th", { class: "num" }, "Printed value"), h("th", {}, "")),
      ...tot.page_subtotals.map((e) => trow("page subtotal", e)), trow("subtotal", tot.subtotal), ...tot.taxes.map((e) => trow("tax", e)), ...tot.charges.map((e) => trow("charge", e)), ...tot.discounts.map((e) => trow("discount", e)), trow("total", tot.total));
    const rec = inv.reconciliation;
    const checks = h("table", {}, h("tr", {}, h("th", {}, "Check"), h("th", { class: "num" }, "Computed"), h("th", { class: "num" }, "Printed"), h("th", { class: "num" }, "Difference"), h("th", {}, "")),
      ...rec.checks.map((c) => h("tr", {}, h("td", {}, c.explain), h("td", { class: "num" }, money(c.computed)), h("td", { class: "num" }, money(c.printed)), h("td", { class: "num" }, money(c.difference)), h("td", {}, badge(c.status === "ok" ? "ready" : "failed", c.status)))));
    out.appendChild(h("div", { class: "card" }, h("h3", {}, `Line items (${inv.line_items.length})`), t));
    out.appendChild(h("div", { class: "card" }, h("h3", {}, "Totals as printed"), totals, h("h3", { style: "margin-top:12px" }, "Reconciliation (reported, never corrected)"),
      h("p", { class: "muted", style: "font-size:12px" }, `Sum of ${rec.rows_counted} line amounts: ${money(rec.rows_sum)}${rec.rows_missing_amount ? ` (${rec.rows_missing_amount} rows without an amount excluded)` : ""}`), checks));
  }
  const others = ext.fields.filter((f) => !["invoice_number", "date", "currency"].includes(f.name) || !inv);
  if (others.length) out.appendChild(h("div", { class: "card" }, h("h3", {}, "Other fields"), h("table", {}, ...others.map((f) =>
    h("tr", {}, h("th", { style: "width:160px" }, f.name), h("td", {}, f.value), h("td", {}, citeLink(client, docId, f.page, f.bbox)))))));
  const tables = ext.tables.filter((t) => !inv || !(t.roles.includes("description") && t.roles.includes("amount")));
  if (tables.length) {
    const total = tables.reduce((a, t) => a + t.rows.length, 0);
    const card = h("div", { class: "card" }, h("h3", {}, `Tables (${tables.length}, ${total} rows)`));
    for (const t of tables.filter((x) => x.page === pg)) {
      const tt = h("table", {}, h("tr", {}, ...t.header.map((x) => h("th", {}, x))));
      for (const r of t.rows) tt.appendChild(h("tr", { class: "clickable", onclick: () => box(r.bbox, "soft") }, ...r.cells.map((c, i) => h("td", { style: r.cell_conf[i] !== null && r.cell_conf[i] < 70 ? "background:var(--warn-soft)" : "" }, c === null ? "—" : c))));
      card.appendChild(h("div", { class: "muted", style: "margin-top:8px;font-size:12px" }, `Table ${t.id} (page ${t.page})`)); card.appendChild(tt);
    }
    if (!tables.some((x) => x.page === pg)) card.appendChild(h("p", { class: "muted" }, "No table on this page."));
    out.appendChild(card);
  }
  if (!out.children.length) out.appendChild(h("p", { class: "muted" }, "No structured fields for this document type; see the transcript."));
  return out;
}

function warningsList(ext, client, docId, pg, box) {
  if (!ext.warnings.length) return h("p", { class: "muted" }, "No warnings.");
  const t = h("table", {}, h("tr", {}, h("th", {}, "Severity"), h("th", {}, "Code"), h("th", {}, "Message"), h("th", {}, "Where")));
  const order = { error: 0, illegible: 1, review: 2, info: 3 };
  for (const w of [...ext.warnings].sort((a, b) => order[a.severity] - order[b.severity])) {
    t.appendChild(h("tr", { class: "clickable", onclick: () => { if (w.page && w.page !== pg) go(`#/c/${client.id}/d/${docId}/p/${w.page}?tab=warnings${w.bbox ? "&hl=" + w.bbox.join(",") : ""}`); else if (w.bbox) box(w.bbox, "warn"); } },
      h("td", {}, badge(w.severity)), h("td", { class: "mono" }, w.code), h("td", {}, w.message), h("td", {}, w.page ? `p.${w.page}` : "")));
  }
  return h("div", {}, h("p", { class: "muted", style: "font-size:12px" }, "Flagged regions are never used as facts. Click a row to see the region on the page."), t);
}

// ------------------------------------------------------------------- ask --
async function askView(main, client) {
  const st = S.chat[client.id] || (S.chat[client.id] = { session: null, items: [] });   // one chat per client, never shared
  let docs = [];
  try { docs = (await api(`/api/clients/${client.id}/documents`)).filter((d) => d.status === "ready"); } catch (e) {}
  const scope = h("select", {}, h("option", { value: "" }, `All ready documents (${docs.length})`), ...docs.map((d) => h("option", { value: d.id }, d.filename)));
  const q = h("input", { class: "grow", placeholder: "Ask about this client's documents…" });
  const noCache = h("input", { type: "checkbox" });
  const thread = h("div", { class: "chat" });
  const form = h("form", { class: "row", onsubmit: async (e) => {
    e.preventDefault(); if (!q.value.trim()) return;
    const question = q.value.trim(); q.value = "";
    const pending = h("div", { class: "muted" }, "Searching…");
    thread.prepend(pending);
    try {
      const r = await api(`/api/clients/${client.id}/chat`, { method: "POST", json: { question, document_id: scope.value || null, session_id: st.session, use_cache: !noCache.checked } });
      st.session = r.session_id; st.items.unshift(r);
      pending.replaceWith(answerCard(r, client));
    } catch (x) { pending.textContent = "Error: " + x.message; }
  } }, q, scope, h("button", { class: "primary", type: "submit" }, "Ask"));
  const examples = {
    "Juniper Transit": ["Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?", "What is the amount due on invoice JT-2026-014?"],
    "Meridian Venue Works": ["Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer? Cite the supplier's bill and the manufacturer's registration separately.", "Which invoice does the credit note refer to?"],
    "Cedar Fulfilment": ["What is the claim deadline for a delayed temperature-controlled shipment?", "Does the service notice state a different deadline, or does the agreement supply it?", "What interest rate applies to late payment of invoices?"],
  }[client.name] || [];
  main.appendChild(h("div", { class: "card stack" }, form,
    h("div", { class: "row", style: "flex-wrap:wrap;font-size:12px" }, h("label", { class: "row" }, noCache, "bypass answer cache"),
      h("span", { class: "muted" }, `Chat is scoped to ${client.name}; a new client starts a new conversation.`)),
    examples.length ? h("div", { style: "font-size:13px" }, "Try: ", ...examples.map((x) => h("div", {}, h("button", { class: "link", type: "button", onclick: () => { q.value = x; } }, x)))) : null));
  main.appendChild(h("div", { style: "margin-top:14px" }, thread));
  for (const r of st.items) thread.appendChild(answerCard(r, client));
}

function markText(text, matched) {
  const terms = (matched || []).map((m) => m.replace("(section)", "")).filter((t) => t.length > 2);
  if (!terms.length) return [text];
  const re = new RegExp("(" + terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "ig");
  return text.split(re).map((part, i) => (i % 2 ? h("mark", {}, part) : part));
}

function evCard(e, client) {
  return h("div", { class: "ev" },
    h("div", { class: "meta" }, h("a", { href: e.link }, `${e.filename} · page ${e.page}`), e.section ? ` · ${e.section}` : "",
      e.also_on_pages && e.also_on_pages.length ? ` · same text also on p.${e.also_on_pages.join(", ")}` : "", ` · score ${e.score}`),
    h("div", {}, h("q", {}, ...markText(e.text, e.matched))),
    e.context && e.context !== e.text ? h("details", {}, h("summary", { class: "muted", style: "font-size:12px" }, "Surrounding clause / section"), h("div", { style: "font-size:13px" }, e.context)) : null);
}

function answerCard(r, client) {
  const a = r.answer;
  const card = h("div", { class: "card stack" },
    h("div", { class: "msg-q" }, r.question),
    h("div", { class: "row", style: "flex-wrap:wrap" }, badge(a.status, a.status === "answered" ? "Answered" : "Not found"), h("span", { class: "muted", style: "font-size:12px" }, `basis: ${a.basis}`),
      badge(r.cache.status, `cache ${r.cache.status}`), h("span", { class: "mono muted" }, `key ${r.cache.key} · gen ${r.cache.generation} · ${r.timing_ms} ms`),
      r.query.document_filter ? badge("info", "one document") : null,
      r.query.carried_from_previous_question.length ? badge("info", "follow-up: uses previous question") : null),
    h("div", { class: "answer" }, a.text));
  if (r.index_status && r.index_status.note) card.appendChild(h("div", { class: "conflict" }, r.index_status.note));
  if (r.facts && r.facts.results.length) {
    for (const res of r.facts.results) {
      const t = h("table", { class: "facts" }, h("tr", {}, h("th", {}, "Role"), h("th", {}, "Name"), h("th", {}, "GSTIN"), h("th", {}, "Evidence")));
      for (const row of res.rows) t.appendChild(h("tr", {}, h("td", {}, row.role), h("td", {}, row.name || "—"), h("td", { class: "mono" }, row.gstin || (row.role === "manufacturer" ? "not established" : "—")),
        h("td", {}, ...row.citations.map((c) => h("span", {}, h("a", { class: "cite", href: c.link, title: `${c.anchor} · ${c.source} · confidence ${c.confidence}` }, `${c.what} (${c.filename} p.${c.page})`), c.verify ? badge("review", "OCR: verify") : null)))));
      card.appendChild(h("div", {}, h("b", {}, `“${res.subject}”`), res.document ? h("span", { class: "muted" }, ` — ${res.document.filename}`) : null, t,
        ...(res.notes || []).map((n) => h("div", { class: "muted", style: "font-size:13px" }, "↳ " + n))));
    }
  }
  if (r.conflicts) card.appendChild(h("div", { class: "conflict" }, h("b", {}, "Different periods in the documents"), h("div", {}, r.conflicts.summary),
    h("div", { style: "font-size:13px" }, r.conflicts.why_it_matters), ...r.conflicts.precedence_statements.map((s) => h("div", { style: "font-size:13px" }, "• “", s, "”")),
    ...r.conflicts.passages.map((e) => evCard(e, client))));
  if (r.by_document && r.by_document.length && (r.query.carried_from_previous_question.length || r.by_document.length > 1))
    card.appendChild(h("div", {}, h("h3", {}, "By document"), ...r.by_document.map((b) => h("div", {}, h("b", {}, b.label), b.passage ? evCard(b.passage, client) : h("div", { class: "muted" }, b.note)))));
  if (r.evidence.length) card.appendChild(h("div", {}, h("h3", {}, "Evidence (ranked)"), ...r.evidence.map((e) => evCard(e, client))));
  if (r.closest_miss) card.appendChild(h("details", {}, h("summary", { class: "muted" }, "Closest passage (not used)"), h("div", { class: "muted", style: "font-size:12px" }, r.closest_miss.why_not_used), evCard(r.closest_miss, client)));
  return card;
}

// ------------------------------------------------------------- firm admin --
async function firmView(main) {
  let members;
  try { members = await api("/api/firm/members"); } catch (e) { main.appendChild(h("div", { class: "card denied" }, h("h2", {}, "Access denied"), h("p", {}, e.message))); return; }
  const name = h("input", { placeholder: "New client name" });
  main.appendChild(h("h2", {}, `${S.me.firm.name}: members & clients`));
  main.appendChild(h("form", { class: "card row", onsubmit: async (e) => { e.preventDefault(); if (!name.value.trim()) return; await api("/api/clients", { method: "POST", json: { name: name.value } }); toast("Client workspace created"); render(); } },
    h("b", {}, "Create client workspace"), name, h("button", { class: "primary", type: "submit" }, "Create")));
  const t = h("table", {}, h("tr", {}, h("th", {}, "Member"), h("th", {}, "Role"), h("th", {}, "Client access"), h("th", {}, "")));
  for (const m of members) {
    let access;
    if (m.role === "owner" || m.role === "admin") access = "All clients";
    else if (m.role === "client") access = "Own workspace: " + ((S.clients.find((c) => c.id === m.client_id) || {}).name || m.client_id);
    else access = h("div", {}, ...m.assigned_clients.map((c) => h("span", { class: "cite" }, c.name, " ", h("button", { class: "link", onclick: async () => { await api(`/api/clients/${c.id}/assignments/${m.id}`, { method: "DELETE" }); render(); } }, "✕"))));
    const sel = m.role === "accountant" ? h("select", { onchange: async (e) => { if (!e.target.value) return; await api(`/api/clients/${e.target.value}/assignments`, { method: "POST", json: { user_id: m.id } }); render(); } },
      h("option", { value: "" }, "Assign to client…"), ...S.clients.filter((c) => !m.assigned_clients.some((a) => a.id === c.id)).map((c) => h("option", { value: c.id }, c.name))) : null;
    t.appendChild(h("tr", {}, h("td", {}, m.name, h("div", { class: "muted", style: "font-size:12px" }, m.email)), h("td", {}, m.role), h("td", {}, access), h("td", {}, sel)));
  }
  main.appendChild(h("div", { class: "card", style: "margin-top:12px" }, h("h3", {}, "Members"), t));
  const f = { email: h("input", { placeholder: "email" }), name: h("input", { placeholder: "name" }), role: h("select", {}, h("option", { value: "accountant" }, "accountant"), h("option", { value: "admin" }, "admin"), h("option", { value: "client" }, "client user")),
    client: h("select", {}, h("option", { value: "" }, "(client users only) workspace…"), ...S.clients.map((c) => h("option", { value: c.id }, c.name))) };
  const res = h("div", { class: "muted" });
  main.appendChild(h("form", { class: "card stack", style: "margin-top:12px", onsubmit: async (e) => {
    e.preventDefault();
    try { const r = await api("/api/firm/members", { method: "POST", json: { email: f.email.value, name: f.name.value, role: f.role.value, client_id: f.client.value || null } });
      res.textContent = r.temporary_password ? `Added. Temporary password (shown once, share it privately): ${r.temporary_password}` : "Existing user added to this firm."; }
    catch (x) { res.textContent = x.message; }
  } }, h("h3", {}, "Invite a member"), h("div", { class: "row", style: "flex-wrap:wrap" }, f.email, f.name, f.role, f.client, h("button", { class: "primary", type: "submit" }, "Add")), res));
}

async function opsView(main) {
  let m;
  try { m = await api("/api/ops/metrics"); } catch (e) { main.appendChild(h("p", {}, e.message)); return; }
  main.appendChild(h("h2", {}, "Queue & latency (this firm)"));
  const b = h("table", {}, h("tr", {}, h("th", {}, "Stage"), h("th", {}, "Status"), h("th", { class: "num" }, "Jobs"), h("th", { class: "num" }, "Oldest queued (s)")),
    ...m.backlog.map((r) => h("tr", {}, h("td", {}, r.stage), h("td", {}, r.status), h("td", { class: "num" }, r.count), h("td", { class: "num" }, r.oldest_age_s ?? ""))));
  const l = h("table", {}, h("tr", {}, h("th", {}, "Stage"), h("th", { class: "num" }, "Jobs (1h)"), h("th", { class: "num" }, "p50 s"), h("th", { class: "num" }, "max s")),
    ...Object.entries(m.job_latency_last_hour).map(([k, v]) => h("tr", {}, h("td", {}, k), h("td", { class: "num" }, v.n), h("td", { class: "num" }, v.p50_s), h("td", { class: "num" }, v.max_s))));
  const q = m.queries_last_hour;
  main.appendChild(h("div", { class: "stack" }, h("div", { class: "card" }, h("h3", {}, "Backlog"), b), h("div", { class: "card" }, h("h3", {}, "Processing time"), l),
    h("div", { class: "card" }, h("h3", {}, "Queries (1h)"), h("p", {}, `${q.n} queries · ${q.cache_hits} cache hits · p50 ${q.p50_ms ?? "–"} ms · p95 ${q.p95_ms ?? "–"} ms`)),
    h("div", { class: "card" }, h("h3", {}, "Failed documents"), m.failed_documents.length ? h("ul", {}, ...m.failed_documents.map((f) => h("li", {}, `${f.n} × ${f.error_stage}/${f.error_code}`))) : h("p", { class: "muted" }, "None"))));
  S.poll = setInterval(() => { if (parseHash().view === "ops") render(); }, 5000);
}
