(function () {
  "use strict";
  var N = window.NOC, el = N.el;
  var LIMIT = 25;
  var state = { filter: null, view: "table", q: "", showAll: false };
  var data = null;
  var $ = function (id) { return document.getElementById(id); };
  var RANK = { offline: 0, unknown: 1, online: 2, inactive: 3 };
  var TITLES = { offline: "Outlet offline", online: "Outlet online", unknown: "Belum terverifikasi", all: "Semua site" };

  function matches(s, q) {
    if (!q) return true;
    if (s.name.toLowerCase().indexOf(q) >= 0) return true;
    if (String(s.router) === q || ("router " + s.router).indexOf(q) >= 0 || ("r" + s.router) === q) return true;
    if (s.sn && s.sn.toLowerCase().indexOf(q) >= 0) return true;
    if (s.target.indexOf(q) >= 0) return true;
    return s.site_id.toLowerCase().indexOf(q) >= 0;
  }

  function sortSites(a, b) {
    var r = RANK[a.status] - RANK[b.status];
    if (r) return r;
    if (a.status === "offline") {
      // gangguan terlama di atas; yang jam mulainya belum diketahui di bawahnya
      var am = a.duration_min === null ? -1 : a.duration_min, bm = b.duration_min === null ? -1 : b.duration_min;
      if (am !== bm) return bm - am;
    }
    return a.router - b.router;
  }

  function statusCell(s) {
    var badge;
    if (s.status === "offline") badge = el("span", { cls: "st-off", text: "OFFLINE" });
    else if (s.status === "online") badge = el("span", { cls: "st-on", text: "ONLINE" });
    else if (s.status === "unknown") badge = el("span", { cls: "st-unk", text: "BELUM TERVERIFIKASI" });
    else badge = el("span", { cls: "st-ina", text: "NONAKTIF" });
    return el("td", null, [badge, el("div", { cls: "tiny muted", style: "margin-top:3px", text: s.reason })]);
  }

  function camCell(s) {
    if (s.cams === null) return el("td", null, [el("span", { cls: "m faint", text: "—" }), el("div", { cls: "tiny muted", text: "belum diisi" })]);
    var txt = s.cap ? s.cams + "/" + s.cap : String(s.cams);
    return el("td", null, [
      el("span", { cls: "m" + (s.near_full ? " warn" : ""), text: txt }),
      s.near_full ? el("div", { cls: "tiny muted", text: s.cams >= s.cap ? "kanal penuh" : "hampir penuh" }) : null
    ]);
  }

  function playIcon() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", "11"); svg.setAttribute("height", "11");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("fill", "#d4e6ff"); svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M6 4l14 8-14 8z");
    svg.appendChild(path);
    return svg;
  }

  function row(s, th) {
    var name = el("th", { scope: "row" }, [
      el("div", { text: s.name }),
      el("div", { cls: "m tiny muted", style: "font-weight:400", text: s.site_id + " · " + s.target + (s.dup_name ? " · nama ganda" : "") })
    ]);
    var sn = el("td", null, [el("span", { cls: "m small" + (s.sn ? "" : " warn"), text: s.sn || "belum diisi" })]);
    var dur = el("td", null, [el("span", { cls: "m " + N.durClass(s.duration_min, th), text: N.durText(s.duration_min) })]);
    var action = s.live_view_url
      ? el("a", { cls: "live", href: s.live_view_url, target: "_blank", rel: "noopener noreferrer", "aria-label": "Live View " + s.name }, [playIcon(), "Live View"])
      : el("span", { cls: "faint", text: "—" });
    return el("tr", null, [
      name,
      el("td", { cls: "m", style: "font-size:14px;font-weight:500", text: String(s.router) }),
      statusCell(s), camCell(s), sn,
      el("td", { cls: "m", text: s.since_label || "—" }),
      dur,
      el("td", null, [action])
    ]);
  }

  function targetNote(t) {
    if (!t || data.source === "sample") return "";
    var groups = Object.keys(t.by_group || {}).sort().map(function (g) { return t.by_group[g] + " " + g; });
    return " · " + t.total + " target di Prometheus" + (groups.length ? " (" + groups.join(", ") + ")" : "") +
      (t.unmatched ? ", " + t.unmatched + " belum ada di inventaris" : "");
  }

  function render() {
    if (!data) return;
    var c = data.counts, th = data.thresholds;
    $("n-offline").textContent = c.offline;
    $("n-online").textContent = c.online;
    $("n-total").textContent = c.total;
    $("n-unknown").textContent = c.unknown;
    $("pct").textContent = String(c.online_pct).replace(".", ",");
    $("scope-total").textContent = c.total;
    $("source-note").textContent = (data.source === "sample" ? "status dari DATA CONTOH" : "status dari Prometheus") +
      (c.inactive ? " · " + c.inactive + " site nonaktif tidak dihitung" : "") + targetNote(data.targets);
    $("card-offline").classList.toggle("hot", c.offline > 0);
    $("off-note").textContent = c.offline > 0 ? "Probe berjalan, web NVR gagal merespons" : "Tidak ada gangguan";
    $("hdr").classList.toggle("alarm", c.offline > 0);
    $("hdr-alarm").hidden = c.offline === 0;
    $("hdr-alarm").textContent = c.offline + " GANGGUAN AKTIF";
    $("hdr-calm").hidden = !(c.offline === 0 && c.unknown === 0);
    $("check-time").textContent = data.checked_label || "–";
    document.querySelectorAll(".t-warn").forEach(function (n) { n.textContent = th.warn; });
    document.querySelectorAll(".t-crit").forEach(function (n) { n.textContent = th.crit; });

    if (state.filter === null) state.filter = c.offline > 0 ? "offline" : "all";
    ["offline", "online", "unknown"].forEach(function (f) {
      $("card-" + f).setAttribute("aria-pressed", String(state.filter === f));
    });

    var q = state.q.trim().toLowerCase();
    var scope = data.sites.filter(function (s) { return matches(s, q); });
    var match = scope.filter(function (s) { return state.filter === "all" || s.status === state.filter; }).sort(sortSites);

    $("tbl-name").textContent = TITLES[state.filter];
    $("result-text").textContent = match.length + " site" + (q ? " cocok dengan “" + state.q.trim() + "”" : "");
    $("show-all-status").hidden = state.filter === "all";

    var tbody = $("rows");
    tbody.replaceChildren.apply(tbody, (state.showAll ? match : match.slice(0, LIMIT)).map(function (s) { return row(s, th); }));
    $("no-rows").hidden = match.length > 0;
    $("more").hidden = state.showAll || match.length <= LIMIT;
    $("more").textContent = "Tampilkan semua " + match.length + " baris";

    var tiles = $("tiles");
    tiles.replaceChildren.apply(tiles, scope.slice().sort(function (a, b) { return a.router - b.router; }).map(function (s) {
      return el("div", { cls: "tile " + s.status, title: s.name + " · router " + s.router + " · " + s.reason }, [
        el("b", { cls: "m", text: String(s.router) }), el("span", { text: s.name })
      ]);
    }));
    $("table-view").hidden = state.view !== "table";
    $("grid-view").hidden = state.view !== "grid";

    var rec = $("recovered");
    rec.replaceChildren.apply(rec, data.recovered.length ? data.recovered.map(function (x) {
      return el("li", null, [
        el("span", { style: "font-weight:500" }, [x.name + " ", el("span", { cls: "m muted small", text: "R" + x.router })]),
        el("span", { cls: "m", style: "color:#4fd18b", text: x.at_label }),
        el("span", { cls: "full" }, ["Gangguan ", el("span", { cls: "m", text: N.durText(x.duration_min) }),
          " · mulai ", el("span", { cls: "m", text: x.from_label }),
          x.sn ? " · SN " : "", x.sn ? el("span", { cls: "m", text: x.sn }) : null])
      ]);
    }) : [el("li", { cls: "muted small", text: "Belum ada outlet yang pulih hari ini." })]);

    var nf = $("near-full");
    nf.replaceChildren.apply(nf, data.near_full.length ? data.near_full.map(function (k) {
      return el("li", { style: "font-size:13px" }, [
        el("span", null, [k.name + " ", el("span", { cls: "m muted small", text: "R" + k.router })]),
        el("span", { cls: "m warn", text: k.cams + "/" + k.cap + " ch" }),
        el("span", { cls: "full m", text: "SN " + (k.sn || "belum diisi") })
      ]);
    }) : [el("li", { cls: "muted small", text: "Tidak ada NVR yang kanalnya penuh." })]);
  }

  function setBanner(ok, err) {
    var down = !ok || (data && !data.reachable);
    $("banner").hidden = !down;
    $("main").classList.toggle("dim", down);
    if (down) {
      var when = data && data.checked_label ? "Data terakhir berhasil diambil " + data.checked_label + " WIB. " : "";
      $("banner-text").textContent = when + (err || (data && data.error) || "") + " Angka di bawah belum tentu sesuai kondisi saat ini.";
    }
  }

  N.poll(function (d, ok, err) {
    if (d) data = d;
    render();
    setBanner(ok, err);
  }, function (left, last, failed) {
    var f = $("fresh");
    var down = failed || (last && !last.reachable);
    f.classList.toggle("bad", !!down);
    if (!last) return;
    var age = last.checked_at ? Math.max(0, Math.round((Date.now() - Date.parse(last.checked_at)) / 1000)) : null;
    $("fresh-text").textContent = down
      ? "Data tidak segar" + (age !== null ? " · " + N.ageText(age) : "") + " · coba lagi " + left + " dtk"
      : "Data segar · refresh " + left + " dtk";
  });

  document.querySelectorAll(".card[data-filter]").forEach(function (b) {
    b.addEventListener("click", function () {
      var f = b.getAttribute("data-filter");
      state.filter = state.filter === f ? "all" : f;
      state.showAll = false;
      render();
    });
  });
  $("show-all-status").addEventListener("click", function () { state.filter = "all"; render(); });
  $("more").addEventListener("click", function () { state.showAll = true; render(); });
  $("q").addEventListener("input", function (e) { state.q = e.target.value; state.showAll = false; render(); });
  document.querySelectorAll("[data-view]").forEach(function (b) {
    b.addEventListener("click", function () {
      state.view = b.getAttribute("data-view");
      document.querySelectorAll("[data-view]").forEach(function (x) { x.setAttribute("aria-pressed", String(x === b)); });
      render();
    });
  });
})();
