from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
PINNED_REVISION = "d0f3a78e17aeb2e01fb7da89a4bf25f67057fc0e"
SERVER_TARBALL_DIGEST = "2762d6a6ccd51ee11d9c8013b59a4b3462bcfe1d3c4ce07927f0b1faefe92c7b"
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


def synthetic_server_tarball(extra_file=None):
    buf = io.BytesIO()
    prefix = f"health-auto-export-server-{PINNED_REVISION}/server"
    controller = (
        "export function ingest(metrics: unknown) {\n"
        "  console.log(metrics);\n"
        "  try {\n"
        "    return true;\n"
        "  } catch (error) {\n"
        "    console.error('Failed to ingest', error);\n"
        "  }\n"
        "}\n"
    ).encode("utf-8")
    files = {
        f"{prefix}/package.json": b'{"name":"synthetic-server"}\n',
        f"{prefix}/.nvmrc": b"22\n",
        f"{prefix}/src/controllers/ingest.ts": controller,
    }
    if extra_file:
        files[f"{prefix}/{extra_file[0]}"] = extra_file[1]
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for member_name, content in files.items():
            info = tarfile.TarInfo(name=member_name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def make_yarn_stub(bin_dir: Path, log_file: Path, fail: bool = False):
    yarn = bin_dir / "yarn"
    if fail:
        body = (
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log_file}"\n'
            "echo 'yarn should not run' >&2\n"
            "exit 99\n"
        )
    else:
        body = (
            "#!/bin/sh\n"
            "set -eu\n"
            f'printf "%s\\n" "$*" >> "{log_file}"\n'
            'if [ "$1" = "install" ]; then\n'
            "  mkdir -p node_modules\n"
            '  echo "ok" > node_modules/.installed\n'
            'elif [ "$1" = "build" ]; then\n'
            "  mkdir -p dist\n"
            '  echo "console.log(1);" > dist/app.js\n'
            "fi\n"
        )
    yarn.write_text(body)
    yarn.chmod(yarn.stat().st_mode | stat.S_IXUSR)


class HealthAutoExportBuildCacheTest(unittest.TestCase):
    def load_resources(self):
        return [
            doc
            for doc in yaml.safe_load_all(
                (ROOT / "apps/health-auto-export/resources.yaml").read_text()
            )
            if doc
        ]

    def get_prepare_script(self):
        docs = self.load_resources()
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        init_container = deployment["spec"]["template"]["spec"]["initContainers"][0]
        self.assertEqual(init_container["name"], "prepare-server")
        return init_container["args"][0]

    def run_prepare(
        self,
        server_dir: Path,
        tmp_dir: Path,
        tarball_url: str,
        expected_digest: str,
        bin_dir: Path,
        script_mutator=None,
    ):
        script = self.get_prepare_script()
        self.assertIn(SERVER_TARBALL_DIGEST, script)
        script = script.replace(SERVER_TARBALL_DIGEST, expected_digest)
        if script_mutator:
            script = script_mutator(script)
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            SERVER_DIR=str(server_dir),
            TMP_DIR=str(tmp_dir),
            UPSTREAM_TARBALL_URL=tarball_url,
        )
        return subprocess.run(
            ["/bin/sh", "-ec", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_manifest_uses_recreate_and_build_cache_pvc(self):
        docs = self.load_resources()
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        self.assertEqual(deployment["spec"]["strategy"]["type"], "Recreate")

        pod_spec = deployment["spec"]["template"]["spec"]
        server_vol = next(v for v in pod_spec["volumes"] if v["name"] == "server")
        self.assertEqual(
            server_vol["persistentVolumeClaim"]["claimName"],
            "health-auto-export-build-cache",
        )
        self.assertNotIn("emptyDir", server_vol)

        server_container = next(c for c in pod_spec["containers"] if c["name"] == "server")
        server_mount = next(m for m in server_container["volumeMounts"] if m["name"] == "server")
        self.assertEqual(server_mount["mountPath"], "/server")
        self.assertTrue(server_mount["readOnly"])

        pvc = next(
            (
                d
                for d in docs
                if d["kind"] == "PersistentVolumeClaim"
                and d["metadata"]["name"] == "health-auto-export-build-cache"
            ),
            None,
        )
        self.assertIsNotNone(pvc)
        self.assertEqual(pvc["metadata"]["namespace"], "apps")
        self.assertEqual(pvc["spec"]["storageClassName"], "local-path")
        self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(pvc["spec"]["resources"]["requests"]["storage"], "1Gi")

        script = self.get_prepare_script()
        self.assertIn(PINNED_REVISION, script)
        self.assertIn(SERVER_TARBALL_DIGEST, script)

    def test_cold_build_strips_sensitive_logs_and_warm_restart_skips_network_and_yarn(self):
        tarball = synthetic_server_tarball()
        digest = sha256_hex(tarball)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server_dir = root / "server"
            server_dir.mkdir()
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            yarn_log = root / "yarn.log"
            make_yarn_stub(bin_dir, yarn_log, fail=False)

            with fixture_http_server({"archive.tar.gz": tarball}) as (base_url, requests):
                cold = self.run_prepare(
                    server_dir, tmp_dir, f"{base_url}/archive.tar.gz", digest, bin_dir
                )
                self.assertEqual(cold.returncode, 0, cold.stderr)
                self.assertEqual(requests, ["archive.tar.gz"])

            ingest = (server_dir / "src/controllers/ingest.ts").read_text()
            self.assertNotIn("console.log(metrics);", ingest)
            self.assertNotIn(", error);", ingest)
            self.assertIn("console.error('Failed to ingest');", ingest)
            self.assertTrue((server_dir / ".nvmrc").is_file())
            self.assertTrue((server_dir / ".cloudlab-build-key").is_file())
            self.assertEqual(
                yarn_log.read_text().splitlines(),
                [
                    "install --frozen-lockfile --non-interactive --network-timeout 60000",
                    "build",
                ],
            )

            # Warm restart must skip both HTTP download and yarn.
            warm_log = root / "warm-yarn.log"
            make_yarn_stub(bin_dir, warm_log, fail=True)
            warm = self.run_prepare(
                server_dir, tmp_dir, "http://127.0.0.1:1/archive.tar.gz", digest, bin_dir
            )
            self.assertEqual(warm.returncode, 0, warm.stderr)
            self.assertFalse(warm_log.exists())

    def test_interrupted_build_without_key_or_artifacts_rebuilds_cleanly(self):
        tarball = synthetic_server_tarball()
        digest = sha256_hex(tarball)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server_dir = root / "server"
            server_dir.mkdir()
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            yarn_log = root / "yarn.log"
            make_yarn_stub(bin_dir, yarn_log, fail=False)

            # Review Focus #4: partial files without build key + lost+found sentinel.
            (server_dir / "stale.txt").write_text("leftover")
            (server_dir / "lost+found").mkdir()
            (server_dir / "lost+found/keep").write_text("sentinel")

            with fixture_http_server({"archive.tar.gz": tarball}) as (base_url, _):
                rebuilt = self.run_prepare(
                    server_dir, tmp_dir, f"{base_url}/archive.tar.gz", digest, bin_dir
                )
                self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)

            self.assertFalse((server_dir / "stale.txt").exists())
            self.assertTrue((server_dir / "lost+found/keep").is_file())
            self.assertTrue((server_dir / "dist/app.js").is_file())

            # Valid key but missing dist/app.js must also trigger a clean rebuild.
            (server_dir / "dist/app.js").unlink()
            with fixture_http_server({"archive.tar.gz": tarball}) as (base_url, requests):
                repaired = self.run_prepare(
                    server_dir, tmp_dir, f"{base_url}/archive.tar.gz", digest, bin_dir
                )
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                self.assertEqual(requests, ["archive.tar.gz"])
            self.assertTrue((server_dir / "dist/app.js").is_file())

    def test_checksum_mismatch_after_key_invalidation_leaves_no_valid_key(self):
        tarball = synthetic_server_tarball()
        digest = sha256_hex(tarball)
        tampered = synthetic_server_tarball(extra_file=("extra.txt", b"tampered"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server_dir = root / "server"
            server_dir.mkdir()
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            yarn_log = root / "yarn.log"
            make_yarn_stub(bin_dir, yarn_log, fail=False)

            with fixture_http_server({"archive.tar.gz": tarball}) as (base_url, _):
                initial = self.run_prepare(
                    server_dir, tmp_dir, f"{base_url}/archive.tar.gz", digest, bin_dir
                )
                self.assertEqual(initial.returncode, 0, initial.stderr)
            self.assertTrue((server_dir / ".cloudlab-build-key").is_file())

            # Review Focus #5: simulate upgrade (different key) with tampered tarball.
            with fixture_http_server({"archive.tar.gz": tampered}) as (base_url, _):
                failed = self.run_prepare(
                    server_dir,
                    tmp_dir,
                    f"{base_url}/archive.tar.gz",
                    "0" * 64,
                    bin_dir,
                )
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((server_dir / ".cloudlab-build-key").exists())


class FluxSubstitutionAndValidationTest(unittest.TestCase):
    def test_flux_postbuild_substitution_succeeds_for_modified_manifests(self):
        settings = yaml.safe_load((ROOT / "infra/flux/settings.yaml").read_text())["data"]
        checked_disabled = set()
        substituted_route = False

        for rel_path in (
            "platform/kube-prometheus-stack/resources.yaml",
            "apps/health-auto-export/resources.yaml",
        ):
            for doc in yaml.safe_load_all((ROOT / rel_path).read_text()):
                if not doc:
                    continue
                kind = doc["kind"]
                name = doc["metadata"]["name"]
                annotations = doc.get("metadata", {}).get("annotations") or {}
                if (kind, name) in {
                    ("HelmRelease", "monitoring"),
                    ("Deployment", "health-auto-export"),
                }:
                    self.assertEqual(
                        annotations.get("kustomize.toolkit.fluxcd.io/substitute"),
                        "disabled",
                        f"{kind}/{name} must disable Flux postBuild substitution",
                    )
                    checked_disabled.add((kind, name))
                    continue

                rendered = subprocess.run(
                    ["flux", "envsubst", "--strict"],
                    input=yaml.safe_dump(doc),
                    text=True,
                    capture_output=True,
                    env={"PATH": os.environ["PATH"], **settings},
                    check=False,
                )
                self.assertEqual(
                    rendered.returncode,
                    0,
                    f"flux envsubst failed for {kind}/{name}: {rendered.stderr}",
                )
                if (kind, name) == ("HTTPRoute", "health-auto-export"):
                    substituted = yaml.safe_load(rendered.stdout)
                    self.assertEqual(
                        substituted["spec"]["hostnames"],
                        [f"health-ingest.{settings['CLOUDLAB_DOMAIN']}"],
                    )
                    substituted_route = True

        self.assertEqual(
            checked_disabled,
            {("HelmRelease", "monitoring"), ("Deployment", "health-auto-export")},
        )
        self.assertTrue(substituted_route)
        validator = (ROOT / "scripts/validate-manifests.py").read_text()
        self.assertNotIn('"${CLOUDLAB_DOMAIN}" in serialized', validator)

    def test_validate_script_checks_node_prerequisite(self):
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory)
            for sys_tool in ("dirname", "bash"):
                resolved = shutil.which(sys_tool)
                self.assertIsNotNone(resolved)
                os.symlink(resolved, bin_dir / sys_tool)
            for tool in ("tofu", "kustomize", "helm", "flux", "kubeconform", "promtool", "python3"):
                stub = bin_dir / tool
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            result = subprocess.run(
                ["/bin/bash", str(ROOT / "scripts/validate.sh")],
                cwd=ROOT,
                env={"PATH": str(bin_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Required CLI missing: node", result.stderr)
        self.assertIn("Node.js", (ROOT / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
