#!/usr/bin/env python3
"""GPU FinOps & SRE Audit CLI for KAITO and NVIDIA GPU pools on AKS.

Queries NVIDIA DCGM Exporter and vLLM metrics from Prometheus / Azure Monitor Managed Service
for Prometheus (or runs in --demo mode with sample snapshots) and classifies GPUs into
actionable states: EMPTY IDLE, LOADED & IDLE, UNDERUTILIZED, KV-CACHE SATURATED, or HEALTHY.

Usage:
    python3 gpu_finops_audit.py --demo
    python3 gpu_finops_audit.py --demo --window 24h --markdown
    python3 gpu_finops_audit.py --prometheus-url https://<ws>.prometheus.monitor.azure.com --window 24h --bearer-token <TOKEN>
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# Illustrative East US Pay-As-You-Go reference rates (USD/hour) for estimation purposes.
PRICING_SOURCE_LABEL = "Illustrative Azure Pay-As-You-Go rates (East US, USD/hr) - reconcile with Azure Retail Prices API / billing export"
AZURE_GPU_HOURLY_USD: dict[str, float] = {
    "Standard_NC4as_T4_v3": 0.526,
    "Standard_NV36ads_A10_v5": 1.65,
    "Standard_NC24ads_A100_v4": 3.67,
    "Standard_NC40ads_H100_v5": 6.98,
    "Standard_ND96isr_H100_v5": 98.32,
}

HOURS_PER_MONTH = 730


@dataclass
class GPUNodeSnapshot:
    node: str
    pool: str
    environment: str
    sku: str
    gpu_model: str
    gpu_util_pct: float
    vram_used_gib: float
    vram_total_gib: float
    kv_cache_pct: float | None  # Actual vLLM KV-Cache usage (0-100), if vLLM workload
    vllm_active_reqs: float | None
    throttle_bitmask: int
    xid_errors_window: int


def is_hw_or_thermal_throttled(bitmask: int) -> bool:
    """Check NVML clock throttle bits: hw_slowdown (8), sw_thermal (32), hw_thermal (64)."""
    return bool(bitmask & (8 | 32 | 64))


def load_demo_snapshots() -> list[GPUNodeSnapshot]:
    """Return representative AKS + KAITO GPU snapshots for offline testing."""
    return [
        GPUNodeSnapshot(
            node="aks-gpuempty-102938-vmss000000",
            pool="gpu-empty-dev",
            environment="dev",
            sku="Standard_NC4as_T4_v3",
            gpu_model="NVIDIA T4 (16GB)",
            gpu_util_pct=0.2,
            vram_used_gib=0.3,
            vram_total_gib=16.0,
            kv_cache_pct=None,
            vllm_active_reqs=None,
            throttle_bitmask=1,  # gpu_idle (normal)
            xid_errors_window=0,
        ),
        GPUNodeSnapshot(
            node="aks-kaito-phi4-vmss000001",
            pool="kaito-staging",
            environment="staging",
            sku="Standard_NC24ads_A100_v4",
            gpu_model="NVIDIA A100 (80GB)",
            gpu_util_pct=1.4,
            vram_used_gib=70.4,  # vLLM preallocated 88% of 80GB VRAM
            vram_total_gib=80.0,
            kv_cache_pct=0.0,
            vllm_active_reqs=0.0,
            throttle_bitmask=1,
            xid_errors_window=0,
        ),
        GPUNodeSnapshot(
            node="aks-gpua100-prod-vmss000002",
            pool="gpua100prod",
            environment="prod",
            sku="Standard_NC24ads_A100_v4",
            gpu_model="NVIDIA A100 (80GB)",
            gpu_util_pct=29.5,
            vram_used_gib=70.4,  # vLLM preallocated 88%
            vram_total_gib=80.0,
            kv_cache_pct=12.0,   # Actual KV-Cache usage is low!
            vllm_active_reqs=2.0,
            throttle_bitmask=0,
            xid_errors_window=0,
        ),
        GPUNodeSnapshot(
            node="aks-gpuh100-llm-vmss000003",
            pool="gpuh100llm",
            environment="prod",
            sku="Standard_NC40ads_H100_v5",
            gpu_model="NVIDIA H100 (80GB)",
            gpu_util_pct=86.2,
            vram_used_gib=72.0,
            vram_total_gib=80.0,
            kv_cache_pct=93.5,   # Real KV-Cache saturation!
            vllm_active_reqs=41.0,
            throttle_bitmask=32, # sw_thermal_slowdown
            xid_errors_window=2,
        ),
    ]


def query_prometheus(base_url: str, promql: str, token: str | None) -> list[dict]:
    url = f"{base_url.rstrip('/')}/api/v1/query?{urllib.parse.urlencode({'query': promql})}"
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            if payload.get("status") != "success":
                raise RuntimeError(f"Prometheus returned status={payload.get('status')}")
            return payload["data"]["result"]
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to query Prometheus ({url}): {exc}") from exc


def fetch_live_snapshots(prom_url: str, token: str | None, default_sku: str, window: str) -> list[GPUNodeSnapshot]:
    util_rows = query_prometheus(prom_url, f"avg by (node, modelName) (avg_over_time(DCGM_FI_DEV_GPU_UTIL[{window}]))", token)
    used_rows = query_prometheus(prom_url, f"avg by (node) (avg_over_time(DCGM_FI_DEV_FB_USED[{window}]))", token)
    free_rows = query_prometheus(prom_url, f"avg by (node) (avg_over_time(DCGM_FI_DEV_FB_FREE[{window}]))", token)
    thr_rows = query_prometheus(prom_url, f"max by (node) (max_over_time(DCGM_FI_DEV_CLOCK_THROTTLE_REASONS[{window}]))", token)
    xid_rows = query_prometheus(prom_url, f"sum by (node) (increase(DCGM_FI_DEV_XID_ERRORS[{window}]))", token)

    used_map = {r["metric"].get("node", "unknown"): float(r["value"][1]) / 1024.0 for r in used_rows}
    free_map = {r["metric"].get("node", "unknown"): float(r["value"][1]) / 1024.0 for r in free_rows}
    thr_map = {r["metric"].get("node", "unknown"): int(float(r["value"][1])) for r in thr_rows}
    xid_map = {r["metric"].get("node", "unknown"): int(float(r["value"][1])) for r in xid_rows}

    snapshots: list[GPUNodeSnapshot] = []
    for row in util_rows:
        node = row["metric"].get("node", "unknown")
        model = row["metric"].get("modelName", "NVIDIA GPU")
        used_gib = used_map.get(node, 0.0)
        free_gib = free_map.get(node, 0.0)
        total_gib = max(used_gib + free_gib, 1.0)
        snapshots.append(
            GPUNodeSnapshot(
                node=node,
                pool=node.split("-")[1] if "-" in node else "gpu-pool",
                environment="prod",
                sku=default_sku,
                gpu_model=model,
                gpu_util_pct=float(row["value"][1]),
                vram_used_gib=used_gib,
                vram_total_gib=total_gib,
                kv_cache_pct=None,
                vllm_active_reqs=None,
                throttle_bitmask=thr_map.get(node, 0),
                xid_errors_window=xid_map.get(node, 0),
            )
        )
    return snapshots


def evaluate_snapshot(s: GPUNodeSnapshot) -> tuple[str, str, float]:
    """Return (status, recommendation, estimated_monthly_savings_usd)."""
    hourly = AZURE_GPU_HOURLY_USD.get(s.sku, 3.67)
    monthly_cost = hourly * HOURS_PER_MONTH
    fb_pct = (s.vram_used_gib / s.vram_total_gib) * 100.0
    throttled = is_hw_or_thermal_throttled(s.throttle_bitmask)

    if s.xid_errors_window > 0 or (s.kv_cache_pct is not None and s.kv_cache_pct > 90.0):
        reasons = []
        if s.xid_errors_window > 0:
            reasons.append(f"{s.xid_errors_window} Xid error(s)")
        if s.kv_cache_pct is not None and s.kv_cache_pct > 90.0:
            reasons.append(f"KV-Cache {s.kv_cache_pct:.1f}%")
        if throttled:
            reasons.append(f"throttle bitmask={s.throttle_bitmask}")
        return (
            "SRE CRITICAL",
            f"{', '.join(reasons)} -> Preventive cordon/drain, inspect cooling/power, or scale out InferenceSet",
            0.0,
        )
    if s.gpu_util_pct < 5.0 and fb_pct < 5.0:
        return (
            "EMPTY IDLE NODE",
            "Compute < 5% & VRAM < 5% -> Release/reclaim empty GPU VM via Karpenter/NAP or Cluster Autoscaler",
            monthly_cost * 0.85,
        )
    if s.gpu_util_pct < 5.0 and (s.vllm_active_reqs == 0.0 or fb_pct >= 5.0):
        return (
            "LOADED & IDLE",
            "Model resident in VRAM with 0 active traffic -> Consolidate workloads or scale-to-zero off-hours",
            monthly_cost * 0.70,
        )
    if s.kv_cache_pct is not None and s.kv_cache_pct < 15.0:
        return (
            "LOW KV-CACHE",
            f"vLLM KV-Cache only {s.kv_cache_pct:.0f}% despite {fb_pct:.0f}% preallocated VRAM -> Right-size SKU or consolidate",
            monthly_cost * 0.45,
        )
    if throttled:
        return (
            "THROTTLED (SRE)",
            f"Active hardware/thermal clock slowdown (bitmask={s.throttle_bitmask}) -> Inspect node health",
            0.0,
        )
    return ("HEALTHY", "Balanced utilization; maintain continuous DCGM + vLLM monitoring.", 0.0)


def render_report(snapshots: list[GPUNodeSnapshot], window: str, mode_label: str, as_markdown: bool = False) -> str:
    lines: list[str] = []
    total_monthly = 0.0
    total_savings = 0.0

    if as_markdown:
        lines.append("# AKS + KAITO GPU FinOps & SRE Audit\n")
        lines.append(f"- **Evaluated Time Window:** `{window}` ({mode_label})")
        lines.append(f"- **Pricing Reference:** {PRICING_SOURCE_LABEL}\n")
        lines.append("| Node Pool | Azure VM SKU | GPU Util | FB Allocated | vLLM KV-Cache | Xid / Throttle | Status | Est. Savings/mo | Recommendation |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
    else:
        lines.append("=" * 116)
        lines.append("  AKS + KAITO NVIDIA GPU FINOPS & SRE AUDIT (DCGM + vLLM TELEMETRY)")
        lines.append(f"  Window: {window} ({mode_label})")
        lines.append(f"  Pricing: {PRICING_SOURCE_LABEL}")
        lines.append("=" * 116)

    for s in snapshots:
        hourly = AZURE_GPU_HOURLY_USD.get(s.sku, 3.67)
        monthly = hourly * HOURS_PER_MONTH
        fb_pct = (s.vram_used_gib / s.vram_total_gib) * 100.0
        kv_str = f"{s.kv_cache_pct:.1f}%" if s.kv_cache_pct is not None else "n/a"
        thr_str = f"THROTTLE({s.throttle_bitmask})" if is_hw_or_thermal_throttled(s.throttle_bitmask) else "OK"
        status, rec, savings = evaluate_snapshot(s)
        total_monthly += monthly
        total_savings += savings

        if as_markdown:
            lines.append(
                f"| `{s.pool}` ({s.environment}) | `{s.sku}` | {s.gpu_util_pct:.1f}% | "
                f"{s.vram_used_gib:.1f}/{s.vram_total_gib:.0f} GiB ({fb_pct:.0f}%) | {kv_str} | "
                f"{s.xid_errors_window} Xid / {thr_str} | **{status}** | "
                f"${savings:,.0f} | {rec} |"
            )
        else:
            lines.append(f"\n[{status}] Pool: {s.pool} ({s.environment}) | Node: {s.node}")
            lines.append(
                f"  SKU: {s.sku} (~${monthly:,.0f}/mo) | {s.gpu_model} | "
                f"Compute: {s.gpu_util_pct:.1f}% | FB VRAM: {s.vram_used_gib:.1f}/{s.vram_total_gib:.0f} GiB ({fb_pct:.0f}%) | "
                f"KV-Cache: {kv_str} | Xid({window}): {s.xid_errors_window} | Clock: {thr_str}"
            )
            lines.append(f"  -> Action: {rec}")
            if savings > 0:
                lines.append(f"  -> Est. monthly savings: ~${savings:,.0f}/mo")

    pct_savings = (total_savings / total_monthly * 100.0) if total_monthly else 0.0
    if as_markdown:
        lines.append(
            f"\n**Summary ({window}):** Est. baseline monthly spend `${total_monthly:,.0f}/mo` | "
            f"Est. FinOps savings potential: **`${total_savings:,.0f}/mo` ({pct_savings:.1f}%)**."
        )
    else:
        lines.append("\n" + "-" * 116)
        lines.append(
            f"  SUMMARY ({window}): Est. monthly spend: ${total_monthly:,.0f} | "
            f"FinOps savings potential: ${total_savings:,.0f}/mo ({pct_savings:.1f}%)"
        )
        lines.append("=" * 116)

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="FinOps & SRE GPU audit CLI for KAITO on AKS.")
    parser.add_argument("--demo", action="store_true", help="Run offline with representative sample snapshots.")
    parser.add_argument("--prometheus-url", help="Base URL of Prometheus / Azure Managed Prometheus.")
    parser.add_argument("--bearer-token", help="Optional Bearer token (e.g., Entra ID access token).")
    parser.add_argument("--default-sku", default="Standard_NC24ads_A100_v4", help="Fallback VM SKU for cost estimate.")
    parser.add_argument("--window", default="24h", help="Prometheus aggregation window (e.g., 1h, 6h, 24h, 7d).")
    parser.add_argument("--markdown", action="store_true", help="Render output as a Markdown table.")
    args = parser.parse_args()

    if args.demo or not args.prometheus_url:
        snapshots = load_demo_snapshots()
        mode_label = "offline demo dataset"
    else:
        snapshots = fetch_live_snapshots(args.prometheus_url, args.bearer_token, args.default_sku, args.window)
        mode_label = f"live Prometheus: {args.prometheus_url}"

    print(render_report(snapshots, window=args.window, mode_label=mode_label, as_markdown=args.markdown))
    return 0


if __name__ == "__main__":
    sys.exit(main())
