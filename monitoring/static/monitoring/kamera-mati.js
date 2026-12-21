/* Kamera mati: tombol "Putar 30 detik terakhir".
   Rekaman diambil server dari HDD NVR hanya saat tombol diklik (bisa 10-40 detik lewat internet outlet),
   lalu diputar di kartu kanal menggantikan gambar terakhir. */
(function () {
  "use strict";
  var WAIT = 5000, TRIES = 14;

  function setup(btn) {
    var card = btn.closest(".cam");
    var snap = card && card.querySelector(".snap");
    var video = snap && snap.querySelector(".clip-video");
    var msg = card.querySelector(".clip-msg");
    if (!video) return;
    // Jangan membuka foto besar (snapshot.js) saat kontrol video diklik.
    video.addEventListener("click", function (e) { e.stopPropagation(); });
    var loaded = false, busy = false;

    function say(text, bad) {
      msg.textContent = text || "";
      msg.classList.toggle("bad", !!bad);
    }

    function show(blob, start, end) {
      video.src = URL.createObjectURL(blob);
      video.hidden = false;
      snap.classList.add("playing");
      loaded = true;
      btn.textContent = "↻ Putar lagi";
      say(start ? "Rekaman " + start + "–" + (end || "") + " WIB" : "");
      var p = video.play();
      if (p && p.catch) p.catch(function () {});
    }

    function load(tries) {
      return fetch(btn.dataset.clip, { credentials: "same-origin" }).then(function (r) {
        if (r.ok) {
          var start = r.headers.get("X-Clip-Start"), end = r.headers.get("X-Clip-End");
          return r.blob().then(function (b) { show(b, start, end); });
        }
        if (r.status === 409 && tries > 0) {   // klik lain sedang mengambil rekaman yang sama
          return new Promise(function (ok) { setTimeout(ok, WAIT); }).then(function () { return load(tries - 1); });
        }
        return r.text().then(function (t) { say((t || "Rekaman tidak tersedia").slice(0, 220), true); });
      }).catch(function () { say("Gagal menghubungi server, coba lagi", true); });
    }

    btn.addEventListener("click", function () {
      if (loaded) { video.currentTime = 0; video.play(); return; }
      if (busy) return;
      busy = true;
      btn.disabled = true;
      say("Mengambil rekaman dari NVR… bisa 10–40 detik");
      load(TRIES).then(function () { busy = false; btn.disabled = false; });
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll(".clip-btn[data-clip]"), setup);
})();
