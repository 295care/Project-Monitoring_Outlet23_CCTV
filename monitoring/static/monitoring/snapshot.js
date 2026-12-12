/* Foto cuplikan kamera di detail site (uji coba).
   Foto diambil satu per satu (bukan serentak) supaya NVR tidak dibanjiri login,
   dan kalau login ditolak, sisa kanal tidak dicoba lagi.
   Pilihan "perbarui otomatis" disimpan di browser ini (localStorage). */
(function () {
  "use strict";
  var imgs = Array.prototype.slice.call(document.querySelectorAll("img[data-snap]"));
  if (!imgs.length) return;
  var sw = document.getElementById("snap-auto");
  var stateEl = document.getElementById("snap-state");
  var KEY = "outlet23.snap.auto", EVERY = 10;
  var busy = false, on = false, left = EVERY, tick = null, lastAt = null, blocked = false;

  function msg(img, text) {
    var m = img.parentNode.querySelector(".snap-msg");
    if (!m) return;
    m.textContent = text || "";
    m.hidden = !text;
  }

  function hhmmss(d) {
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return p(d.getHours()) + "." + p(d.getMinutes()) + "." + p(d.getSeconds());
  }

  function paint() {
    if (!sw) return;
    sw.setAttribute("aria-checked", String(on));
    var last = lastAt ? "foto " + hhmmss(lastAt) : "";
    var text;
    if (blocked) text = "Berhenti: akun monitor bermasalah";
    else if (!on) text = last ? "Mati · " + last : "Mati";
    else if (document.hidden) text = "Dijeda (tab tidak dilihat)";
    else if (busy) text = "Aktif · memuat foto…";
    else text = "Aktif · berikutnya " + left + " dtk" + (last ? " · " + last : "");
    stateEl.textContent = text;
    stateEl.classList.toggle("running", on && !blocked && !document.hidden);
  }

  function toast(text) {
    var t = document.getElementById("snap-toast");
    if (!t) {
      t = document.createElement("div");
      t.id = "snap-toast"; t.className = "toast"; t.setAttribute("role", "status");
      document.body.appendChild(t);
    }
    t.textContent = text;
    t.classList.remove("show"); void t.offsetWidth; t.classList.add("show");
    clearTimeout(t._h); t._h = setTimeout(function () { t.classList.remove("show"); }, 2600);
  }

  function loadOne(img) {
    return fetch(img.getAttribute("data-snap") + "?t=" + Date.now(), {
      credentials: "same-origin", cache: "no-store"
    }).then(function (r) {
      if (r.ok) return r.blob().then(function (b) {
        var old = img.src;
        img.src = URL.createObjectURL(b);
        img.parentNode.classList.add("has");
        if (old && old.indexOf("blob:") === 0) URL.revokeObjectURL(old);
        msg(img, "");
        return r.status;
      });
      return r.text().then(function (t) {
        if (!img.parentNode.classList.contains("has")) msg(img, (t || "Foto tidak tersedia").slice(0, 80));
        return r.status;
      });
    }).catch(function () {
      if (!img.parentNode.classList.contains("has")) msg(img, "Foto tidak tersedia");
      return 0;
    });
  }

  function loadAll() {
    if (busy || document.hidden || blocked) return;
    busy = true; paint();
    var i = 0;
    (function next() {
      if (i >= imgs.length) { busy = false; lastAt = new Date(); left = EVERY; paint(); return; }
      loadOne(imgs[i++]).then(function (status) {
        if (status === 401 || status === 403 || status === 503) {
          // Masalah akun/izin berlaku untuk semua kanal: tampilkan pesan yang sama, berhenti.
          var text = imgs[i - 1].parentNode.querySelector(".snap-msg").textContent;
          for (; i < imgs.length; i++) if (!imgs[i].parentNode.classList.contains("has")) msg(imgs[i], text);
          blocked = true; busy = false; paint();
          return;
        }
        next();
      });
    })();
  }

  function setOn(v, announce) {
    on = v;
    try { window.localStorage.setItem(KEY, v ? "1" : "0"); } catch (e) { /* mode privat */ }
    left = EVERY;
    if (announce) toast(v ? "Perbarui otomatis aktif: foto diperbarui tiap " + EVERY + " detik" : "Perbarui otomatis dimatikan");
    if (v) loadAll();
    paint();
  }

  // Satu detak per detik: hitung mundur, lalu ambil foto. Tidak berjalan saat tab disembunyikan.
  tick = setInterval(function () {
    if (!on || busy || blocked || document.hidden) return;
    left -= 1;
    if (left <= 0) loadAll(); else paint();
  }, 1000);

  if (sw) {
    sw.addEventListener("click", function () { setOn(!on, true); });
    try { on = window.localStorage.getItem(KEY) === "1"; } catch (e) { on = false; }
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && on && lastAt && (Date.now() - lastAt) / 1000 >= EVERY) loadAll();
    paint();
  });
  loadAll();
  paint();
})();
