(function () {
  "use strict";
  var N = window.NOC, el = N.el;
  var $ = function (id) { return document.getElementById(id); };
  var data = null, prevOff = null, prevCam = null;
  function setNum(id, v) {
    var n = $(id), t = String(v);
    if (n.textContent !== t && n.textContent !== "–") { n.classList.remove("bump"); void n.offsetWidth; n.classList.add("bump"); }
    n.textContent = t;
  }

  function render(ok, err) {
    if (!data) return;
    var c = data.counts, th = data.thresholds;
    setNum("n-offline", c.offline);
    setNum("n-online", c.online);
    setNum("n-total", c.total);
    $("pct").textContent = String(c.online_pct).replace(".", ",");
    setNum("n-unknown", c.unknown);
    setNum("n-setup", (c.not_installed || 0) + (c.needs_check || 0));
    $("hdr").classList.toggle("alarm", c.offline > 0);

    var off = data.sites.filter(function (s) { return s.status === "offline"; }).sort(function (a, b) {
      var am = a.duration_min === null ? -1 : a.duration_min, bm = b.duration_min === null ? -1 : b.duration_min;
      return bm - am || a.router - b.router;
    });
    var tbody = $("rows");
    var nowOff = {};
    tbody.replaceChildren.apply(tbody, off.map(function (s) {
      nowOff[s.pk] = true;
      return el("tr", prevOff && !prevOff[s.pk] ? { cls: "chg" } : null, [
        el("th", { scope: "row", text: s.name }),
        el("td", { cls: "m", text: String(s.router) }),
        el("td", { cls: "m" + (s.sn ? "" : " faint"), style: "font-size:20px", text: s.sn || "belum diisi" }),
        el("td", { cls: "m", text: s.since_label || "—" }),
        el("td", { cls: "m " + N.durClass(s.duration_min, th), text: N.durText(s.duration_min) })
      ]);
    }));
    prevOff = nowOff;
    $("wall-table").hidden = off.length === 0;
    $("calm").hidden = off.length > 0;

    // Kamera bermasalah: NVR online tetapi ada kamera terpakai yang mati.
    var now = Date.now();
    var cam = data.sites.filter(function (s) { return s.status === "online" && s.cam_issue; }).map(function (s) {
      return { s: s, min: Math.max(0, Math.round((now - Date.parse(s.cam_issue.since)) / 60000)) };
    }).sort(function (a, b) { return b.min - a.min || a.s.router - b.s.router; });
    var nowCam = {};
    var crows = $("cam-rows");
    crows.replaceChildren.apply(crows, cam.map(function (x) {
      var s = x.s, d = new Date(s.cam_issue.since);
      nowCam[s.pk] = true;
      return el("tr", prevCam && !prevCam[s.pk] ? { cls: "chg" } : null, [
        el("th", { scope: "row", text: s.name }),
        el("td", { cls: "m", text: String(s.router) }),
        el("td", null, [el("span", { cls: "m", text: s.cam_issue.down + "/" + s.cam_issue.total }),
          el("div", { cls: "cam-ch", text: s.cam_issue.channels })]),
        el("td", { cls: "m", text: N.wibClock(d, false) }),
        el("td", { cls: "m " + N.durClass(x.min, th), text: N.durText(x.min) })
      ]);
    }));
    prevCam = nowCam;
    $("cam-sec").hidden = cam.length === 0;
    $("cam-line").hidden = cam.length === 0;
    $("n-cam").textContent = String(cam.length);
    $("recovered-line").textContent = data.recovered.length
      ? "Pulih hari ini: " + data.recovered.slice(0, 4).map(function (x) { return x.name + " " + x.at_label; }).join(" · ")
      : "";
    var down = !ok || !data.reachable;
    $("banner").hidden = !down;
    $("main").classList.toggle("dim", down);
    if (down) $("banner-text").textContent = (data.checked_label ? "Data terakhir " + data.checked_label + " WIB. " : "") + (err || data.error || "");
  }

  N.poll(function (d, ok, err) { if (d) data = d; render(ok, err); }, function (left, last) {
    $("clock").textContent = N.wibClock(new Date(), false);
    if (last) $("fresh-text").textContent = "Data " + (last.checked_label || "–") + " WIB · refresh " + left + " dtk" +
      (last.source === "sample" ? " · DATA CONTOH" : "");
  });
})();
