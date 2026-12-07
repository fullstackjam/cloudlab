# Infrastructure and cloud resources

CloudLab spans a single Linux host and a small set of external cloud services. This document describes which external resources the deployment uses, how each resource is managed, how persistent data is classified, and what to check when retiring a component.

Deployment-specific identifiers (such as the host SSH address, bucket name with APPID, Tunnel UUID, deploy key ID, and credential vault references) stay outside Git in the credential vault's `CloudLab Deployment` note. See [recovery](recovery.md) and [credentials](secrets.md) for how those values are used.

## Resource topology

```mermaid
---
config:
  look: handDrawn
  handDrawnSeed: 42
  flowchart:
    curve: basis
    nodeSpacing: 32
    rankSpacing: 48
---
flowchart LR
    Client(["Users & iPhone"])

    subgraph Edge["Cloudflare"]
        DNS("DNS · dns-config") --> Tunnel("Cloudflare Tunnel")
    end

    GH[("GitHub · cloudlab")]

    subgraph Host["Single-Node Host · Ubuntu 24.04"]
        subgraph K3s["k3s Cluster"]
            CFd("cloudflared") --> Traefik("Traefik")
            Flux("Flux + SOPS")
            Apps("Applications")
            Mon("Monitoring")

            Traefik --> Apps
            Traefik --> Mon
            Flux -.-> Apps
            Flux -.-> Mon
        end

        Disk[("/data/k3s/storage")]
        Bkp("systemd · restic")

        Apps --> Disk
        Mon --> Disk
        Disk --> Bkp
    end

    subgraph Cloud["External Storage & Alerts"]
        COS[("Tencent COS · restic/")]
        CAM("CAM · cloudlab-restic")
        Ntfy("ntfy")

        CAM -.->|scoped key| COS
    end

    Client --> DNS
    Tunnel <-->|outbound| CFd
    GH -.->|deploy key| Flux
    Bkp -->|encrypted| COS
    Mon -->|alerts| Ntfy

    classDef client fill:#f1f5f9,stroke:#64748b,stroke-width:1.5px,color:#0f172a
    classDef edge fill:#fff7ed,stroke:#f59e0b,stroke-width:1.5px,color:#0f172a
    classDef gitops fill:#eef2ff,stroke:#6366f1,stroke-width:1.5px,color:#0f172a
    classDef runtime fill:#f0f9ff,stroke:#0284c7,stroke-width:1.5px,color:#0f172a
    classDef storage fill:#ecfdf5,stroke:#10b981,stroke-width:1.5px,color:#0f172a
    classDef aux fill:#fdf2f8,stroke:#ec4899,stroke-width:1.5px,color:#0f172a

    class Client client
    class DNS,Tunnel,CFd edge
    class GH,Flux gitops
    class Traefik,Apps,Mon runtime
    class Disk,Bkp,COS storage
    class CAM,Ntfy aux

    style Edge fill:transparent,stroke:#f59e0b,stroke-dasharray:4 4
    style Host fill:transparent,stroke:#64748b,stroke-width:1.5px
    style K3s fill:transparent,stroke:#0284c7,stroke-dasharray:4 4
    style Cloud fill:transparent,stroke:#10b981,stroke-dasharray:4 4
```

## Cloud and external resources

| Resource | Purpose | Current structure / sizing notes | Managed by |
| --- | --- | --- | --- |
| Compute host + `/data` disk | Runs Ubuntu 24.04, single-node k3s, workloads, and local volumes under `/data/k3s/storage` | Provider-agnostic; k3s + Flux + monitoring + apps use ~3.7 GiB steady-state memory (~0.5 vCPU peak), so 2 vCPU / 8 GiB RAM (or 4 vCPU / 8 GiB) is the practical baseline; 4 GiB leaves no headroom for builds, upgrades, or backups. Dedicated ext4 data disk mounted at `/data` | Provisioned manually or imported read-only in [infra/main.tf](../infra/main.tf) (`ignore_changes = all`); host configured by [infra/prepare-host.sh](../infra/prepare-host.sh) or [docs/bootstrap.md](bootstrap.md) |
| Host security group | Limits public inbound traffic to SSH from trusted CIDRs; allows outbound Tunnel, package, and backup traffic | Reference Tencent Cloud security group defined in [infra/main.tf](../infra/main.tf); reviewed and attached manually | OpenTofu (`infra/main.tf`) + manual attachment |
| Tencent Cloud COS bucket | Stores encrypted application backups | Single private bucket (`STANDARD` class) with versioning enabled. Only the `restic/cloudlab/` prefix is active. Lifecycle rule `restic-noncurrent-35d` expires noncurrent versions after 35 days, cleans expired delete markers, and aborts incomplete multipart uploads after 7 days | OpenTofu (`infra/main.tf`) |
| Tencent Cloud CAM identity | Grants host backups least-privilege access to COS | One scoped sub-user (`cloudlab-restic`) with one active API key pair and a dedicated custom object policy (`cloudlab-restic-objects`) limited to the backup prefix | Cloud console (manual; not managed by OpenTofu) |
| Cloudflare Tunnel | Terminates public HTTPS at Cloudflare and forwards `*.<domain>` to Traefik inside k3s | Single remotely managed Tunnel (`cloudlab`); connector runs in-cluster via `platform/cloudflared` | OpenTofu (`infra/main.tf`) + Flux (`platform/cloudflared`) |
| Public DNS records | Routes service subdomains to the Cloudflare Tunnel | 6 proxied CNAME records (`whoami`, `status`, `grafana`, `health-ingest`, `home`, `n8n`) under `CLOUDLAB_DOMAIN`; see [DNS and access control](dns.md) | External repository [dns-config](https://github.com/fullstackjam/dns-config) |
| GitHub repository & deploy key | Source of truth for Kubernetes manifests and SOPS ciphertext | One Flux-managed read/write deploy key registered during bootstrap or recovery | Flux bootstrap ([infra/bootstrap.sh](../infra/bootstrap.sh)) / [infra/restore.py](../infra/restore.py) |
| ntfy topic | Receives firing and resolved Alertmanager notifications and Uptime Kuma alerts | Single topic configured in `platform/kube-prometheus-stack/alertmanager.sops.yaml` and Kuma UI | SOPS Secret via Flux + Kuma setup |

## Management boundaries

| Control plane | What it owns | Source of truth |
| --- | --- | --- |
| OpenTofu | COS bucket and lifecycle rules, Cloudflare Tunnel and ingress config, reference Tencent Cloud security group, read-only CVM import | [infra/main.tf](../infra/main.tf) + private `.tfstate` outside Git |
| Flux GitOps | Gateway API CRDs, Traefik, cloudflared, kube-prometheus-stack, and all application workloads, PVCs, HTTPRoutes, and decrypted Secrets | [infra/flux/reconcile.yaml](../infra/flux/reconcile.yaml), [platform/](../platform/), [apps/](../apps/) |
| Host systemd | k3s service (`RequiresMountsFor=/data`) and daily backup timer (`cloudlab-backup.timer` / `cloudlab-backup.service`) | [infra/backup/](../infra/backup/) + `/etc/cloudlab/backup.env` on host |
| DNSControl (`dns-config`) | Public Cloudflare DNS records for `CLOUDLAB_DOMAIN` | [dns-config](https://github.com/fullstackjam/dns-config) |
| Manual / cloud console | Compute instance lifecycle, CAM sub-users/keys/policies, Cloudflare Access (if added), and 1Password inventory | Cloud provider console + `CloudLab Deployment` note |

## Storage and state tiers

All Kubernetes persistent volumes use k3s `local-path` under `/data/k3s/storage`. Requested PVC sizes do not enforce filesystem quotas; all volumes share `/data`, which is monitored by `CloudLabDataDiskUsageHigh` (see [monitoring](monitoring.md)).

| Tier | Component / PVC | Requested size | Backing store | Backup & recovery behavior |
| --- | --- | --- | --- | --- |
| Backed-up application state | Health Auto Export MongoDB (`apps/data-health-auto-export-mongo-0`) | `5Gi` | `/data/k3s/storage` → COS `restic/cloudlab/` | Logical dump (`mongodump`) encrypted by restic daily; restored by [infra/restore.py](../infra/restore.py) |
| Backed-up application state | Uptime Kuma (`apps/uptime-kuma`) | `5Gi` | `/data/k3s/storage` → COS `restic/cloudlab/` | Sanitized SQLite backup encrypted by restic daily; admin/notifications recreated during recovery |
| Local operational state | Prometheus (`apps/prometheus-...-0`) | `12Gi` | `/data/k3s/storage` only | Retained locally for 7 days or 8 GB max; not backed up to COS |
| Local operational state | Alertmanager (`apps/alertmanager-...-0`) | `1Gi` | `/data/k3s/storage` only | Local notification/silence state; config comes from Git/SOPS |
| Local operational state | Grafana (`apps/monitoring-grafana`) | `5Gi` | `/data/k3s/storage` only | Config, data sources, and pinned official dashboards come from Git/Flux; UI-only edits are not backed up |
| Local operational state | n8n (`apps/n8n`) | `5Gi` | `/data/k3s/storage` only | SQLite database and workflow state stored locally; not currently backed up to COS |
| Rebuildable cache | Health Auto Export server cache (`apps/health-auto-export-build-cache`) | `1Gi` | `/data/k3s/storage` only | Caches verified upstream server build across restarts; rebuilt automatically if cleared |

For historical archives stored in COS (such as the retired InfluxDB CSV snapshot tagged `influx-retirement`), see [backups](backups.md#retired-influxdb-archive).

## Component retirement checklist

Removing Kubernetes manifests from Git only stops in-cluster workloads. When retiring a component or external integration, check every layer that is not automatically pruned by Flux:

1. **Cluster storage**: Check `kubectl get pv` for `Released` volumes (especially those with `Retain` reclaim policy) and verify whether their directories under `/data/k3s/storage` should be deleted after taking a final backup.
2. **Object storage (COS)**: Inspect not only current objects under the retired prefix, but also **noncurrent versions**, **delete markers**, and **incomplete multipart uploads**, plus any obsolete lifecycle rules in [infra/main.tf](../infra/main.tf).
3. **Cloud IAM (CAM)**: Revoke and delete any dedicated sub-user API keys, detach and remove unused custom policies, and delete the retired sub-user.
4. **OpenTofu**: Remove obsolete resources or rules from [infra/main.tf](../infra/main.tf) and apply the plan so remote cloud state matches Git.
5. **Public DNS & routing**: Remove unused HTTPRoutes in Git and corresponding CNAME records in [dns-config](https://github.com/fullstackjam/dns-config).
6. **Deployment inventory & vault**: Update the `CloudLab Deployment` note in 1Password and archive (after upstream revocation) any credential items that are no longer used.

## Live inventory boundary

Keep this file provider-neutral and free of deployment-specific values. Record live identifiers in the credential vault's `CloudLab Deployment` note and read it back after any node replacement or resource change:

- Active host SSH destination and `/data` mount verification notes
- COS bucket full name, region, and `RESTIC_REPOSITORY` URL
- Cloudflare Tunnel UUID and public domain
- Active GitHub Flux deploy key ID
- `op://` references for SOPS age key, COS restic credentials, restic password, Kuma login, and ntfy URL
