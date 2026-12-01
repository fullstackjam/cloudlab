from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class MonitoringConfigTest(unittest.TestCase):
    def test_thanos_is_removed_from_platform_manifests(self):
        platform_kustomization = yaml.safe_load((ROOT / "platform/kustomization.yaml").read_text())
        self.assertNotIn("thanos", platform_kustomization.get("resources", []))
        self.assertFalse((ROOT / "platform/thanos").exists())

        kps_kustomization = yaml.safe_load(
            (ROOT / "platform/kube-prometheus-stack/kustomization.yaml").read_text()
        )
        self.assertFalse(kps_kustomization.get("patches"))
        self.assertFalse((ROOT / "platform/kube-prometheus-stack/thanos-monitoring.yaml").exists())

    def test_kube_prometheus_stack_runs_standalone_local_prometheus(self):
        release = yaml.safe_load(
            (ROOT / "platform/kube-prometheus-stack/resources.yaml").read_text()
        )
        values = release["spec"]["values"]

        datasources = values["grafana"]["sidecar"]["datasources"]
        self.assertNotIn("url", datasources)
        self.assertEqual(datasources["resource"], "both")

        prometheus = values["prometheus"]
        self.assertNotIn("thanosService", prometheus)
        self.assertNotIn("thanosServiceMonitor", prometheus)

        spec = prometheus["prometheusSpec"]
        self.assertNotIn("thanos", spec)
        self.assertNotIn("disableCompaction", spec)
        self.assertEqual(spec["retention"], "7d")
        self.assertEqual(spec["retentionSize"], "8GB")

    def test_cos_restic_lifecycle_expires_only_noncurrent_markers_and_aborted_uploads(self):
        main_tf = (ROOT / "infra/main.tf").read_text()
        match = re.search(
            r'lifecycle_rules\s*\{(?P<body>.*?)^\s*\}',
            main_tf,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match, "Expected lifecycle_rules block in infra/main.tf")
        body = match.group("body")
        self.assertIn('id            = "restic-noncurrent-35d"', body)
        self.assertIn('filter_prefix = "restic/"', body)
        self.assertIn("non_current_days = 35", body)
        self.assertIn("delete_marker = true", body)
        self.assertIn("days_after_initiation = 7", body)
        self.assertNotRegex(body, r"\bdays\s*=")
        self.assertNotRegex(body, r"\bdate\s*=")

    def test_storage_alert_rule_test_replaces_thanos_rule_test(self):
        self.assertTrue((ROOT / "scripts/tests/storage-rules.test.yaml").is_file())
        self.assertFalse((ROOT / "scripts/tests/thanos-rules.test.yaml").exists())


if __name__ == "__main__":
    unittest.main()
