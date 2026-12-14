/* Menu <details class="menu">: tutup saat klik di luar atau tekan Esc, hanya satu terbuka. */
(function () {
  "use strict";
  function closeAll(except) {
    document.querySelectorAll("details.menu[open]").forEach(function (d) { if (d !== except) d.removeAttribute("open"); });
  }
  document.addEventListener("click", function (e) {
    closeAll(e.target.closest ? e.target.closest("details.menu") : null);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    var open = document.querySelector("details.menu[open]");
    if (open) { open.removeAttribute("open"); open.querySelector("summary").focus(); }
  });
})();

/* Tautan kembali [data-back]: kalau halaman sebelumnya memang halaman tujuan, pakai tombol Back
   browser agar filter, urutan, dan posisi gulir di sana tetap seperti tadi. Selain itu buka href biasa. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var a = e.target.closest ? e.target.closest("a[data-back]") : null;
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0 || !document.referrer) return;
    var from, to;
    try { from = new URL(document.referrer); to = new URL(a.href); } catch (err) { return; }
    var same = from.origin === to.origin && from.pathname === to.pathname &&
      from.searchParams.get("tab") === to.searchParams.get("tab");
    if (same && window.history.length > 1) { e.preventDefault(); window.history.back(); }
  });
})();
