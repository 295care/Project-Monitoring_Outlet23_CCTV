/* Tampilan HP: menu hamburger, dan label kolom untuk tabel yang ditumpuk jadi kartu. */
(function () {
  "use strict";
  var hamb = document.getElementById("hamb"), hdr = document.getElementById("hdr");
  if (hamb && hdr) {
    var setOpen = function (open) {
      hdr.classList.toggle("open", open);
      hamb.setAttribute("aria-expanded", String(open));
      hamb.setAttribute("aria-label", open ? "Tutup menu" : "Buka menu");
    };
    hamb.addEventListener("click", function (e) { e.stopPropagation(); setOpen(!hdr.classList.contains("open")); });
    document.addEventListener("click", function (e) { if (!hdr.contains(e.target)) setOpen(false); });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && hdr.classList.contains("open")) { setOpen(false); hamb.focus(); } });
  }

  // Salin judul kolom ke setiap sel (data-label) supaya di layar sempit tiap baris tampil sebagai kartu berlabel.
  function label(table) {
    var heads = Array.prototype.map.call(table.querySelectorAll("thead th"), function (th) { return th.textContent.trim(); });
    if (!heads.length) return;
    table.querySelectorAll("tbody tr").forEach(function (tr) {
      var i = 0;
      Array.prototype.forEach.call(tr.children, function (cell) {
        var span = parseInt(cell.getAttribute("colspan") || "1", 10);
        if (span === 1 && heads[i]) cell.setAttribute("data-label", heads[i]);
        i += span;
      });
    });
  }
  document.querySelectorAll("table.t:not(.perm)").forEach(function (t) {
    t.classList.add("stack");
    label(t);
    var body = t.querySelector("tbody");
    if (body && window.MutationObserver) new MutationObserver(function () { label(t); }).observe(body, { childList: true });
  });
})();
