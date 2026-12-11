"""Uji klien HTTP Prometheus terhadap server tiruan lokal (tanpa VPS)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from urllib.parse import parse_qs, urlsplit

from django.core.management import call_command
from django.test import TestCase, override_settings

from monitoring import status as st
from monitoring.models import Site


class FakePrometheus(BaseHTTPRequestHandler):
    seen = []  # (method, path, query, auth)

    def log_message(self, *args):
        pass

    def do_POST(self):  # klien tidak boleh menulis apa pun
        FakePrometheus.seen.append(("POST", self.path, {}, None))
        self.send_response(405)
        self.end_headers()

    def do_GET(self):
        parts = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        FakePrometheus.seen.append(("GET", parts.path, q, self.headers.get("Authorization")))
        if self.headers.get("Authorization") != "Basic ZGFzaDpyYWhhc2lh":  # dash:rahasia
            self.send_response(401)
            self.end_headers()
            return
        now = 1_765_350_000
        metric = {"__name__": "probe_success", "job": "blackbox-nvr", "instance": "http://192.168.31.100",
                  "mode": "alert"}
        data = {"resultType": "vector", "result": []}
        if parts.path == "/api/v1/query":
            query = q.get("query", "")
            if query.startswith("timestamp("):
                data["result"] = [{"metric": metric, "value": [now, str(now)]}]
            elif query.startswith("probe_success"):
                data["result"] = [{"metric": metric, "value": [now, "1"]}]
        elif parts.path == "/api/v1/query_range":
            data = {"resultType": "matrix", "result": [{"metric": metric, "values": [[now - 60, "1"], [now, "1"]]}]}
        elif parts.path == "/api/v1/alerts":
            data = {"alerts": []}
        elif parts.path == "/api/v1/targets":
            data = {"activeTargets": [{"scrapePool": "blackbox-nvr", "scrapeInterval": "1m"}]}
        elif parts.path == "/api/v1/rules":
            data = {"groups": [{"name": "nvr", "rules": [{"name": "NvrDown", "state": "inactive",
                                                          "query": "probe_success == 0"}]}]}
        body = json.dumps({"status": "success", "data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


class HttpClientTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = HTTPServer(("127.0.0.1", 0), FakePrometheus)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def cfg(self, password="rahasia"):
        return {"URL": self.url, "USERNAME": "dash", "PASSWORD": password, "TIMEOUT": 2,
                "JOB_SELECTOR": 'job="blackbox-nvr"', "SCRAPE_INTERVAL": 60, "STALE_FACTOR": 2,
                "ALERT_NAMES": ["NvrDown"], "SITE_ID_LABEL": "site_id", "ROUTER_LABEL": "", "GROUP_LABEL": "mode"}

    def setUp(self):
        FakePrometheus.seen.clear()

    def test_query_with_basic_auth_and_get_only(self):
        client = st.PrometheusClient(self.cfg())
        result = client.query('probe_success{job="blackbox-nvr"}')
        self.assertEqual(result[0]["value"][1], "1")
        self.assertEqual(FakePrometheus.seen[0][2]["query"], 'probe_success{job="blackbox-nvr"}')

    def test_wrong_password_reported(self):
        client = st.PrometheusClient(self.cfg(password="salah"))
        with self.assertRaisesRegex(st.PrometheusError, "401"):
            client.query("up")

    def test_unreachable(self):
        cfg = self.cfg()
        cfg["URL"] = "http://127.0.0.1:1"
        with self.assertRaises(st.PrometheusError):
            st.PrometheusClient(cfg).query("up")

    def test_snapshot_uses_only_get(self):
        Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        sites = list(Site.objects.all())
        from datetime import datetime, timezone
        now = datetime.fromtimestamp(1_765_350_010, tz=timezone.utc)
        snap = st.PrometheusSource(cfg=self.cfg()).snapshot(sites, now=now)
        self.assertEqual(snap.statuses[sites[0].pk].status, st.ONLINE)
        self.assertEqual(snap.targets.by_group, {"alert": 1})
        self.assertTrue(FakePrometheus.seen)
        self.assertTrue(all(m == "GET" for m, *_ in FakePrometheus.seen))
        paths = {p for _, p, _, _ in FakePrometheus.seen}
        self.assertTrue(paths <= {"/api/v1/query", "/api/v1/query_range", "/api/v1/alerts"})

    def test_cek_prometheus_command(self):
        Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        out = StringIO()
        with override_settings(PROMETHEUS=self.cfg()):
            call_command("cek_prometheus", stdout=out, stderr=out)
        text = out.getvalue()
        self.assertIn('job="blackbox-nvr"  1 target', text)
        self.assertIn("mode", text)
        self.assertIn("NvrDown", text)
        self.assertIn("blackbox-nvr: 1m", text)
        self.assertNotIn("rahasia", text)
        self.assertTrue(all(m == "GET" for m, *_ in FakePrometheus.seen))
