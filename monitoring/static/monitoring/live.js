/* Uji coba live view: putar video kamera lewat relay go2rtc di server (MSE lewat WebSocket).
   Satu kamera dalam satu waktu; pemanggil (snapshot.js) yang menghentikan saat jendela
   ditutup, tab ditinggal, atau batas waktu habis. */
(function () {
  "use strict";
  var MS = window.ManagedMediaSource || window.MediaSource;
  var CODECS = ["avc1.640029", "avc1.64002A", "avc1.640033", "avc1.42E01E", "hvc1.1.6.L153.B0", "mp4a.40.2", "mp4a.40.5", "opus"];

  window.Outlet23Live = {
    supported: !!(MS && window.WebSocket),
    start: function (video, src, onState) {
      var ws, ms, sb, queue = [], stopped = false, playing = false;

      function state(kind, text) { if (!stopped && onState) onState(kind, text || ""); }

      function stop() {
        if (stopped) return;
        stopped = true;
        try { if (ws) ws.close(); } catch (e) { /* sudah tertutup */ }
        video.pause();
        if (video.src && video.src.indexOf("blob:") === 0) URL.revokeObjectURL(video.src);
        video.removeAttribute("src");
        video.load();
      }

      function fail(text) { state("error", text); stop(); }

      function pump() {
        if (!sb || sb.updating || !queue.length) return;
        try { sb.appendBuffer(queue.shift()); } catch (e) { fail("Video tidak bisa diputar di browser ini"); }
      }

      function trim() {
        if (!sb || sb.updating || !video.buffered.length) return;
        var start = video.buffered.start(0), end = video.buffered.end(video.buffered.length - 1);
        if (end - video.currentTime > 2.5) video.currentTime = end - 0.5;  // kejar siaran langsung
        if (end - start > 15) { try { sb.remove(start, end - 8); } catch (e) { /* abaikan */ } }
      }

      function init(mime) {
        if (!MS.isTypeSupported(mime)) return fail("Format video kamera tidak didukung browser ini");
        ms = new MS();
        video.disableRemotePlayback = true;
        ms.addEventListener("sourceopen", function () {
          try { sb = ms.addSourceBuffer(mime); } catch (e) { return fail("Format video kamera tidak didukung browser ini"); }
          sb.mode = "segments";
          sb.addEventListener("updateend", function () { trim(); pump(); });
          pump();
        }, { once: true });
        video.src = URL.createObjectURL(ms);
        var p = video.play();
        if (p && p.catch) p.catch(function () { /* autoplay muted biasanya diizinkan */ });
      }

      video.addEventListener("playing", function () {
        if (!playing && !stopped) { playing = true; state("playing"); }
      });

      var proto = location.protocol === "https:" ? "wss://" : "ws://";
      ws = new WebSocket(proto + location.host + "/live/ws?src=" + encodeURIComponent(src));
      ws.binaryType = "arraybuffer";
      state("connecting");
      ws.onopen = function () {
        var list = CODECS.filter(function (c) {
          return MS.isTypeSupported('video/mp4; codecs="' + c + '"') || MS.isTypeSupported('audio/mp4; codecs="' + c + '"');
        });
        ws.send(JSON.stringify({ type: "mse", value: list.join() }));
      };
      ws.onmessage = function (ev) {
        if (typeof ev.data === "string") {
          var m;
          try { m = JSON.parse(ev.data); } catch (e) { return; }
          if (m.type === "mse") init(m.value);
          else if (m.type === "error") fail("Kamera tidak bisa dihubungi");
          return;
        }
        queue.push(ev.data);
        pump();
      };
      ws.onerror = function () { /* ditangani onclose */ };
      ws.onclose = function () {
        if (stopped) return;
        fail(playing ? "Sambungan video terputus" : "Live view belum tersedia untuk kamera ini");
      };
      return { stop: stop };
    }
  };
})();
