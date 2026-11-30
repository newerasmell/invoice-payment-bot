// Ledgerhand admin: command palette (⌘K / Ctrl+K / "/"), mobile menu, theme, drawers.
(function () {
  "use strict";

  // --- theme -------------------------------------------------------------------------
  const THEMES = ["auto", "light", "dark"];
  const root = document.documentElement;
  function currentTheme() { return root.dataset.theme || "auto"; }
  function paintThemeLabel() {
    document.querySelectorAll("[data-theme-toggle] span").forEach(function (s) {
      s.textContent = "Theme: " + currentTheme();
    });
  }
  document.querySelectorAll("[data-theme-toggle]").forEach(function (b) {
    b.addEventListener("click", function () {
      const next = THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length];
      if (next === "auto") delete root.dataset.theme; else root.dataset.theme = next;
      try { if (next === "auto") localStorage.removeItem("lh-theme"); else localStorage.setItem("lh-theme", next); } catch (e) {}
      paintThemeLabel();
    });
  });
  paintThemeLabel();

  // --- mobile nav ----------------------------------------------------------------------
  document.querySelectorAll("[data-nav-toggle]").forEach(function (b) {
    b.addEventListener("click", function (e) { e.stopPropagation(); document.body.classList.toggle("nav-open"); });
  });
  document.addEventListener("click", function (e) {
    if (document.body.classList.contains("nav-open") && !e.target.closest(".nav")) document.body.classList.remove("nav-open");
  });

  // --- drawers / modals: <button data-open="id"> ---------------------------------------
  document.querySelectorAll("[data-open]").forEach(function (b) {
    b.addEventListener("click", function () {
      const d = document.getElementById(b.dataset.open);
      if (d && d.showModal) { d.showModal(); const f = d.querySelector("[autofocus], input:not([type=hidden]), select, textarea"); if (f) f.focus(); }
    });
  });
  document.querySelectorAll("dialog [data-close]").forEach(function (b) {
    b.addEventListener("click", function () { b.closest("dialog").close(); });
  });
  document.querySelectorAll("dialog.drawer, dialog.modal").forEach(function (d) {
    d.addEventListener("click", function (e) { if (e.target === d) d.close(); });
    if (d.dataset.autoopen === "1" && d.showModal) d.showModal();
  });
  // typed confirmation: <input data-confirm-text="NAME"> enables the form's submit button
  document.querySelectorAll("[data-confirm-text]").forEach(function (inp) {
    const btn = inp.form && inp.form.querySelector("[type=submit]");
    function check() { if (btn) btn.disabled = inp.value.trim() !== inp.dataset.confirmText; }
    inp.addEventListener("input", check); check();
  });
  // clickable rows: <tr data-href="...">
  document.querySelectorAll("tr[data-href]").forEach(function (tr) {
    tr.classList.add("click");
    tr.addEventListener("click", function (e) {
      if (e.target.closest("a, button, input, select, label, form")) return;
      if (e.metaKey || e.ctrlKey) window.open(tr.dataset.href, "_blank"); else window.location = tr.dataset.href;
    });
  });

  // --- command palette -------------------------------------------------------------------
  const dlg = document.getElementById("cmdk");
  if (!dlg) return;
  const input = document.getElementById("cmdk-q");
  const list = document.getElementById("cmdk-list");
  const PAGES = [
    ["Home", "/admin"], ["Invoices", "/admin/invoices"], ["Clients", "/admin/clients"],
    ["Finance", "/admin/finance"], ["Companies", "/admin/companies"], ["Rules", "/admin/rules"],
    ["Note presets", "/admin/notes"], ["Team", "/admin/team"], ["Audit log", "/admin/audit"],
    ["Settings", "/admin/settings"], ["Users", "/admin/users"], ["My account", "/admin/account"],
    ["New client", "/admin/clients/new"], ["New company", "/admin/companies/new"],
    ["Import old invoices", "/admin/invoices/import"], ["New invoice", "/admin/invoices/new"],
    ["Recurring invoices", "/admin/recurring"], ["Payments to make", "/admin/payables"],
    ["Accountant export", "/admin/export"], ["Backups", "/admin/backups"], ["Invite to Telegram bot", "/admin/team#invite"],
  ];
  let items = [], sel = 0, timer = null, seq = 0;

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]; }); }
  function draw(groups) {
    items = []; let html = "";
    groups.forEach(function (g) {
      if (!g.items.length) return;
      html += '<div class="cmdk-group">' + esc(g.title) + "</div>";
      g.items.forEach(function (it) {
        items.push(it);
        html += '<a class="cmdk-item" role="option" href="' + esc(it.url) + '" data-i="' + (items.length - 1) + '">' +
          "<span>" + esc(it.label) + "</span>" + (it.meta ? '<span class="meta">' + esc(it.meta) + "</span>" : "") + "</a>";
      });
    });
    list.innerHTML = html || '<div class="cmdk-empty">Nothing found</div>';
    sel = 0; mark();
  }
  function mark() {
    list.querySelectorAll(".cmdk-item").forEach(function (a, i) {
      a.classList.toggle("sel", i === sel);
      if (i === sel) a.scrollIntoView({ block: "nearest" });
    });
  }
  function pages(q) {
    q = q.toLowerCase();
    return PAGES.filter(function (p) { return !q || p[0].toLowerCase().indexOf(q) >= 0; })
      .map(function (p) { return { label: p[0], url: p[1], meta: "Page" }; });
  }
  function search() {
    const q = input.value.trim();
    const local = { title: "Go to", items: pages(q).slice(0, q ? 5 : 8) };
    if (q.length < 2) { draw([local]); return; }
    const mine = ++seq;
    fetch("/admin/search?q=" + encodeURIComponent(q), { headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : { groups: [] }; })
      .then(function (data) { if (mine === seq) draw((data.groups || []).concat([local])); })
      .catch(function () { if (mine === seq) draw([local]); });
  }
  function open() { if (!dlg.open) { dlg.showModal(); input.value = ""; search(); input.focus(); } }
  document.querySelectorAll("[data-cmdk]").forEach(function (b) { b.addEventListener("click", open); });
  document.addEventListener("keydown", function (e) {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test((e.target.tagName || "")) || e.target.isContentEditable;
    if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !typing && !dlg.open)) { e.preventDefault(); open(); }
  });
  input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(search, 120); });
  input.addEventListener("keydown", function (e) {
    if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); mark(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); mark(); }
    else if (e.key === "Enter" && items[sel]) { e.preventDefault(); window.location = items[sel].url; }
  });
  dlg.addEventListener("click", function (e) { if (e.target === dlg) dlg.close(); });
})();
