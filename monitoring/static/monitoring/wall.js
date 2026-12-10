(function () {
  "use strict";
  var N = window.NOC, el = N.el;
  var $ = function (id) { return document.getElementById(id); };
  var data = null;

  function render(ok, err) {
    if (!data) return;
    var c = data.counts, th = data.thresholds;
    $("n-offline").textContent = c.offline;
    $("n-online").textContent = c.online;
    $("n-total").textContent = c.total;
    $("pct").textContent = String(c.online_pct).replace(".", ",");
    $("n-unknown").textContent = c.unknown;
    $("hdr").classList.toggle("alarm", c.offline > 0);

    var off = data.sites.filter(function (s) { return s.status === "offline"; }).sort(function (a, b) {
      var am = a.duration_min === null ? -1 : a.duration_min, bm = b.duration_min === null ? -1 : b.duration_min;
      return bm - am || a.router - b.router;
    });
    var tbody = $("rows");
    tbody.replaceChildren.apply(tbody, off.map(function (s) {
      return el("tr", null, [
        el("th", { scope: "row", text: s.name }),
        el("td", { cls: "m", text: String(s.router) }),
        el("td", { cls: "m" + (s.sn ? "" : " faint"), style: "font-size:20px", text: s.sn || "belum diisi" }),
        el("td", { cls: "m", text: s.since_label || "—" }),
        el("td", { cls: "m " + N.durClass(s.duration_min, th), text: N.durText(s.duration_min) })
      ]);
    }));
    $("wall-table").hidden = off.length === 0;
    $("calm").hidden = off.length > 0;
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
    if (last) $("fresh-text").textContent = "Data Prometheus " + (last.checked_label || "–") + " WIB · refresh " + left + " dtk" +
      (last.source === "sample" ? " · DATA CONTOH" : "");
  });
})();
