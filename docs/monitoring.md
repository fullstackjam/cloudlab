# Monitoring

[kube-prometheus-stack](../platform/kube-prometheus-stack/resources.yaml) deploys Prometheus, Alertmanager, Grafana, and metrics collectors.

## Metric storage and queries

Prometheus retains local data on its persistent volume for up to 7 days, with an 8 GB size limit. Native TSDB compaction is enabled and cleanup starts when either limit is reached. Generic cluster and host metrics are not backed up to COS; COS is reserved for encrypted application backups (see [backups](backups.md)).

Grafana has one Prometheus-type data source, named **Prometheus**, with UID `prometheus`, pointing directly to the local Prometheus Service (`http://monitoring-kube-prometheus-prometheus.apps:9090/`). The official Health Auto Export dashboards query MongoDB through an HTTP API and do not use Prometheus.

All monitoring components run on one node, so queries and alerts stop when that node is unavailable.

## Verification

In Grafana Explore, select **Prometheus** and query `up` for the last 15 minutes. Verify that Prometheus targets are healthy and that local storage usage stays within `/data` capacity.

## Alerts

Prometheus evaluates rules and sends alerts to Alertmanager. Alertmanager groups alerts by name and sends firing and resolved notifications to ntfy. Notifications contain only the rule name and status. Watchdog and InfoInhibitor do not send ntfy notifications. There are no separate scrape targets for the k3s scheduler, controller-manager, or kube-proxy, so their three `*Down` rules are disabled.

Custom rules are defined under `additionalPrometheusRulesMap` in `platform/kube-prometheus-stack/resources.yaml`. Helm creates the corresponding `PrometheusRule`. `CloudLabDataDiskUsageHigh` fires when the ext4 filesystem at `/data` has less than 20% free space for 10 minutes. CI runs unit tests for this rule with `promtool test rules`. Requested local-path PVC sizes do not enforce disk quotas; applications share the available space on `/data`.

`platform/kube-prometheus-stack/alertmanager.sops.yaml` defines the `apps/cloudlab-alertmanager` Secret. Its `alertmanager.yaml` field contains native Alertmanager configuration. The ntfy webhook URL is `https://ntfy.sh`, `payload.topic` selects the topic, and the native `payload` template produces the JSON ntfy expects. After editing, encrypt and commit the file for Flux to deploy. Verify that Prometheus lists Alertmanager at `/api/v1/alertmanagers`, then check both firing and resolved notifications with a test alert.
