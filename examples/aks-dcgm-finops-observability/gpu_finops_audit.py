#!/usr/bin/env python3
"""GPU FinOps & SRE Audit CLI for KAITO and NVIDIA GPU pools on AKS.

Queries NVIDIA DCGM Exporter metrics from Prometheus / Azure Monitor Managed Service
for Prometheus (or runs in --demo mode with sample snapshots) and outputs actionable
FinOps savings estimates and SRE reliability warnings.

Usage:
    python3 gpu_finops_audit.py --demo
    python3 gpu_finops_audit.py --prometheus-url https://<ws>.prometheus.monitor.azure.com --bearer-token <TOKEN> --markdown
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
# Always verify current rates in the Azure Pricing Calculator / Retail Prices API.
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
    temp_c: float
    xid_errors_24h: int


def load_demo_snapshots() -> list[GPUNodeSnapshot]:
    """Return representative AKS + KAITO GPU snapshots for offline testing."""
    return [
        GPUNodeSnapshot(
            node="aks-gput4dev-102938-vmss000000",
            pool="gput4dev",
            environment="dev",
            sku="Standard_NC4as_T4_v3",
            gpu_model="NVIDIA T4 (16GB)",
            gpu_util_pct=11.4,
            vram_used_gib=3.1,
            vram_total_gib=16.0,
            temp_c=44.0,
            xid_errors_24h=0,
        ),
        GPUNodeSnapshot(
            node="aks-kaito-phi4-vmss000001",
            pool="kaito-staging",
            environment="staging",
            sku="Standard_NC24ads_A100_v4",
            gpu_model="NVIDIA A100 (80GB)",
            gpu_util_pct=1.8,
            vram_used_gib=18.2,
            vram_total_gib=80.0,
            temp_c=37.0,
            xid_errors_24h=0,
        ),
        GPUNodeSnapshot(
            node="aks-gpua100-prod-vmss000002",
            pool="gpua100prod",
            environment="prod",
            sku="Standard_NC24ads_A100_v4",
            gpu_model="NVIDIA A100 (80GB)",
            gpu_util_pct=29.5,
            vram_used_gib=17.4,
            vram_total_gib=80.0,
            temp_c=56.0,
            xid_errors_24h=0,
        ),
        GPUNodeSnapshot(
            node="aks-gpuh100-llm-vmss000003",
            pool="gpuh100llm",
            environment="prod",
            sku="Standard_NC40ads_H100_v5",
            gpu_model="NVIDIA H100 (80GB)",
            gpu_util_pct=84.2,
            vram_used_gib=75.1,
            vram_total_gib=80.0,
            temp_c=78.0,
            xid_errors_24h=2,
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


def fetch_live_snapshots(prom_url: str, token: str | None, default_sku: str) -> list[GPUNodeSnapshot]:
    util_rows = query_prometheus(prom_url, "avg by (node, modelName) (DCGM_FI_DEV_GPU_UTIL)", token)
    used_rows = query_prometheus(prom_url, "avg by (node) (DCGM_FI_DEV_FB_USED)", token)
    free_rows = query_prometheus(prom_url, "avg by (node) (DCGM_FI_DEV_FB_FREE)", token)
    temp_rows = query_prometheus(prom_url, "max by (node) (DCGM_FI_DEV_GPU_TEMP)", token)
    xid_rows = query_prometheus(prom_url, "sum by (node) (increase(DCGM_FI_DEV_XID_ERRORS[24h]))", token)

    used_map = {r["metric"].get("node", "unknown"): float(r["value"][1]) / 1024.0 for r in used_rows}
    free_map = {r["metric"].get("node", "unknown"): float(r["value"][1]) / 1024.0 for r in free_rows}
    temp_map = {r["metric"].get("node", "unknown"): float(r["value"][1]) for r in temp_rows}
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
                temp_c=temp_map.get(node, 0.0),
                xid_errors_24h=xid_map.get(node, 0),
            )
        )
    return snapshots


def evaluate_snapshot(s: GPUNodeSnapshot) -> tuple[str, str, float]:
    """Return (status, recommendation, estimated_monthly_savings_usd)."""
    hourly = AZURE_GPU_HOURLY_USD.get(s.sku, 3.67)
    monthly_cost = hourly * HOURS_PER_MONTH
    vram_pct = (s.vram_used_gib / s.vram_total_gib) * 100.0

    if s.xid_errors_24h > 0:
        return (
            "SRE CRITICAL",
            f"{s.xid_errors_24h} Xid error(s) + VRAM {vram_pct:.0f}% -> Preventive cordon/drain & tune vLLM KV-Cache",
            0.0,
        )
    if s.gpu_util_pct < 5.0:
        return (
            "IDLE WASTE",
            "GPU < 5% -> Enable KEDA scale-to-zero + Karpenter/NAP or deallocate off-hours Workspace",
            monthly_cost * 0.70,
        )
    if vram_pct < 30.0 and s.environment in {"dev", "staging", "qa"}:
        return (
            "UNDERUTILIZED (DEV)",
            "Consider GPU Operator Time-Slicing (4x) to consolidate dev/QA workloads",
            monthly_cost * 0.60,
        )
    if vram_pct < 35.0 and s.environment == "prod" and s.vram_total_gib >= 40.0:
        return (
            "MIG CANDIDATE",
            "VRAM < 35% on 80GB GPU -> Evaluate MIG partitioning or a smaller GPU SKU",
            monthly_cost * 0.45,
        )
    if vram_pct > 92.0:
        return (
            "OOM RISK",
            "VRAM > 92% -> Reduce max-model-len / enable FP8 quantization or scale out",
            0.0,
        )
    return ("HEALTHY", "Balanced utilization; maintain continuous DCGM monitoring.", 0.0)


def render_report(snapshots: list[GPUNodeSnapshot], as_markdown: bool = False) -> str:
    lines: list[str] = []
    total_monthly = 0.0
    total_savings = 0.0

    if as_markdown:
        lines.append("# AKS + KAITO GPU FinOps & SRE Audit\n")
        lines.append("| Node Pool | Azure VM SKU | GPU Util | VRAM | Temp / Xid | Status | Est. Savings/mo | Recommendation |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |")
    else:
        lines.append("=" * 108)
        lines.append("  AKS + KAITO NVIDIA GPU FINOPS & SRE AUDIT (DCGM TELEMETRY)")
        lines.append("=" * 108)

    for s in snapshots:
        hourly = AZURE_GPU_HOURLY_USD.get(s.sku, 3.67)
        monthly = hourly * HOURS_PER_MONTH
        vram_pct = (s.vram_used_gib / s.vram_total_gib) * 100.0
        status, rec, savings = evaluate_snapshot(s)
        total_monthly += monthly
        total_savings += savings

        if as_markdown:
            lines.append(
                f"| `{s.pool}` ({s.environment}) | `{s.sku}` | {s.gpu_util_pct:.1f}% | "
                f"{s.vram_used_gib:.1f}/{s.vram_total_gib:.0f} GiB ({vram_pct:.0f}%) | "
                f"{s.temp_c:.0f}C / {s.xid_errors_24h} Xid | **{status}** | "
                f"${savings:,.0f} | {rec} |"
            )
        else:
            lines.append(f"\n[{status}] Pool: {s.pool} ({s.environment}) | Node: {s.node}")
            lines.append(
                f"  SKU: {s.sku} (~${monthly:,.0f}/mo) | {s.gpu_model} | "
                f"Compute: {s.gpu_util_pct:.1f}% | VRAM: {s.vram_used_gib:.1f}/{s.vram_total_gib:.0f} GiB ({vram_pct:.0f}%) | "
                f"Temp: {s.temp_c:.0f}C | Xid(24h): {s.xid_errors_24h}"
            )
            lines.append(f"  -> Action: {rec}")
            if savings > 0:
                lines.append(f"  -> Est. monthly savings: ~${savings:,.0f}/mo")

    pct_savings = (total_savings / total_monthly * 100.0) if total_monthly else 0.0
    if as_markdown:
        lines.append(
            f"\n**Summary:** Est. baseline monthly spend `${total_monthly:,.0f}/mo` | "
            f"Est. FinOps savings potential: **`${total_savings:,.0f}/mo` ({pct_savings:.1f}%)**."
        )
    else:
        lines.append("\n" + "-" * 108)
        lines.append(
            f"  SUMMARY: Est. monthly spend: ${total_monthly:,.0f} | "
            f"FinOps savings potential: ${total_savings:,.0f}/mo ({pct_savings:.1f}%)"
        )
        lines.append("=" * 108)

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="FinOps & SRE GPU audit CLI for KAITO on AKS.")
    parser.add_argument("--demo", action="store_true", help="Run offline with representative sample snapshots.")
    parser.add_argument("--prometheus-url", help="Base URL of Prometheus / Azure Managed Prometheus.")
    parser.add_argument("--bearer-token", help="Optional Bearer token (e.g., Entra ID access token).")
    parser.add_argument("--default-sku", default="Standard_NC24ads_A100_v4", help="Fallback VM SKU for cost estimate.")
    parser.add_argument("--markdown", action="store_true", help="Render output as a Markdown table.")
    args = parser.parse_args()

    if args.demo or not args.prometheus_url:
        snapshots = load_demo_snapshots()
    else:
        snapshots = fetch_live_snapshots(args.prometheus_url, args.bearer_token, args.default_sku)

    print(render_report(snapshots, as_markdown=args.markdown))
    return 0


if __name__ == "__main__":
    sys.exit(main())
