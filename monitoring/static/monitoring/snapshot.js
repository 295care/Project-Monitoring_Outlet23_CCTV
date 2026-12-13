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
        var url = URL.createObjectURL(b), pre = new Image();
        pre.src = url;
        var ready = pre.decode ? pre.decode() : new Promise(function (ok) { pre.onload = ok; });
        // Tukar setelah foto siap supaya tidak ada kedip saat diperbarui.
        return ready.catch(function () {}).then(function () {
          var old = img.src;
          img.src = url;
          img.parentNode.classList.add("has");
          if (old && old.indexOf("blob:") === 0) URL.revokeObjectURL(old);
          msg(img, "");
          return r.status;
        });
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

  // --- Foto diperbesar (lightbox): klik foto, panah kiri/kanan pindah kanal, Esc tutup ---
  var box = null, cur = -1, hdUrl = null;
  // Live view (uji coba): satu kamera, berhenti sendiri setelah LIVE_MAX detik.
  var LIVE_MAX = 180, live = null, liveLeft = 0, liveTick = null;

  function camLabel(img) {
    var cam = img.closest(".cam"), t = cam && cam.querySelector(".t");
    if (!t) return img.alt;
    var ch = t.querySelector("b"), nm = t.querySelector("span");
    return (ch ? ch.textContent.trim() : "") + (nm && nm.textContent.trim() !== "—" ? " · " + nm.textContent.trim() : "");
  }

  function buildBox() {
    box = document.createElement("dialog");
    box.className = "lightbox";
    box.setAttribute("aria-label", "Foto kamera diperbesar");
    box.innerHTML =
      '<div class="lb-top"><b class="lb-title m"></b><span class="lb-state tiny muted"></span>' +
      '<span class="lb-tools"><button type="button" class="btn small primary lb-live" hidden>▶ Live</button>' +
      '<button type="button" class="btn small lb-refresh">⟳ Perbarui</button>' +
      '<button type="button" class="btn small lb-close" aria-label="Tutup">✕</button></span></div>' +
      '<div class="lb-stage"><button type="button" class="lb-nav prev" aria-label="Kanal sebelumnya">‹</button>' +
      '<img alt=""><video class="lb-video" muted playsinline hidden></video><button type="button" class="lb-nav next" aria-label="Kanal berikutnya">›</button></div>' +
      '<div class="lb-hint tiny muted">← → pindah kanal · Esc tutup</div>';
    document.body.appendChild(box);
    box.querySelector(".lb-close").addEventListener("click", closeBox);
    box.addEventListener("cancel", function (e) { e.preventDefault(); closeBox(); });  // Esc
    box.querySelector(".lb-refresh").addEventListener("click", function () { loadHd(true); });
    box.querySelector(".lb-live").addEventListener("click", function () {
      if (!live) return startLive();
      stopLive("Live dihentikan");
      loadHd(false);  // kembali ke foto resolusi penuh
    });
    box.querySelector(".prev").addEventListener("click", function () { step(-1); });
    box.querySelector(".next").addEventListener("click", function () { step(1); });
    box.addEventListener("click", function (e) { if (e.target === box || e.target.classList.contains("lb-stage")) closeBox(); });
    box.addEventListener("keydown", function (e) {
      if (e.key === "ArrowLeft") { e.preventDefault(); step(-1); }
      if (e.key === "ArrowRight") { e.preventDefault(); step(1); }
    });
    var x0 = null;
    box.addEventListener("touchstart", function (e) { x0 = e.touches[0].clientX; }, { passive: true });
    box.addEventListener("touchend", function (e) {
      if (x0 === null) return;
      var dx = e.changedTouches[0].clientX - x0; x0 = null;
      if (Math.abs(dx) > 50) step(dx < 0 ? 1 : -1);
    });
    box.addEventListener("close", function () {
      stopLive();
      if (hdUrl) { URL.revokeObjectURL(hdUrl); hdUrl = null; }
      box.querySelector("img").removeAttribute("src");
    });
  }

  // Tutup dengan animasi singkat (memudar + mengecil), lalu benar-benar ditutup.
  function closeBox() {
    if (!box.open || box.classList.contains("closing")) return;
    box.classList.add("closing");
    var done = function () { box.classList.remove("closing"); if (box.open) box.close(); };
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return done();
    setTimeout(done, 170);
  }

  function slide(el, cls) {
    el.classList.remove("in-left", "in-right"); void el.offsetWidth; el.classList.add(cls);
  }

  function available() { return imgs.filter(function (im) { return im.parentNode.classList.contains("has"); }); }

  function step(d) {
    var list = available();
    if (list.length < 2) return;
    var i = list.indexOf(imgs[cur]);
    show(imgs.indexOf(list[(i + d + list.length) % list.length]), d > 0 ? "in-right" : "in-left");
  }

  function loadHd(force) {
    var img = imgs[cur], state = box.querySelector(".lb-state"), want = cur;
    state.textContent = "Memuat foto resolusi penuh…";
    fetch(img.getAttribute("data-snap") + "?hd=1&t=" + Date.now(), { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(); return r.blob(); })
      .then(function (b) {
        if (want !== cur || !box.open) return;
        var url = URL.createObjectURL(b);
        // Siapkan (decode) foto baru di belakang layar dulu, baru ditukar: tidak ada frame kosong/kedip.
        var pre = new Image();
        pre.src = url;
        var ready = pre.decode ? pre.decode() : new Promise(function (ok) { pre.onload = ok; });
        return ready.catch(function () {}).then(function () {
          if (want !== cur || !box.open) { URL.revokeObjectURL(url); return; }
          var old = hdUrl;
          hdUrl = url;
          box.querySelector("img").src = url;
          if (old) URL.revokeObjectURL(old);
          state.textContent = "Resolusi penuh · " + hhmmss(new Date());
        });
      })
      .catch(function () { if (want === cur) state.textContent = force ? "Gagal memuat, coba lagi" : "Menampilkan foto kecil (resolusi penuh tidak tersedia)"; });
  }

  function mmss(n) { return Math.floor(n / 60) + ":" + (n % 60 < 10 ? "0" : "") + (n % 60); }

  function paintLive(text) {
    var btn = box.querySelector(".lb-live");
    btn.textContent = live ? "■ Stop live" : "▶ Live";
    btn.classList.toggle("primary", !live);
    box.querySelector(".lb-refresh").hidden = !!live;
    if (text !== undefined) box.querySelector(".lb-state").textContent = text;
  }

  function stopLive(text) {
    clearInterval(liveTick); liveTick = null;
    if (live) { live.stop(); live = null; }
    if (!box) return;
    var v = box.querySelector(".lb-video"), big = box.querySelector("img");
    v.hidden = true; big.hidden = false;
    paintLive(text);
  }

  // Mode live lewat port web: foto sub-stream (kecil) diambil terus, bukan video.
  // Dua permintaan berjalan bergantian supaya waktu tunggu NVR tertutup: sekitar 4-5 foto per detik.
  // Foto yang datang terlambat (lebih lama dari yang sudah tampil) dibuang.
  var LIVE_LANES = 2, LIVE_GAP = 400;
  function webLive(img, onState) {
    var stopped = false, fails = 0, frames = 0, t0 = Date.now(), big = box.querySelector("img"),
        timers = [], seq = 0, shown = 0;
    function next(lane) {
      if (stopped) return;
      var started = Date.now(), mine = ++seq;
      fetch(img.getAttribute("data-snap") + "?live=1&t=" + started + "-" + lane, { credentials: "same-origin", cache: "no-store" })
        .then(function (r) {
          if (r.status === 401 || r.status === 403 || r.status === 503) { var e = new Error("akun"); e.fatal = true; throw e; }
          if (!r.ok) throw new Error();
          return r.blob();
        })
        .then(function (b) {
          var url = URL.createObjectURL(b), pre = new Image();
          pre.src = url;
          return (pre.decode ? pre.decode() : Promise.resolve()).catch(function () {}).then(function () {
            if (stopped || mine < shown) { URL.revokeObjectURL(url); return; }
            shown = mine;
            var old = hdUrl; hdUrl = url; big.src = url;
            if (old) URL.revokeObjectURL(old);
            fails = 0; frames += 1;
            onState("frame", (frames / Math.max(1, (Date.now() - t0) / 1000)).toFixed(1));
          });
        })
        .catch(function (e) {
          if (stopped) return;
          fails += 1;
          if (e && e.fatal) { stopped = true; return onState("error", "Akun monitor bermasalah"); }
          if (fails >= 4) { stopped = true; return onState("error", "Kamera tidak merespons"); }
        })
        .then(function () {
          if (stopped) return;
          timers[lane] = setTimeout(function () { next(lane); }, Math.max(0, LIVE_GAP - (Date.now() - started)));
        });
    }
    onState("connecting");
    next(0);
    // Jalur kedua mulai setengah langkah kemudian supaya foto datang merata.
    timers[1] = setTimeout(function () { for (var l = 1; l < LIVE_LANES; l++) next(l); }, LIVE_GAP / 2);
    return { stop: function () { stopped = true; timers.forEach(clearTimeout); } };
  }

  function startLive() {
    var img = imgs[cur], src = img.getAttribute("data-live");
    if (src && img.getAttribute("data-live-mode") === "web") {
      var want0 = cur, fps = "";
      liveLeft = LIVE_MAX;
      live = webLive(img, function (kind, text) {
        if (want0 !== cur || !live) return;
        if (kind === "connecting") paintLive("Menyambung ke kamera…");
        else if (kind === "frame") { fps = text; paintLive("● Live (±" + fps + " foto/dtk) · berhenti otomatis " + mmss(liveLeft)); }
        else if (kind === "error") { live.stop(); live = null; stopLive(text + " · live dihentikan"); }
      });
      paintLive("Menyambung ke kamera…");
      liveTick = setInterval(function () {
        liveLeft -= 1;
        if (liveLeft <= 0) return stopLive("Live berhenti otomatis setelah " + (LIVE_MAX / 60) + " menit. Klik ▶ Live untuk menonton lagi.");
        if (fps) box.querySelector(".lb-state").textContent = "● Live (±" + fps + " foto/dtk) · berhenti otomatis " + mmss(liveLeft);
      }, 1000);
      return;
    }
    if (!src || !window.Outlet23Live || !window.Outlet23Live.supported) return;
    var v = box.querySelector(".lb-video"), big = box.querySelector("img"), want = cur;
    liveLeft = LIVE_MAX;
    live = window.Outlet23Live.start(v, src, function (kind, text) {
      if (want !== cur) return;
      if (kind === "connecting") paintLive("Menyambung ke kamera…");
      else if (kind === "playing") {
        v.hidden = false; big.hidden = true;
        paintLive("● Live · berhenti otomatis " + mmss(liveLeft));
      } else if (kind === "error") { live = null; stopLive(text + " · menampilkan foto"); }
    });
    paintLive("Menyambung ke kamera…");
    liveTick = setInterval(function () {
      liveLeft -= 1;
      if (liveLeft <= 0) return stopLive("Live berhenti otomatis setelah " + (LIVE_MAX / 60) + " menit. Klik ▶ Live untuk menonton lagi.");
      if (!v.hidden) box.querySelector(".lb-state").textContent = "● Live · berhenti otomatis " + mmss(liveLeft);
    }, 1000);
  }

  function show(i, anim) {
    if (!box) buildBox();
    stopLive();
    cur = i;
    var img = imgs[i];
    box.querySelector(".lb-title").textContent = camLabel(img);
    var big = box.querySelector("img");
    big.src = img.src;  // tampilkan foto kecil dulu, lalu ganti resolusi penuh
    big.alt = img.alt;
    if (anim) slide(big, anim);
    var many = available().length > 1;
    box.querySelectorAll(".lb-nav").forEach(function (b) { b.hidden = !many; });
    var canLive = !!img.getAttribute("data-live") &&
      (img.getAttribute("data-live-mode") === "web" || (!!window.Outlet23Live && window.Outlet23Live.supported));
    box.querySelector(".lb-live").hidden = !canLive;
    if (!box.open) box.showModal();
    loadHd(false);
  }

  imgs.forEach(function (img, i) {
    var wrap = img.parentNode;
    wrap.setAttribute("tabindex", "0");
    wrap.setAttribute("role", "button");
    wrap.setAttribute("aria-label", "Perbesar " + img.alt);
    function open() { if (wrap.classList.contains("has")) show(i); }
    wrap.addEventListener("click", open);
    wrap.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
  });

  if (sw) {
    sw.addEventListener("click", function () { setOn(!on, true); });
    try { on = window.localStorage.getItem(KEY) === "1"; } catch (e) { on = false; }
  }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden && live) stopLive("Live dihentikan karena tab ditinggal");
    if (!document.hidden && on && lastAt && (Date.now() - lastAt) / 1000 >= EVERY) loadAll();
    paint();
  });
  loadAll();
  paint();
})();
