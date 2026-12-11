/* Utilitas bersama dashboard dan mode TV. Semua teks dimasukkan lewat
   textContent, tidak pernah lewat innerHTML, supaya data inventaris aman. */
(function () {
  "use strict";

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "text") node.textContent = v;
        else if (k === "cls") node.className = v;
        else node.setAttribute(k, v === true ? "" : v);
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  function pad(n) { return String(n).padStart(2, "0"); }

  function durText(m) {
    if (m === null || m === undefined) return "—";
    if (m < 60) return m + " mnt";
    if (m < 1440) return Math.floor(m / 60) + " j " + pad(m % 60) + " mnt";
    return Math.floor(m / 1440) + " hr " + Math.floor((m % 1440) / 60) + " j";
  }

  function durClass(m, th) {
    if (m === null || m === undefined) return "faint";
    if (m >= th.crit) return "crit";
    if (m >= th.warn) return "warn";
    return "";
  }

  function wibClock(date, withSeconds) {
    var parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    }).formatToParts(date);
    var get = function (t) { return parts.find(function (p) { return p.type === t; }).value; };
    return get("hour") + "." + get("minute") + (withSeconds ? "." + get("second") : "");
  }

  function ageText(seconds) {
    if (seconds < 60) return seconds + " dtk lalu";
    return Math.floor(seconds / 60) + " mnt lalu";
  }

  /* Ambil status berkala dan jalankan hitung mundur. onData(data, ok, errText) */
  function poll(onData, onTick) {
    var per = 30, left = 0, last = null, failed = false;
    function load() {
      fetch(window.STATUS_URL, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) {
          if (r.status === 403 || r.redirected) { window.location.reload(); throw new Error("sesi berakhir"); }
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (data) {
          failed = false; last = data; per = data.refresh_seconds || 30; left = per;
          onData(data, true, "");
        })
        .catch(function (e) {
          failed = true; left = per;
          onData(last, false, "Dashboard gagal memuat data (" + e.message + ").");
        });
    }
    setInterval(function () {
      left -= 1;
      if (left <= 0) { left = per; load(); }
      if (onTick) onTick(left, last, failed);
    }, 1000);
    load();
    return { refresh: load };
  }

  window.NOC = { el: el, durText: durText, durClass: durClass, wibClock: wibClock, ageText: ageText, poll: poll };
})();
