"""Per-field & exact-match benchmark against dataset/sample_output.csv (37 cases)."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_csv(path: Path) -> Dict[str, Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


def _norm_alloc(raw: str) -> List[Tuple[str, str, float]]:
    items = json.loads(raw)
    return [
        (a["scope"]["scope_id"], a["ad_variant_id"], round(float(a["allocation_usd"]), 2))
        for a in items
    ]


def _norm_metrics(raw: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    items = json.loads(raw)
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for m in items:
        key = (m["scope"]["scope_id"], m["ad_variant_id"])
        p = m["primary"]
        s = m["secondary"]
        out[key] = {
            "p_val": round(float(p["value"]), 2) if p["value"] is not None else None,
            "p_st": p["status"],
            "s_val": round(float(s["value"]), 2) if s["value"] is not None else None,
            "s_st": s["status"],
            "meets": s["meets_limit"],
        }
    return out


def evaluate_sample(pred_csv: Path, gold_csv: Path) -> int:
    pred = _load_csv(pred_csv)
    gold = _load_csv(gold_csv)

    n = len(gold)
    alloc_set_ok = 0
    alloc_order_ok = 0
    unalloc_ok = 0
    metrics_ok = 0
    all_core_ok = 0

    diffs: List[str] = []

    for cid, g in gold.items():
        if cid not in pred:
            diffs.append(f"  {cid}: MISSING from predictions")
            continue
        p = pred[cid]

        g_alloc = _norm_alloc(g["allocations_json"])
        p_alloc = _norm_alloc(p["allocations_json"])
        a_set = sorted(g_alloc) == sorted(p_alloc)
        a_ord = g_alloc == p_alloc
        if a_set:
            alloc_set_ok += 1
        if a_ord:
            alloc_order_ok += 1

        g_un = round(float(g["unallocated_budget_usd"]), 2)
        p_un = round(float(p["unallocated_budget_usd"]), 2)
        u_ok = abs(g_un - p_un) <= 0.01
        if u_ok:
            unalloc_ok += 1

        g_met = _norm_metrics(g["decision_metrics_json"])
        p_met = _norm_metrics(p["decision_metrics_json"])
        m_ok = g_met == p_met
        if m_ok:
            metrics_ok += 1

        if a_set and u_ok and m_ok:
            all_core_ok += 1
        else:
            row_diff = [f"  {cid}:"]
            if not a_set:
                row_diff.append(f"    alloc gold={g_alloc} | pred={p_alloc}")
            if not u_ok:
                row_diff.append(f"    unalloc gold={g_un} | pred={p_un}")
            if not m_ok:
                missing_k = set(g_met) - set(p_met)
                extra_k = set(p_met) - set(g_met)
                val_diff = [
                    (k, g_met[k], p_met[k])
                    for k in set(g_met) & set(p_met)
                    if g_met[k] != p_met[k]
                ]
                if missing_k:
                    row_diff.append(f"    metrics missing keys={sorted(missing_k)}")
                if extra_k:
                    row_diff.append(f"    metrics extra keys={sorted(extra_k)}")
                for k, gv, pv in val_diff[:3]:
                    row_diff.append(f"    metric {k}: gold={gv} | pred={pv}")
            diffs.append("\n".join(row_diff))

    print("=== 37-SAMPLE DETERMINISTIC CORE BENCHMARK ===")
    print(f"Allocations (exact set+amounts): {alloc_set_ok}/{n}")
    print(f"Allocations (exact order):       {alloc_order_ok}/{n}")
    print(f"Unallocated budget exact:        {unalloc_ok}/{n}")
    print(f"Decision metrics exact:          {metrics_ok}/{n}")
    print(f"ALL CORE FIELDS EXACT:           {all_core_ok}/{n}")
    if diffs:
        print("\n=== DIFFS ===")
        for d in diffs:
            print(d)
    return 0 if all_core_ok == n else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate sample predictions against sample_output.csv")
    parser.add_argument("--pred", type=Path, default=REPO_ROOT / "out" / "sample_pred.csv")
    parser.add_argument("--gold", type=Path, default=REPO_ROOT / "dataset" / "sample_output.csv")
    args = parser.parse_args()
    return evaluate_sample(args.pred, args.gold)


if __name__ == "__main__":
    raise SystemExit(main())
