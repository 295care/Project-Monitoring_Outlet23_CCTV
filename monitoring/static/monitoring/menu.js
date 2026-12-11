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
  /* Dari menu ke #tutup / #ganti-nvr: fokus ke isian pertama. */
  var t = location.hash && document.getElementById(location.hash.slice(1));
  if (t && t.tagName === "FORM") {
    var f = t.querySelector("select, input:not([type=hidden]), textarea");
    if (f) f.focus({ preventScroll: true });
  }
})();
