from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
PINNED_REVISION = "d0f3a78e17aeb2e01fb7da89a4bf25f67057fc0e"
DASHBOARD_DIGESTS = {
    "health-metrics.json": "83a85191a33bad93b452c4a9f15c6d190d4e0dbd3a64139eed0e2c4c4f21649c",
    "workout-details.json": "6d5696e1f97d9bd6e44a5491b42dd4134dfc20155356a41c05dcc85ece35f105",
    "workouts-table.json": "e9754e96ef51bed850f9a100a8afe6a7a3627eee8bbb2d0498f6beed710ff088",
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def synthetic_dashboards():
    health_metrics = {
        "title": "Health Metrics",
        "panels": [
            {
                "id": 2,
                "title": "Heart Rate",
                "type": "candlestick",
                "options": {"mode": "candles"},
                "fieldConfig": {"defaults": {"unit": "short", "color": {"mode": "fixed"}}},
                "targets": [
                    {
                        "columns": [
                            {"selector": "date", "text": "Date"},
                            {"selector": "Min", "text": "Min"},
                            {"selector": "Avg", "text": "Avg"},
                            {"selector": "Max", "text": "Max"},
                            {"selector": "units", "text": "Units"},
                            {"selector": "source", "text": "Source"},
                        ]
                    }
                ],
            }
        ],
    }
    workout_details = {"title": "Workout Details", "panels": []}
    workouts_table = {
        "title": "Workouts Table",
        "panels": [
            {
                "id": 1,
                "datasource": {"uid": "${DS_INFINITY-DATASOURCE-SERVER-INTERNAL}"},
                "description": "-- Builtin -- ${DS_INFINITY-DATASOURCE-SERVER-INTERNAL}",
            }
        ],
    }
    return {
        "health-metrics.json": json.dumps(health_metrics, indent=2).encode("utf-8"),
        "workout-details.json": json.dumps(workout_details, indent=2).encode("utf-8"),
        "workouts-table.json": json.dumps(workouts_table, indent=2).encode("utf-8"),
    }


@contextmanager
def fixture_http_server(payloads, fail_once=None):
    fail_once = set(fail_once or ())
    requests = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.lstrip("/")
            with lock:
                requests.append(name)
                should_fail = name in fail_once
                if should_fail:
                    fail_once.remove(name)
            if should_fail:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"temporary error")
                return
            if name not in payloads:
                self.send_response(404)
                self.end_headers()
                return
            body = payloads[name]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", requests
    finally:
        server.shutdown()
        server.server_close()


class GrafanaDashboardSyncTest(unittest.TestCase):
    def load_grafana_values(self):
        release = yaml.safe_load((ROOT / "platform/kube-prometheus-stack/resources.yaml").read_text())
        return release["spec"]["values"]["grafana"]

    def get_sync_container(self):
        grafana = self.load_grafana_values()
        containers = grafana.get("extraInitContainers") or []
        matches = [c for c in containers if c.get("name") == "sync-healthyapps-dashboards"]
        self.assertEqual(len(matches), 1, "sync-healthyapps-dashboards initContainer must be defined once")
        return matches[0]

    def run_sync_script(self, dashboards_dir, base_url, payloads, digest_overrides=None):
        container = self.get_sync_container()
        script = container["args"][0]
        overrides = digest_overrides or {name: sha256_hex(body) for name, body in payloads.items()}
        for name, prod_digest in DASHBOARD_DIGESTS.items():
            self.assertIn(prod_digest, script)
            script = script.replace(prod_digest, overrides[name])
        env = dict(os.environ, DASHBOARDS_DIR=str(dashboards_dir), UPSTREAM_BASE_URL=base_url)
        return subprocess.run(
            ["node", "-e", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_manifest_uses_single_verified_init_container(self):
        grafana = self.load_grafana_values()
        self.assertNotIn("dashboards", grafana)
        self.assertNotIn("defaultCurlOptions", grafana)
        self.assertIn("healthyapps.yaml", grafana["dashboardProviders"])

        container = self.get_sync_container()
        mounts = container["volumeMounts"]
        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0]["name"], "storage")
        self.assertEqual(mounts[0]["mountPath"], "/var/lib/grafana")
        self.assertNotIn("subPath", mounts[0])

        sec = container["securityContext"]
        self.assertFalse(sec["allowPrivilegeEscalation"])
        self.assertTrue(sec["readOnlyRootFilesystem"])
        self.assertEqual(sec["capabilities"]["drop"], ["ALL"])
        self.assertEqual(sec["seccompProfile"]["type"], "RuntimeDefault")

        script = container["args"][0]
        self.assertIn(PINNED_REVISION, script)
        for digest in DASHBOARD_DIGESTS.values():
            self.assertIn(digest, script)

    def test_cold_sync_transforms_dashboards_and_warm_restart_uses_cache(self):
        payloads = synthetic_dashboards()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with fixture_http_server(payloads) as (base_url, requests):
                result = self.run_sync_script(root, base_url, payloads)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(sorted(requests), sorted(payloads.keys()))

            healthyapps = root / "healthyapps"
            self.assertEqual(
                sorted(p.name for p in healthyapps.iterdir()),
                sorted(payloads.keys()),
            )
            self.assertTrue((root / ".healthyapps-state.json").is_file())

            health_metrics = json.loads((healthyapps / "health-metrics.json").read_text())
            panel = health_metrics["panels"][0]
            self.assertEqual(panel["type"], "timeseries")
            self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "bpm")
            self.assertEqual(panel["fieldConfig"]["defaults"]["color"], {"mode": "palette-classic"})
            self.assertEqual(
                [c["selector"] for c in panel["targets"][0]["columns"]],
                ["date", "Avg"],
            )

            workouts_table = json.loads((healthyapps / "workouts-table.json").read_text())
            self.assertEqual(
                workouts_table["panels"][0]["datasource"]["uid"],
                "bee4k1otx5urkf",
            )
            self.assertIn(
                "${DS_INFINITY-DATASOURCE-SERVER-INTERNAL}",
                workouts_table["panels"][0]["description"],
            )
            self.assertEqual(
                json.loads((healthyapps / "workout-details.json").read_text())["title"],
                "Workout Details",
            )

            # Warm restart must succeed with zero network access after the server is closed.
            warm = self.run_sync_script(root, "http://127.0.0.1:1", payloads)
            self.assertEqual(warm.returncode, 0, warm.stderr)

    def test_checksum_mismatch_preserves_existing_dashboards(self):
        payloads = synthetic_dashboards()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            healthyapps = root / "healthyapps"
            healthyapps.mkdir(parents=True)
            sentinel = '{"title":"Existing Valid Dashboard"}'
            (healthyapps / "health-metrics.json").write_text(sentinel)

            tampered = dict(payloads)
            tampered["health-metrics.json"] = b'{"title":"Tampered"}'
            expected_digests = {name: sha256_hex(body) for name, body in payloads.items()}

            with fixture_http_server(tampered) as (base_url, _):
                result = self.run_sync_script(root, base_url, tampered, digest_overrides=expected_digests)

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((healthyapps / "health-metrics.json").read_text(), sentinel)
            self.assertFalse((root / ".healthyapps-state.json").exists())

    def test_corrupted_cache_file_or_malformed_state_triggers_clean_resync(self):
        payloads = synthetic_dashboards()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with fixture_http_server(payloads) as (base_url, _):
                first = self.run_sync_script(root, base_url, payloads)
                self.assertEqual(first.returncode, 0, first.stderr)

            # Review Focus #1: tampered cached dashboard file invalidates cache hit.
            (root / "healthyapps/workout-details.json").write_text('{"corrupt": true}')
            with fixture_http_server(payloads) as (base_url, requests):
                repaired = self.run_sync_script(root, base_url, payloads)
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                self.assertEqual(sorted(requests), sorted(payloads.keys()))
            self.assertEqual(
                json.loads((root / "healthyapps/workout-details.json").read_text())["title"],
                "Workout Details",
            )

            # Review Focus #2: malformed state JSON falls back cleanly to resync.
            (root / ".healthyapps-state.json").write_text("{not valid json")
            with fixture_http_server(payloads) as (base_url, requests):
                recovered = self.run_sync_script(root, base_url, payloads)
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertEqual(sorted(requests), sorted(payloads.keys()))

    def test_transient_http_500_retries_and_succeeds(self):
        payloads = synthetic_dashboards()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with fixture_http_server(payloads, fail_once={"health-metrics.json"}) as (base_url, requests):
                result = self.run_sync_script(root, base_url, payloads)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(requests.count("health-metrics.json"), 2)


if __name__ == "__main__":
    unittest.main()
