# Apple Health

Health Auto Export on the iPhone sends health metrics and workouts to the same upload endpoint. The receiver stores them in MongoDB.

## Official Health Auto Export dashboards

Grafana's **Health Auto Export** folder contains the official **Health Metrics**, **Workouts Table**, and **Workout Details** dashboards. They use Infinity to query the `health-auto-export` HTTP API, which stores incoming data in MongoDB inside the cluster. The service code and dashboards are fetched from a pinned upstream Git commit, verified against SHA256 checksums, and cached on persistent local storage (Grafana's volume and the rebuildable `health-auto-export-build-cache` PVC) so routine Pod restarts do not require upstream downloads. See the [official setup guide](https://github.com/HealthyApps/health-auto-export-server#setup-guide).

Prepare the following two SOPS Secrets before the first deployment. Put receiver credentials in `apps/health-auto-export` and Grafana data source credentials in `platform/kube-prometheus-stack`. Add each file to its directory's `kustomization.yaml`. The apps and platform sync entries decrypt their respective Secrets.

- `apps/health-auto-export` contains separate `write-token`, `read-token`, `mongo-root-password`, and `mongo-app-password` values. Each API token uses `sk-` followed by a random string. Use random hexadecimal strings for MongoDB passwords so the upstream service can build connection URLs. On first startup, MongoDB grants the application user read/write access to its database.
- `apps/grafana-health-auto-export-datasource` has the label `grafana_datasource: "1"` and provides the following data source under the `health-auto-export.yaml` key. `<read-token>` must match the service's read token.

```yaml
apiVersion: 1
datasources:
  - name: Health Auto Export
    uid: bee4k1otx5urkf
    type: yesoreyeram-infinity-datasource
    access: proxy
    url: http://health-auto-export.apps.svc.cluster.local:3001
    editable: false
    jsonData:
      auth_method: none
      httpHeaderName1: api-key
      allowedHosts:
        - http://health-auto-export.apps.svc.cluster.local:3001
    secureJsonData:
      httpHeaderValue1: <read-token>
```

On the iPhone, create separate **Health Metrics** and **Workouts** automations, both pointing to `https://health-ingest.<domain>/api/data`. Use JSON for both and set `api-key` to the write token. Start with **Manual Upload** for a short time range, then check the corresponding dashboard.

The public endpoint forwards only `POST /api/data`. Grafana uses the read token to query the official service inside the cluster. MongoDB uses a single-node persistent volume. Its application database is included in the scheduled host backup, encrypted, and uploaded to COS alongside Kuma data; the `health-auto-export-build-cache` PVC is a rebuildable build cache and does not need to be backed up. See the [backup guide](backups.md) for recovery steps.
