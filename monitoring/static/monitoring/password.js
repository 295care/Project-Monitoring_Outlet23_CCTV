/* Kolom password: tombol lihat/sembunyikan, peringatan Caps Lock,
   ceklis syarat untuk password baru, dan tanda konfirmasi cocok.
   Server tetap memeriksa ulang semua aturan saat disimpan. */
(function () {
  "use strict";
  var EYE = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
  var EYE_OFF = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M3 3l18 18"/><path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1M6.6 6.6C3.8 8.4 2 12 2 12s3.6 7 10 7c1.8 0 3.4-.5 4.8-1.3"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>';

  function mk(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }

  function enhance(input) {
    var wrap = mk("span", "pw");
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    var btn = mk("button", "pw-eye");
    btn.type = "button";
    btn.setAttribute("aria-label", "Tampilkan sandi");
    btn.setAttribute("aria-pressed", "false");
    btn.innerHTML = EYE;
    wrap.appendChild(btn);
    btn.addEventListener("click", function () {
      var show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.innerHTML = show ? EYE_OFF : EYE;
      btn.setAttribute("aria-pressed", String(show));
      btn.setAttribute("aria-label", show ? "Sembunyikan sandi" : "Tampilkan sandi");
      input.focus();
    });
    // Sembunyikan lagi sebelum formulir dikirim, supaya browser tidak menyimpan sebagai teks biasa.
    if (input.form) input.form.addEventListener("submit", function () { input.type = "password"; });

    var caps = mk("span", "pw-caps", "Caps Lock aktif");
    caps.hidden = true;
    caps.setAttribute("role", "status");
    wrap.parentNode.insertBefore(caps, wrap.nextSibling);
    function capsCheck(e) { if (e.getModifierState) caps.hidden = !e.getModifierState("CapsLock"); }
    input.addEventListener("keydown", capsCheck);
    input.addEventListener("keyup", capsCheck);
    input.addEventListener("blur", function () { caps.hidden = true; });
    return caps;
  }

  function rulesFor(form, pw1, pw2, old) {
    var user = (form.getAttribute("data-username") || "").toLowerCase();
    var list = mk("ul", "pw-rules");
    list.setAttribute("aria-live", "polite");
    var rules = [
      ["Minimal 10 karakter", function (v) { return v.length >= 10; }],
      ["Tidak hanya angka", function (v) { return v.length > 0 && !/^\d+$/.test(v); }],
      ["Tidak mirip nama pengguna", function (v) {
        var l = v.toLowerCase();
        return v.length > 0 && (!user || (l.indexOf(user) < 0 && user.indexOf(l) < 0));
      }],
      ["Berbeda dari sandi lama", function (v) { return v.length > 0 && (!old || v !== old.value); }]
    ].map(function (r) {
      var li = mk("li", null, r[0]);
      list.appendChild(li);
      return { li: li, ok: r[1] };
    });
    var note = mk("li", "pw-note", "Sandi yang terlalu umum (mis. password123) juga ditolak saat disimpan.");
    list.appendChild(note);
    var anchor = pw1.closest(".pw");
    var caps = anchor.nextSibling;
    anchor.parentNode.insertBefore(list, caps && caps.classList && caps.classList.contains("pw-caps") ? caps.nextSibling : anchor.nextSibling);

    var match = null;
    if (pw2) {
      match = mk("span", "pw-match");
      match.setAttribute("aria-live", "polite");
      var a2 = pw2.closest(".pw");
      var c2 = a2.nextSibling;
      a2.parentNode.insertBefore(match, c2 && c2.classList && c2.classList.contains("pw-caps") ? c2.nextSibling : a2.nextSibling);
    }
    function update() {
      var v = pw1.value;
      rules.forEach(function (r) { r.li.classList.toggle("ok", r.ok(v)); });
      if (match) {
        var w = pw2.value;
        match.hidden = !w;
        match.className = "pw-match " + (w && w === v ? "ok" : "bad");
        match.textContent = w === v ? "Konfirmasi cocok" : "Konfirmasi belum sama";
      }
    }
    [pw1, pw2, old].forEach(function (n) { if (n) n.addEventListener("input", update); });
    update();
  }

  document.querySelectorAll('input[type="password"]').forEach(enhance);
  document.querySelectorAll("form[data-pw-rules]").forEach(function (form) {
    var pw1 = form.querySelector('[name="new_password1"]');
    if (pw1) rulesFor(form, pw1, form.querySelector('[name="new_password2"]'), form.querySelector('[name="old_password"]'));
  });
})();
