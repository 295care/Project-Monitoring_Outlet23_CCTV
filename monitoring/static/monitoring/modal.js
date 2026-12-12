/* Pop-up konfirmasi (<dialog class="modal">) untuk Catat maintenance, Ganti NVR, Tutup permanen.
 *
 * - Tombol/tautan [data-dialog="id"] membuka dialog dengan id itu.
 * - Jika dialog tidak ada di halaman ini (mis. menu ⚙ di Kelola Site), halaman detail
 *   site (href tautan) diambil di latar, dialognya disisipkan, lalu dibuka tanpa pindah halaman.
 *   Jika gagal, tautan dibuka seperti biasa.
 * - Halaman dibuka dengan #id, atau dialog bertanda data-open (form ditolak server), langsung terbuka.
 * - [data-close], klik di luar kotak, dan Esc menutup dialog.
 */
(function () {
  "use strict";
  if (typeof HTMLDialogElement === "undefined") return; // browser lama: form tetap bisa dipakai lewat halaman

  function focusFirst(dlg) {
    var f = dlg.querySelector(".errorlist ~ * select, .errorlist ~ * input, select, input:not([type=hidden]):not([type=checkbox]), textarea");
    if (f) f.focus({ preventScroll: true });
  }

  function open(dlg) {
    if (!dlg || dlg.open) return;
    dlg.classList.remove("closing");
    dlg.showModal();
    focusFirst(dlg);
  }

  function close(dlg) {
    if (!dlg || !dlg.open || dlg.classList.contains("closing")) return;
    dlg.classList.add("closing");
    setTimeout(function () { dlg.classList.remove("closing"); dlg.close(); }, 150);
  }

  function wire(dlg) {
    if (dlg.dataset.wired) return;
    dlg.dataset.wired = "1";
    dlg.addEventListener("click", function (e) {
      if (e.target === dlg) close(dlg); // klik di latar gelap
      if (e.target.closest("[data-close]")) close(dlg);
    });
    dlg.addEventListener("cancel", function (e) { e.preventDefault(); close(dlg); });
    dlg.addEventListener("submit", function () {
      var b = dlg.querySelector("button[type=submit]");
      if (b) { b.disabled = true; b.textContent = "Menyimpan…"; }
    });
  }

  function fetchDialog(url, id) {
    return fetch(url, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var dlg = doc.getElementById(id);
        if (!dlg || dlg.tagName !== "DIALOG") throw new Error("no dialog");
        dlg.id = id + "-" + Math.random().toString(36).slice(2, 8);
        dlg.removeAttribute("data-open");
        // Tetap di Kelola Site setelah simpan maintenance.
        var form = dlg.querySelector("form");
        if (form && /maintenance/.test(form.action) && !form.querySelector("[name=next]")) {
          var nx = document.createElement("input");
          nx.type = "hidden"; nx.name = "next"; nx.value = location.pathname + location.search;
          form.appendChild(nx);
        }
        document.body.appendChild(document.importNode(dlg, true));
        var added = document.getElementById(dlg.id);
        wire(added);
        return added;
      });
  }

  var cache = {};
  document.addEventListener("click", function (e) {
    var t = e.target.closest && e.target.closest("[data-dialog]");
    if (!t || e.ctrlKey || e.metaKey || e.shiftKey || e.button > 0) return;
    var id = t.getAttribute("data-dialog");
    var here = document.getElementById(id);
    e.preventDefault();
    var menu = t.closest("details.menu");
    if (menu) menu.removeAttribute("open");
    if (here && here.tagName === "DIALOG") { open(here); return; }
    var href = t.getAttribute("href");
    if (!href) return;
    var key = href.split("#")[0] + "#" + id;
    if (cache[key] && document.body.contains(cache[key])) { open(cache[key]); return; }
    t.setAttribute("aria-busy", "true");
    fetchDialog(href.split("#")[0], id)
      .then(function (dlg) { cache[key] = dlg; open(dlg); })
      .catch(function () { location.href = href; })
      .then(function () { t.removeAttribute("aria-busy"); });
  });

  document.querySelectorAll("dialog.modal").forEach(function (d) { if (d.querySelector("form[method=post]")) wire(d); });
  var start = document.querySelector("dialog.modal[data-open]") ||
    (location.hash && document.getElementById(location.hash.slice(1)));
  if (start && start.tagName === "DIALOG") open(start);
})();
