(function () {
  "use strict";
  var N = window.NOC, el = N.el;
  var LIMIT = 25;
  var SORT_KEY = "outlet23.dash.sort";
  var SORTS = ["default:asc", "duration:desc", "duration:asc", "name:asc", "name:desc", "router:asc", "router:desc", "status:asc", "status:desc", "cams:desc", "cams:asc"];
  // Arah pertama saat judul kolom diklik.
  var FIRST_DIR = { name: "asc", router: "asc", status: "asc", duration: "desc", cams: "desc" };
  function loadSort() {
    var v = null;
    try { v = window.localStorage.getItem(SORT_KEY); } catch (e) { v = null; }
    return SORTS.indexOf(v) >= 0 ? v : "default:asc";
  }
  var state = { filter: null, view: "table", q: "", rf: "all", showAll: false, sort: loadSort() };
  var poller = null, editing = null;
  var data = null;
  var prevStatus = null, lastViewKey = null;
  var $ = function (id) { return document.getElementById(id); };
  var RANK = { offline: 0, needs_check: 1, known: 2, unknown: 3, online: 4, not_installed: 5, inactive: 6 };
  var TITLES = { offline: "Outlet offline", known: "Offline diketahui", online: "Outlet online", unknown: "Belum terverifikasi",
    cam: "Kamera bermasalah: NVR online, ada kamera mati",
    rec: "Rekaman bermasalah: hardisk atau kamera yang tidak merekam",
    needs_check: "Perlu dicek: belum pernah online", not_installed: "Belum terpasang", all: "Semua site" };

  function matches(s, q) {
    if (!q) return true;
    if (s.name.toLowerCase().indexOf(q) >= 0) return true;
    if (String(s.router) === q || ("router " + s.router).indexOf(q) >= 0 || ("r" + s.router) === q) return true;
    if (s.sn && s.sn.toLowerCase().indexOf(q) >= 0) return true;
    if (s.target.indexOf(q) >= 0) return true;
    if (s.note && (s.note.text.toLowerCase().indexOf(q) >= 0 || s.note.reason.toLowerCase().indexOf(q) >= 0)) return true;
    return s.site_id.toLowerCase().indexOf(q) >= 0;
  }

  // Kamera bermasalah tetap Online, tetapi diurutkan sebelum Online biasa.
  function recIssue(s) { return !!(s.rec && s.rec.problem); }
  function hddIssue(s) { return !!(s.rec && (s.rec.hdd_bad || s.rec.hdd_weak)); }
  function rank(s) {
    if (hddIssue(s)) return 3.4;
    return s.cam_issue ? 3.5 : recIssue(s) ? 3.6 : RANK[s.status];
  }

  function defaultOrder(a, b) {
    var r = rank(a) - rank(b);
    if (r) return r;
    if (a.status === "offline" || a.status === "known") {
      // gangguan terlama di atas; yang jam mulainya belum diketahui di bawahnya
      var am = a.duration_min === null ? -1 : a.duration_min, bm = b.duration_min === null ? -1 : b.duration_min;
      if (am !== bm) return bm - am;
    }
    if (a.cam_issue && b.cam_issue) {
      var ad = a.cam_issue.down / a.cam_issue.total, bd = b.cam_issue.down / b.cam_issue.total;
      if (ad !== bd) return bd - ad;
    }
    return a.router - b.router;
  }

  function camCount(s) {
    if (s.chan && s.chan.ok) return s.chan.total;
    return s.cams === null || s.cams === undefined ? null : s.cams;
  }

  // Nilai kosong (durasi tidak diketahui, kamera belum diisi) selalu di bawah, apa pun arahnya.
  function byValue(get, dir) {
    return function (a, b) {
      var x = get(a), y = get(b);
      if (x === null && y === null) return defaultOrder(a, b);
      if (x === null) return 1;
      if (y === null) return -1;
      var r = typeof x === "string" ? x.localeCompare(y, "id", { sensitivity: "base", numeric: true }) : x - y;
      if (!r) return a.router - b.router;
      return dir === "desc" ? -r : r;
    };
  }

  function sorter() {
    var p = state.sort.split(":"), key = p[0], dir = p[1];
    if (key === "name") return byValue(function (s) { return s.name; }, dir);
    if (key === "router") return byValue(function (s) { return s.router; }, dir);
    if (key === "status") return byValue(rank, dir);
    if (key === "cams") return byValue(camCount, dir);
    if (key === "duration") return byValue(function (s) { return s.duration_min === null || s.duration_min === undefined ? null : s.duration_min; }, dir);
    return defaultOrder;
  }

  function setSort(v) {
    state.sort = SORTS.indexOf(v) >= 0 ? v : "default:asc";
    try { window.localStorage.setItem(SORT_KEY, state.sort); } catch (e) { /* mode privat */ }
    state.showAll = false;
    render();
  }

  function paintSort() {
    var p = state.sort.split(":");
    $("sort").value = state.sort;
    document.querySelectorAll("th[data-sort]").forEach(function (th) {
      var on = th.getAttribute("data-sort") === p[0];
      th.setAttribute("aria-sort", on ? (p[1] === "desc" ? "descending" : "ascending") : "none");
    });
  }

  function statusCell(s) {
    var badge;
    if (s.status === "offline") badge = el("span", { cls: "st-off", text: "OFFLINE" });
    else if (s.status === "known") badge = el("span", { cls: "st-known", text: "OFFLINE · DIKETAHUI" });
    else if (s.status === "online" && recIssue(s) && (hddIssue(s) || !s.cam_issue)) {
      badge = s.rec.hdd_bad ? el("span", { cls: "st-hdd", text: "HARDISK BERMASALAH", title: "NVR online · hardisk " + s.rec.hdd_title.toLowerCase() })
        : s.rec.hdd_weak ? el("span", { cls: s.rec.hdd_weak.bad ? "st-hdd" : "st-cam", text: s.rec.hdd_weak.bad ? "HARDISK SEGERA GANTI" : "HARDISK MULAI RUSAK", title: "NVR online · " + s.rec.hdd + " · " + s.rec.hdd_weak.title })
        : el("span", { cls: "st-cam", text: "ADA YANG TIDAK MEREKAM", title: "NVR online · " + s.rec.reasons.join(" · ") });
      return el("td", null, [badge, el("div", { cls: "tiny " + (s.cam_issue ? "warn" : "muted"), style: "margin-top:3px", text: s.cam_issue ? s.cam_issue.text : "NVR tetap online" })]);
    }
    else if (s.status === "online" && s.cam_issue) {
      badge = el("span", { cls: "st-cam", text: "KAMERA BERMASALAH", title: "NVR online · " + s.cam_issue.text + ": " + s.cam_issue.channels });
      return el("td", null, [badge, el("div", { cls: "tiny warn", style: "margin-top:3px", text: s.cam_issue.text })]);
    }
    else if (s.status === "online") badge = el("span", { cls: "st-on", text: "ONLINE" });
    else if (s.status === "unknown") badge = el("span", { cls: "st-unk", text: "BELUM TERVERIFIKASI" });
    else if (s.status === "needs_check") badge = el("span", { cls: "st-chk", text: "PERLU DICEK" });
    else if (s.status === "not_installed") badge = el("span", { cls: "st-new", text: "BELUM TERPASANG" });
    else badge = el("span", { cls: "st-ina", text: "NONAKTIF" });
    // Online: cukup badge, detail teknis (HTTP 200) hanya di tooltip.
    if (s.reason) badge.setAttribute("title", s.reason);
    var showReason = s.reason && s.status !== "online";
    return el("td", null, [badge, showReason ? el("div", { cls: "tiny muted", style: "margin-top:3px", text: s.reason }) : null]);
  }

  function rfMatch(s) {
    if (state.rf === "all") return true;
    if (state.rf === "none") return s.status === "offline" && !s.note;
    if (state.rf === "check") return !!(s.issues && s.issues.length);
    if (state.rf === "expired") return !!(s.note && s.note.expired);
    return !!(s.note && s.note.reason_code === state.rf);
  }

  function noteButton(s) {
    if (!(data.can_note && (s.status === "offline" || s.status === "known" || s.status === "needs_check"))) return null;
    var btn = el("button", { type: "button", cls: "btn small", text: s.note ? "Ubah catatan" : "Catat alasan",
      "aria-label": (s.note ? "Ubah catatan " : "Catat alasan offline ") + s.name });
    btn.addEventListener("click", function () { openNote(s); });
    return btn;
  }

  function noteCell(s) {
    if (!s.note) {
      return el("td", { cls: "note-cell" }, [
        el("span", { cls: s.status === "offline" ? "warn small" : "faint", text: s.status === "offline" ? "Belum ada catatan" : "—" })
      ]);
    }
    var n = s.note;
    var cls = n.expired ? "exp" : (n.excluded ? "excl" : "incl");
    var title = (n.expired ? "Tinjau ulang lewat · " : "") + n.reason + (!n.expired && !n.excluded ? " · tetap dihitung Offline" : "");
    return el("td", { cls: "note-cell" }, [
      el("div", { cls: "t1 " + cls, text: title }),
      n.text ? el("div", { text: n.text }) : null,
      el("div", { cls: "tiny " + (n.expired ? "exp" : "muted"), text: n.by + " · " + n.at_label + " · tinjau " + n.review_label })
    ]);
  }

  function actionCell(s) {
    var items = [];
    var btn = noteButton(s);
    if (btn) items.push(btn);
    // Tombol utama: kamera di CMS (live video / foto). Web NVR hanya cadangan, buka tab baru.
    var cu = s.chan ? camUrl(s) : null;
    if (cu) items.push(el("a", { cls: "live cam-main", href: cu, "aria-label": "Lihat kamera " + s.name }, [camIcon(), "Lihat kamera"]));
    if (s.live_view_url) {
      items.push(el("a", { cls: "live web-nvr", href: s.live_view_url, target: "_blank", rel: "noopener noreferrer",
        title: "Buka halaman web NVR di tab baru", "aria-label": "Web NVR " + s.name + " (tab baru)" }, ["Web NVR ↗"]));
    }
    if (!items.length) items.push(el("span", { cls: "faint", text: "—" }));
    return el("td", null, [el("div", { cls: "actions" }, items)]);
  }

  function chanCell(c, url, name) {
    if (!c.ok) {
      var fail = [el("span", { cls: "m warn small", text: "gagal baca" }), el("div", { cls: "tiny muted", text: c.error })];
      // Login ditolak NVR (mis. NVR baru diganti, akun monitor belum ada): Admin bisa login ulang.
      var su = data.can_admin && c.login_failed ? siteUrlFor(url) : null;
      if (su) fail.push(el("a", { cls: "relogin-link", href: su + "#login-nvr", title: "Isi username dan password NVR untuk " + name, text: "Login ulang NVR" }));
      return el("td", null, fail);
    }
    var bar = el("span", { cls: "bar" });
    for (var i = 0; i < c.up; i++) bar.appendChild(el("i"));
    for (var j = 0; j < c.down.length; j++) bar.appendChild(el("i", { cls: "d" }));
    for (var k = 0; k < c.empty; k++) bar.appendChild(el("i", { cls: "e" }));
    var lvl = c.down.length === 0 ? "ok" : (c.up === 0 ? "bad" : "warn");
    var note = c.down.length === 0 ? "semua normal · " + c.checked_label
      : c.down.map(function (d) { return "CH" + d.ch + (d.name ? " " + d.name : ""); }).join(", ") + " mati";
    // Kanal maksimal NVR: 6/6 terpakai dari 8 kanal, 2 kanal kosong (abu-abu, bukan kamera mati).
    var capText = c.capacity ? "dari " + c.capacity + " kanal" + (c.empty ? " · " + c.empty + " kosong" : " · penuh") : "kapasitas kanal belum diketahui";
    var kids = [
      el("span", { cls: "chan " + lvl, title: c.up + " normal, " + c.down.length + " mati, dari " + c.total + " kamera terpakai" + (c.capacity ? " · NVR " + c.capacity + " kanal" : "") }, [bar, el("b", { text: c.up + "/" + c.total })]),
      el("div", { cls: "tiny muted", text: capText }),
      el("div", { cls: "tiny " + (c.down.length ? "warn" : "muted"), text: note })
    ];
    if (c.temp_user) kids.push(el("span", { cls: "temp-badge", text: "akun sementara " + c.temp_user, title: "Dibaca memakai akun sementara karena akun monitor belum bisa dipakai di NVR ini" }));
    if (url) {
      return el("td", null, [el("a", { cls: "chan-link", href: url, title: "Buka foto dan status kamera " + name }, kids)]);
    }
    return el("td", null, kids);
  }

  // Alamat detail site dari tautan kamera (".../?dari=dashboard#kamera" -> ".../?dari=dashboard").
  function siteUrlFor(camLink) {
    return camLink && camLink.indexOf("#kamera") > 0 ? camLink.split("#")[0] : null;
  }

  // Foto kamera: Operator/Admin ke detail site, Viewer ke halaman kamera hanya-lihat.
  function camUrl(s) {
    var u = siteUrl(s);
    if (u) return u + "#kamera";
    return window.CAM_URL ? window.CAM_URL.replace("/0/", "/" + s.pk + "/") : null;
  }

  function siteUrl(s) {
    return data.can_note && window.SITE_URL ? window.SITE_URL.replace("/0/", "/" + s.pk + "/") + "?dari=dashboard" : null;
  }

  function camIcon() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", "12"); svg.setAttribute("height", "12"); svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none"); svg.setAttribute("stroke", "currentColor"); svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round"); svg.setAttribute("stroke-linejoin", "round"); svg.setAttribute("aria-hidden", "true");
    var a = document.createElementNS(ns, "path");
    a.setAttribute("d", "M23 7l-7 5 7 5V7z");
    var b = document.createElementNS(ns, "rect");
    b.setAttribute("x", "1"); b.setAttribute("y", "5"); b.setAttribute("width", "15"); b.setAttribute("height", "14"); b.setAttribute("rx", "2");
    svg.appendChild(a); svg.appendChild(b);
    return svg;
  }

  // NVR baru / lama offline: data kamera sedang diisi otomatis.
  function fillBadge(s) {
    var u = siteUrl(s);
    var attrs = { cls: "fill-badge", text: "data belum lengkap", title: s.fill.text };
    var badge = u ? el("a", Object.assign(attrs, { href: u + "#data-kamera" })) : el("span", attrs);
    return el("div", null, [badge, el("div", { cls: "tiny muted", text: s.fill.label, title: s.fill.text })]);
  }

  // Hardisk dan jumlah kamera yang merekam; penyebabnya hanya ditulis kalau ada masalah.
  function recInfo(r) {
    var kids = [el("span", { cls: r.hdd_weak ? (r.hdd_weak.bad ? "r" : "a") : r.hdd_ok ? "g" : r.hdd_bad ? "r" : "muted", text: r.hdd, title: r.hdd_title })];
    if (r.hdd_weak) kids.push(el("span", { cls: "tiny muted", text: r.hdd_weak.title + " · dibaca " + r.hdd_weak.read_label }));
    if (r.known) kids.push(el("span", { cls: r.ok === r.total ? "g" : r.ok === 0 ? "r" : "a", text: r.ok + "/" + r.total + " merekam" }));
    if (r.known < r.total) kids.push(el("span", { cls: "tiny muted", text: (r.known ? (r.total - r.known) + " kamera" : "rekaman") + " belum bisa dicek" }));
    if (r.problem && r.reasons.length) kids.push(el("span", { cls: "tiny muted", text: r.reasons.join(" · ") }));
    if (r.problem && r.since_label) kids.push(el("span", { cls: "tiny muted", text: "sejak " + r.since_label }));
    return el("div", { cls: "rk" }, kids);
  }

  function camCell(s) {
    var td = camCellBase(s);
    if (s.rec) td.appendChild(recInfo(s.rec));
    if (s.fill) td.appendChild(fillBadge(s));
    return td;
  }

  function camCellBase(s) {
    if (s.chan) return chanCell(s.chan, camUrl(s), s.name);
    if (s.cams === null) return el("td", null, [el("span", { cls: "m faint", text: "—" }), el("div", { cls: "tiny muted", text: "belum diisi" })]);
    var txt = s.cap ? s.cams + "/" + s.cap : String(s.cams);
    return el("td", null, [
      el("span", { cls: "m" + (s.near_full ? " warn" : ""), text: txt }),
      s.near_full ? el("div", { cls: "tiny muted", text: s.cams >= s.cap ? "kanal penuh" : "hampir penuh" }) : null
    ]);
  }

  function issueBadges(s) {
    if (!s.issues || !s.issues.length) return null;
    var shown = s.issues.slice(0, 2).map(function (i) {
      return el("span", { cls: "q-badge " + i.level, title: i.detail, text: i.label });
    });
    var rest = s.issues.slice(2);
    if (rest.length) {
      shown.push(el("span", { cls: "q-badge more", text: "+" + rest.length,
        title: rest.map(function (i) { return i.label + ": " + i.detail; }).join("\n") }));
    }
    return el("span", { cls: "q-badges" }, shown);
  }

  function row(s, th) {
    var name = el("th", { scope: "row" }, [
      el("div", null, [siteUrl(s) ? el("a", { cls: "site-link", href: siteUrl(s), title: "Buka detail site " + s.name, text: s.name }) : s.name, issueBadges(s)]),
      el("div", { cls: "m tiny muted", style: "font-weight:400", text: s.site_id + " · " + s.target })
    ]);
    var sn = el("td", null, [el("span", { cls: "m small" + (s.sn ? "" : " warn"), text: s.sn || "belum diisi" })]);
    var dur = el("td", null, [el("span", { cls: "m " + (s.status === "known" ? "muted" : N.durClass(s.duration_min, th)), text: N.durText(s.duration_min) })]);
    return el("tr", s.level ? { cls: "q-" + s.level } : null, [
      name,
      el("td", { cls: "m", style: "font-size:14px;font-weight:500", text: String(s.router) }),
      statusCell(s), noteCell(s), camCell(s), sn,
      el("td", { cls: "m", text: s.since_label || "—" }),
      dur,
      actionCell(s)
    ]);
  }


  // Animasi ringan: ulang animasi CSS dengan melepas lalu memasang kelas.
  function replay(node, cls) {
    if (!node) return;
    node.classList.remove(cls); void node.offsetWidth; node.classList.add(cls);
  }
  function setNum(id, v) {
    var n = $(id), t = String(v);
    if (n.textContent !== t && n.textContent !== "–") replay(n, "bump");
    n.textContent = t;
  }
  function changed(s) { return prevStatus && prevStatus[s.pk] !== undefined && prevStatus[s.pk] !== s.status; }

  function render() {
    if (!data) return;
    var c = data.counts, th = data.thresholds;
    setNum("n-offline", c.offline);
    setNum("n-known", c.known);
    setNum("n-online", c.online);
    setNum("n-total", c.total);
    setNum("n-unknown", c.unknown);
    setNum("n-cam", c.cam || 0);
    $("card-cam").classList.toggle("hot", (c.cam || 0) > 0);
    setNum("n-rec", c.rec || 0);
    $("card-rec").classList.toggle("hot", (c.rec || 0) > 0);
    var recParts = [];
    if (c.rec_hdd) recParts.push("Hardisk: " + c.rec_hdd + " site");
    if (c.rec_cam) recParts.push("Kamera: " + c.rec_cam + " site");
    $("rec-note").textContent = recParts.join(" · ");
    $("rec-note").hidden = !recParts.length;
    setNum("n-not_installed", c.not_installed || 0);
    // Penjelasan kartu hanya di tooltip (arahkan kursor), supaya kartu ringkas.
    $("card-not_installed").title = (c.needs_check ? c.needs_check + " site lain perlu dicek · " : "") + "Belum pernah online sejak dipantau, tidak dihitung gangguan";
    $("pct").textContent = String(c.online_pct).replace(".", ",");
    $("card-offline").classList.toggle("hot", c.offline > 0);
    $("card-offline").title = c.offline > 0 ? "Web NVR gagal merespons dan belum ada alasan" : "Tidak ada gangguan tanpa alasan";
    $("hdr").classList.toggle("alarm", c.offline > 0);
    $("hdr-alarm").hidden = c.offline === 0;
    $("hdr-alarm").textContent = c.offline + " GANGGUAN AKTIF";
    $("hdr-calm").hidden = !(c.offline === 0 && c.unknown === 0);
    $("check-time").textContent = data.checked_label || "–";
    document.querySelectorAll(".t-warn").forEach(function (n) { n.textContent = th.warn; });
    document.querySelectorAll(".t-crit").forEach(function (n) { n.textContent = th.crit; });

    if (state.filter === null) state.filter = c.offline > 0 ? "offline" : "all";
    fillReasonFilter();
    $("rf-check").textContent = "Perlu dicek data (" + (c.check || 0) + ")";
    ["offline", "known", "online", "cam", "rec", "unknown", "not_installed"].forEach(function (f) {
      $("card-" + f).setAttribute("aria-pressed", String(state.filter === f));
    });

    var q = state.q.trim().toLowerCase();
    var scope = data.sites.filter(function (s) { return matches(s, q); });
    var match = scope.filter(function (s) {
      var inTab = state.filter === "all" || state.rf === "check" || s.status === state.filter || (state.filter === "cam" && !!s.cam_issue) || (state.filter === "rec" && recIssue(s));
      return inTab && rfMatch(s);
    }).sort(sorter());

    $("tbl-name").textContent = state.rf === "check" ? "Perlu dicek data" : TITLES[state.filter];
    $("result-text").textContent = match.length + " site" + (q ? " cocok dengan “" + state.q.trim() + "”" : "");
    var tabCounts = { offline: c.offline, known: c.known, online: c.online, cam: c.cam || 0, rec: c.rec || 0, unknown: c.unknown,
      needs_check: c.needs_check || 0, not_installed: c.not_installed || 0, all: data.sites.length };
    document.querySelectorAll("[data-count]").forEach(function (b) { b.textContent = tabCounts[b.getAttribute("data-count")]; });
    document.querySelectorAll("[data-tab]").forEach(function (b) { b.setAttribute("aria-pressed", String(state.filter === b.getAttribute("data-tab"))); });
    paintSort();

    var tbody = $("rows");
    tbody.replaceChildren.apply(tbody, (state.showAll ? match : match.slice(0, LIMIT)).map(function (s) {
      var tr = row(s, th);
      if (changed(s)) tr.classList.add("chg");
      return tr;
    }));
    $("no-rows").hidden = match.length > 0;
    $("more").hidden = state.showAll || match.length <= LIMIT;
    $("more").textContent = "Tampilkan semua " + match.length + " baris";

    var tiles = $("tiles");
    tiles.replaceChildren.apply(tiles, scope.slice().sort(function (a, b) { return a.router - b.router; }).map(function (s) {
      // Ubin bisa diklik: Operator/Admin ke detail site, Viewer ke halaman kamera hanya-lihat.
      var href = siteUrl(s) || camUrl(s);
      return el(href ? "a" : "div", { cls: "tile " + s.status + (s.cam_issue || recIssue(s) ? " cam" : "") + (changed(s) ? " chg" : ""), href: href, title: s.name + " · router " + s.router + " · " + (s.cam_issue ? "Kamera bermasalah: " + s.cam_issue.text : recIssue(s) ? "Rekaman bermasalah: " + s.rec.hdd + (s.rec.known ? ", " + s.rec.ok + "/" + s.rec.total + " merekam" : "") : (s.note ? s.note.reason : s.reason)) + (href ? " · klik untuk buka detail" : "") }, [
        el("b", { cls: "m", text: String(s.router) }), el("span", { text: s.name })
      ]);
    }));
    $("table-view").hidden = state.view !== "table";
    $("grid-view").hidden = state.view !== "grid";
    var viewKey = [state.view, state.filter, state.rf, state.showAll].join("|");
    if (lastViewKey !== null && viewKey !== lastViewKey) replay($(state.view === "table" ? "table-view" : "grid-view"), "swap-in");
    lastViewKey = viewKey;
    prevStatus = {};
    data.sites.forEach(function (s) { prevStatus[s.pk] = s.status; });

    var rec = $("recovered");
    rec.replaceChildren.apply(rec, data.recovered.length ? data.recovered.map(function (x) {
      return el("li", null, [
        el("span", { style: "font-weight:500" }, [x.name + " ", el("span", { cls: "m muted small", text: "R" + x.router })]),
        el("span", { cls: "m", style: "color:var(--green)", text: x.at_label }),
        el("span", { cls: "full" }, ["Gangguan ", el("span", { cls: "m", text: N.durText(x.duration_min) }),
          " · mulai ", el("span", { cls: "m", text: x.from_label }),
          x.sn ? " · SN " : "", x.sn ? el("span", { cls: "m", text: x.sn }) : null,
          x.note_closed ? el("div", { cls: "tiny", style: "color:var(--known-text)", text: "Catatan offline ditutup otomatis" }) : null])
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

  /* --- Filter alasan dan form catatan offline --- */
  var reasonKey = "";
  function fillReasonFilter() {
    var key = data.reasons.map(function (r) { return r.code + r.label; }).join("|");
    if (key === reasonKey) return;
    reasonKey = key;
    var sel = $("rf");
    Array.prototype.slice.call(sel.options, 4).forEach(function (o) { o.remove(); });
    data.reasons.forEach(function (r) { sel.appendChild(el("option", { value: r.code, text: r.label })); });
    sel.value = state.rf;
    if (sel.value !== state.rf) { state.rf = "all"; sel.value = "all"; }
    var rs = $("note-reason");
    Array.prototype.slice.call(rs.options, 1).forEach(function (o) { o.remove(); });
    data.reasons.forEach(function (r) { rs.appendChild(el("option", { value: r.code, text: r.label })); });
  }

  function addDays(iso, n) {
    var d = new Date(iso + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }
  function fmtDate(iso) {
    var m = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"];
    var p = iso.split("-");
    return parseInt(p[2], 10) + " " + m[parseInt(p[1], 10) - 1] + " " + p[0];
  }
  function reasonBy(code) { return data.reasons.filter(function (r) { return r.code === code; })[0]; }

  function updateHints() {
    var r = reasonBy($("note-reason").value);
    $("note-hint").textContent = r
      ? (r.excluded ? "Masuk Offline diketahui" : "Tetap dihitung Offline") + " · default tinjau +" + r.days + " hari · daftar diatur Admin"
      : "Daftar alasan diatur Admin di Pengaturan → Alasan offline";
    var v = $("note-review").value;
    $("note-review-hint").textContent = v ? "Tinjau ulang " + fmtDate(v) + ". Lewat tanggal ini, site kembali dihitung Offline sampai catatan diperbarui." : "";
  }

  function showMsg(text) { $("note-msg").textContent = text || ""; $("note-msg").hidden = !text; }

  function renderHist(items) {
    var ul = $("note-hist");
    var past = items.filter(function (h) { return !h.open; });
    ul.replaceChildren.apply(ul, past.length ? past.map(function (h) {
      return el("li", { style: "display:block" }, [
        el("strong", { text: h.reason }), h.text ? " · " + h.text : "",
        el("div", { cls: "tiny muted", text: h.by + " · " + h.at_label + " · " + h.closed_label })
      ]);
    }) : [el("li", { cls: "muted", style: "display:block", text: "Belum ada riwayat untuk site ini." })]);
  }

  function noteUrl(base, pk) { return base.replace("/0/", "/" + pk + "/"); }
  function csrf() { var m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ""; }

  function openNote(s) {
    editing = s;
    var n = s.note;
    $("note-title").textContent = "Catatan offline · " + s.name;
    $("note-sub").textContent = "Router " + s.router + (s.since_label ? " · offline sejak " + s.since_label + " (" + N.durText(s.duration_min) + ")" : "");
    $("note-reason").value = n ? n.reason_code : "";
    $("note-text").value = n ? n.text : "";
    $("note-review").value = n ? n.review_on : addDays(data.today, 7);
    $("note-review").min = data.today;
    $("note-review").max = addDays(data.today, 90);
    $("note-remove").hidden = !n;
    $("note-cur").hidden = !n;
    $("note-cur").textContent = n ? "Dicatat " + n.by + " · " + n.at_label : "";
    showMsg("");
    updateHints();
    renderHist([]);
    $("note-dlg").showModal();
    fetch(noteUrl(window.NOTE_URL, s.pk), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (d) { if (editing === s) renderHist(d.history || []); })
      .catch(function () {});
  }

  function send(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "X-CSRFToken": csrf() }, body: body })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok && d.ok, d: d }; }); });
  }

  var quick = $("note-quick");
  [[3, "+3 hari"], [7, "+7 hari"], [30, "+30 hari"]].forEach(function (q) {
    var b = el("button", { type: "button", cls: "btn small", text: q[1] });
    b.addEventListener("click", function () { $("note-review").value = addDays(data.today, q[0]); showMsg(""); updateHints(); });
    quick.appendChild(b);
  });
  $("note-reason").addEventListener("change", function (e) {
    var r = reasonBy(e.target.value);
    if (r) $("note-review").value = addDays(data.today, r.days);
    showMsg(""); updateHints();
  });
  $("note-review").addEventListener("input", function () { showMsg(""); updateHints(); });
  $("note-cancel").addEventListener("click", function () { $("note-dlg").close(); });
  $("note-dlg").addEventListener("close", function () { editing = null; });
  $("note-form").addEventListener("submit", function (e) {
    e.preventDefault();
    if (!editing) return;
    var reason = $("note-reason").value, text = $("note-text").value.trim(), review = $("note-review").value;
    if (!reason) return showMsg("Pilih alasan offline.");
    if (reason === "lainnya" && text.length < 5) return showMsg("Untuk alasan Lainnya, tulis catatan singkat.");
    if (!review || review < data.today) return showMsg("Tanggal tinjau ulang tidak boleh sebelum hari ini.");
    var body = new FormData();
    body.append("reason", reason); body.append("note", text); body.append("review_on", review);
    send(noteUrl(window.NOTE_URL, editing.pk), body).then(function (res) {
      if (!res.ok) return showMsg(res.d.error || "Gagal menyimpan catatan.");
      $("note-dlg").close();
      poller.refresh();
    }).catch(function () { showMsg("Gagal menyimpan catatan. Periksa koneksi lalu coba lagi."); });
  });
  $("note-remove").addEventListener("click", function () {
    if (!editing) return;
    send(noteUrl(window.NOTE_DEL_URL, editing.pk), new FormData()).then(function (res) {
      if (!res.ok) return showMsg("Catatan tidak ditemukan atau sudah ditutup.");
      $("note-dlg").close();
      poller.refresh();
    }).catch(function () { showMsg("Gagal menghapus catatan."); });
  });
  $("rf").addEventListener("change", function (e) {
    state.rf = e.target.value; state.showAll = false;
    if (state.rf !== "all") state.filter = "all";
    render();
  });

  poller = N.poll(function (d, ok, err) {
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
  document.querySelectorAll("[data-tab]").forEach(function (b) {
    b.addEventListener("click", function () { state.filter = b.getAttribute("data-tab"); state.showAll = false; render(); });
  });
  $("sort").addEventListener("change", function (e) { setSort(e.target.value); });
  document.querySelectorAll("th[data-sort]").forEach(function (th) {
    var key = th.getAttribute("data-sort");
    th.tabIndex = 0;
    th.title = "Klik untuk mengurutkan";
    function go() {
      var p = state.sort.split(":");
      var dir = p[0] === key ? (p[1] === "asc" ? "desc" : "asc") : FIRST_DIR[key];
      setSort(key + ":" + dir);
    }
    th.addEventListener("click", go);
    th.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
  });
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
