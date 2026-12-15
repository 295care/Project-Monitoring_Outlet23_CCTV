/* Mode terang / gelap: tombol matahari/bulan, transisi halus, pilihan disimpan.
   - Sudah login: disimpan per akun di server (api/tema/) dan di browser.
   - Belum login (halaman Masuk): disimpan di browser saja.
   - Belum pernah memilih: ikut pengaturan laptop/HP dan berubah bila pengaturannya berubah. */
(function () {
  "use strict";
  var root = document.documentElement;
  var KEY = "cms-theme";
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
  var timer = null;

  function systemTheme() { return media && media.matches ? "light" : "dark"; }

  function label(btn) {
    var next = root.dataset.theme === "light" ? "gelap" : "terang";
    btn.setAttribute("aria-label", "Ganti ke mode " + next);
    btn.title = "Ganti ke mode " + next;
  }

  function apply(theme, animate) {
    if (animate && !(window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches)) {
      root.classList.add("theme-anim");
      clearTimeout(timer);
      timer = setTimeout(function () { root.classList.remove("theme-anim"); }, 500);
    }
    root.dataset.theme = theme;
    document.querySelectorAll(".theme-btn").forEach(label);
  }

  function save(theme) {
    try { localStorage.setItem(KEY, theme); } catch (e) { /* mode privat */ }
    var url = root.dataset.themeUrl;
    if (!url) return;
    var meta = document.querySelector('meta[name="csrf-token"]');
    var body = new FormData();
    body.append("theme", theme);
    fetch(url, { method: "POST", credentials: "same-origin", headers: { "X-CSRFToken": meta ? meta.content : "" }, body: body })
      .then(function () { root.dataset.pref = theme; })
      .catch(function () { /* tetap berlaku di browser ini */ });
  }

  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest && ev.target.closest(".theme-btn");
    if (!btn) return;
    var theme = root.dataset.theme === "light" ? "dark" : "light";
    apply(theme, true);
    save(theme);
  });

  // Belum memilih: ikut perubahan pengaturan perangkat (mis. mode gelap otomatis malam hari).
  if (media) {
    var onChange = function () { if (root.dataset.pref === "auto") apply(systemTheme(), true); };
    if (media.addEventListener) media.addEventListener("change", onChange); else if (media.addListener) media.addListener(onChange);
  }

  document.querySelectorAll(".theme-btn").forEach(label);
})();
