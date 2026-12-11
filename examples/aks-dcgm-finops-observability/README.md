# KAITO on AKS: DCGM Observability, Grafana Dashboards & GPU FinOps

This cookbook recipe demonstrates an end-to-end **Observability, SRE, and FinOps** setup for [KAITO](https://github.com/kaito-project/kaito) inference workloads running on **Azure Kubernetes Service (AKS)**.

Deploying open-weight LLMs with KAITO takes minutes, but operating GPU workloads sustainably in production requires answering four day-2 questions:
1. **Are provisioned GPUs actually being used**, or sitting idle (`< 5%` compute) burning budget?
2. **How close is vLLM's KV-Cache to VRAM saturation**, risking `CUDA OutOfMemoryError`?
3. **Are there silent NVIDIA hardware/driver errors (`Xid`)** or thermal throttling degrading latency (TTFT/TPOT)?
4. **How can we safely right-size or scale inference workloads to zero** outside business hours?

![KAITO AKS DCGM & FinOps Observability Architecture](./architecture-dcgm-finops.png)

---

## What's Included

```text
examples/aks-dcgm-finops-observability/
├── README.md                                 # Step-by-step guide
├── architecture-dcgm-finops.png              # Reference telemetry & FinOps pipeline
├── workspace-phi4-vllm-tuned.yaml            # KAITO Workspace (kaito.sh/v1beta1) with vLLM tuning ConfigMap
├── kaito-servicemonitor.yaml                 # Prometheus ServiceMonitor for KAITO vLLM /metrics
├── ama-metrics-dcgm-configmap.yaml           # Azure Managed Prometheus scrape config (dcgmexporter=true + keep-list)
├── prometheus-gpu-finops-alerts.yaml         # PrometheusRule alerts (Idle GPU, VRAM OOM, Xid, Temp, vLLM queue)
├── grafana-aks-kaito-finops-dashboard.json   # Ready-to-import Grafana dashboard (DCGM + KAITO vLLM)
├── keda-scale-to-zero-vllm.yaml              # Optional KEDA ScaledObject for scale-to-zero inference
└── gpu_finops_audit.py                       # Zero-dependency Python CLI to audit GPU utilization & savings
```

---

## Prerequisites

- An **AKS cluster** with the [AI toolchain operator (KAITO) add-on](https://learn.microsoft.com/en-us/azure/aks/ai-toolchain-operator) enabled (or KAITO installed via Helm).
- **Azure Monitor Managed Service for Prometheus** and **Azure Managed Grafana** (or `kube-prometheus-stack`).
- `kubectl` configured against your cluster.
- Python 3.10+ (only required if running the optional `gpu_finops_audit.py` CLI).

To enable the KAITO add-on on an existing AKS cluster:

```bash
az aks update \
  --resource-group <YOUR_RESOURCE_GROUP> \
  --name <YOUR_AKS_CLUSTER> \
  --enable-ai-toolchain-operator
```

---

## Step 1 — Deploy a Tuned KAITO Inference Workspace

`workspace-phi4-vllm-tuned.yaml` deploys a `microsoft/Phi-4-mini-instruct` workspace with a custom vLLM `ConfigMap` that enables **prefix caching** (reducing compute cost on shared system prompts) and bounds `gpu-memory-utilization` to reduce KV-Cache OOM risk:

```bash
kubectl create namespace ai-inference --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f workspace-phi4-vllm-tuned.yaml
kubectl get workspace -n ai-inference -w
```

Once the Workspace service is created, label it and apply `kaito-servicemonitor.yaml` to scrape vLLM's built-in Prometheus `/metrics` endpoint (port `http` -> `5000`):

```bash
kubectl label svc workspace-phi-4-mini-tuned -n ai-inference kaito.sh/workspace=workspace-phi-4-mini-tuned --overwrite
kubectl apply -f kaito-servicemonitor.yaml
```

---

## Step 2 — Enable NVIDIA DCGM Scraping in Azure Managed Prometheus

By default, `kubectl top nodes` does not report GPU compute utilization, VRAM consumption, temperature, or hardware errors. Apply `ama-metrics-dcgm-configmap.yaml` in `kube-system` to enable `dcgmexporter = true` with a **curated metric keep-list** (avoiding unnecessary Prometheus ingestion costs):

```bash
kubectl apply -f ama-metrics-dcgm-configmap.yaml
```

Key DCGM metrics collected:
- `DCGM_FI_DEV_GPU_UTIL`: GPU compute utilization (%)
- `DCGM_FI_DEV_FB_USED` / `DCGM_FI_DEV_FB_FREE`: Framebuffer VRAM allocated vs. free (MiB)
- `DCGM_FI_PROF_GR_ENGINE_ACTIVE`: Active graphics/compute engine ratio (useful for MIG slices)
- `DCGM_FI_DEV_CLOCK_THROTTLE_REASONS`: Portable NVML bitmask for hardware/thermal clock slowdowns
- `DCGM_FI_DEV_GPU_TEMP`: GPU temperature (°C)
- `DCGM_FI_DEV_POWER_USAGE`: Power draw (Watts)
- `DCGM_FI_DEV_XID_ERRORS`: NVIDIA hardware/driver Xid error counter

---

## Step 3 — Apply SRE & FinOps Prometheus Alert Rules

Apply the alerting rules in `prometheus-gpu-finops-alerts.yaml` (compatible with `kube-prometheus-stack` or adaptable into Azure Monitor Prometheus Rule Groups):

```bash
kubectl apply -f prometheus-gpu-finops-alerts.yaml
```

### Core PromQL Queries Included

> **Why vLLM needs its own KV-Cache & request metrics:** vLLM preallocates GPU memory up to `gpu-memory-utilization` (e.g., `0.88`) on startup, so `DCGM_FI_DEV_FB_USED` stays near that fraction even on healthy, idle pods. Pairing DCGM with `vllm:kv_cache_usage_perc` and `vllm:num_requests_running` prevents false VRAM alerts and clearly separates **loaded-but-idle** GPUs from **empty** GPU nodes.

| Alert / Goal | PromQL Signal | Actionable Outcome |
| :--- | :--- | :--- |
| **Loaded & Idle GPU (FinOps)** | `DCGM_FI_DEV_GPU_UTIL < 5` + VRAM `>= 5%` + `vllm:num_requests_running == 0` (`30m`) | Consolidate workloads or scale-to-zero / deallocate off-hours. |
| **Empty Idle GPU Node (FinOps)** | `DCGM_FI_DEV_GPU_UTIL < 5` + `FB_USED / total < 5%` (`30m`) | Verify Karpenter/NAP or Cluster Autoscaler reclaims the empty GPU VM. |
| **Low vLLM KV-Cache (FinOps)** | `vllm:kv_cache_usage_perc < 0.15` while active (`2h`) | Right-size GPU SKU or consolidate inference traffic. |
| **vLLM KV-Cache Saturation (SRE)** | `vllm:kv_cache_usage_perc > 0.90` (`5m`) | Tune `max-model-len` / `max-num-seqs` or scale out via `InferenceSet`. |
| **NVIDIA Xid Errors (SRE)** | `increase(DCGM_FI_DEV_XID_ERRORS[5m]) > 0` | Detect hardware faults early for preventive node `cordon`/`drain`. |
| **Hardware/Thermal Throttling (SRE)** | `DCGM_FI_DEV_CLOCK_THROTTLE_REASONS` bits `8`, `32`, `64` (`5m`) | Portable across GPU SKUs (avoids hard-coding a single °C threshold). |
| **vLLM Request Queue** | `sum by (namespace, pod) (vllm:num_requests_waiting) > 10` (`5m`) | Detect inference saturation before TTFT/TPOT SLO breach. |

---

## Step 4 — Import the Grafana Dashboard

1. Open **Azure Managed Grafana** (or your self-hosted Grafana instance).
2. Navigate to **Dashboards → New → Import**.
3. Upload `grafana-aks-kaito-finops-dashboard.json`.
4. Select your **Azure Monitor Managed Service for Prometheus** (or Prometheus) data source.

The dashboard displays fleet-wide GPU compute utilization, idle GPU count, VRAM saturation ratio, NVIDIA Xid errors, vLLM waiting/running requests, and GPU temperature/power trends.

---

## Step 5 — Optional: Scale-to-Zero with KEDA & FinOps CLI Audit

### KEDA Scale-to-Zero for Intermittent Workloads
For standalone staging or business-hours-only vLLM deployments sharing the same AKS cluster, `keda-scale-to-zero-vllm.yaml` provides a reference `ScaledObject` with `idleReplicaCount: 0` and a 15-minute `cooldownPeriod` (avoiding frequent model cold starts while letting Karpenter/Cluster Autoscaler reclaim idle GPU VMs).

> **Note:** Avoid pointing a generic KEDA `ScaledObject` directly at a StatefulSet/Deployment owned by a KAITO `Workspace` reconciler. For native KAITO autoscaling, use `InferenceSet` with the official [KAITO Autoscaling guide](https://kaito-project.github.io/kaito/docs/autoscaling).

### Local FinOps CLI Audit (No Cluster Required to Try)
Run the zero-dependency audit script in demo mode to preview how DCGM + vLLM telemetry classifies nodes (**Empty Idle**, **Loaded & Idle**, **Low KV-Cache**, **SRE Critical**) and prints the evaluated window and pricing source alongside each estimate:

```bash
python3 gpu_finops_audit.py --demo --window 24h
```

Or query your live Prometheus / Azure Managed Prometheus endpoint and export a Markdown report:

```bash
python3 gpu_finops_audit.py \
  --prometheus-url "https://<YOUR_WORKSPACE>.prometheus.monitor.azure.com" \
  --window 24h \
  --bearer-token "$AZURE_PROM_TOKEN" \
  --markdown
```

---

## Troubleshooting Tips

- **No DCGM metrics appearing in Prometheus:** Confirm your GPU node pool exposes `dcgm-exporter` (enabled natively on AKS managed GPU pools, or deployed by the NVIDIA GPU Operator) and check `ama-metrics` pod logs in `kube-system`.
- **Running NVIDIA GPU Operator alongside KAITO on AKS:** If you add separate non-KAITO GPU node pools managed by the NVIDIA GPU Operator (for Time-Slicing or dynamic MIG), create those pools with `--gpu-driver none` to avoid driver conflicts with AKS-managed GPU drivers.

---

## Cleanup

```bash
kubectl delete -f prometheus-gpu-finops-alerts.yaml --ignore-not-found
kubectl delete -f kaito-servicemonitor.yaml --ignore-not-found
kubectl delete -f workspace-phi4-vllm-tuned.yaml --ignore-not-found
kubectl delete namespace ai-inference --ignore-not-found
```
