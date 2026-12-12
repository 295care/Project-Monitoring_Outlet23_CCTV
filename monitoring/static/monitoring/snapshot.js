/* Foto cuplikan kamera di detail site (uji coba).
   Foto diambil satu per satu (bukan serentak) supaya NVR tidak dibanjiri login,
   dan kalau login ditolak, sisa kanal tidak dicoba lagi. */
(function () {
  "use strict";
  var imgs = Array.prototype.slice.call(document.querySelectorAll("img[data-snap]"));
  if (!imgs.length) return;
  var auto = document.getElementById("snap-auto");
  var busy = false, timer = null;

  function msg(img, text) {
    var m = img.parentNode.querySelector(".snap-msg");
    if (!m) return;
    m.textContent = text || "";
    m.hidden = !text;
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
    if (busy || document.hidden) return;
    busy = true;
    var i = 0;
    (function next() {
      if (i >= imgs.length) { busy = false; return; }
      loadOne(imgs[i++]).then(function (status) {
        if (status === 401 || status === 403 || status === 503) {
          // Masalah akun/izin berlaku untuk semua kanal: tampilkan pesan yang sama, berhenti.
          var text = imgs[i - 1].parentNode.querySelector(".snap-msg").textContent;
          for (; i < imgs.length; i++) if (!imgs[i].parentNode.classList.contains("has")) msg(imgs[i], text);
          if (auto) { auto.checked = false; stop(); }
          busy = false;
          return;
        }
        next();
      });
    })();
  }

  function stop() { if (timer) { clearInterval(timer); timer = null; } }

  if (auto) auto.addEventListener("change", function () {
    stop();
    if (auto.checked) { loadAll(); timer = setInterval(loadAll, 10000); }
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && auto && auto.checked) loadAll();
  });
  loadAll();
})();
