"""Narrow read-only tool suite and forced submit_plan tool for the agent loop."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any, Dict, List, Set

from code.contract import CaseOutput, validate_case_output
from code.domain.solver import CaseDossier, _build_evidence_refs, _build_fallback_rationale


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_case_dossier",
            "description": (
                "Return cutoff-filtered eligible scopes, deliveries, outcome/secondary reports, "
                "active ad_limits, decision_metrics, and canonical budget allocations for this case."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_creative_context",
            "description": (
                "Return ad creative metadata, controlled ab_tests, video_segment_metrics, "
                "and campaign brief excerpt for this case."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_ad_media",
            "description": (
                "Inspect local media file metadata (format, bytes, image dimensions) for a specific ad_id."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ad_id": {"type": "string", "description": "The ad_variant_id to inspect (e.g. ad_13)."}
                },
                "required": ["ad_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_plan",
            "description": (
                "Submit the final structured budget allocation, creative recommendations, "
                "A/B comparisons, evidence references, and rationale for deterministic gate verification."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "allocations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "ad_variant_id": {"type": "string"},
                                "scope": {
                                    "type": "object",
                                    "properties": {"scope_id": {"type": "string"}},
                                    "required": ["scope_id"],
                                },
                                "allocation_usd": {"type": "number"},
                            },
                            "required": ["ad_variant_id", "scope", "allocation_usd"],
                        },
                    },
                    "unallocated_budget_usd": {"type": "number"},
                    "creative_recommendations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "ad_variant_id": {"type": "string"},
                                "element": {"type": "string"},
                                "reference": {"type": "string"},
                                "proposed_change": {"type": "string"},
                                "reason": {"type": "string"},
                                "source_id": {"type": "string"},
                            },
                            "required": [
                                "ad_variant_id",
                                "element",
                                "reference",
                                "proposed_change",
                                "reason",
                                "source_id",
                            ],
                        },
                    },
                    "comparisons": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": ["analyzed", "proposed"]},
                                "comparison_id": {"type": ["string", "null"]},
                                "arms": {"type": "array", "items": {"type": "string"}},
                                "varied": {"type": "array", "items": {"type": "string"}},
                                "held_fixed": {"type": "array", "items": {"type": "string"}},
                                "finding": {"type": "string"},
                            },
                            "required": ["status", "arms", "varied", "held_fixed", "finding"],
                        },
                    },
                    "evidence_refs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source_id": {"type": "string"},
                                "detail": {"type": "string"},
                            },
                            "required": ["source_id", "detail"],
                        },
                    },
                    "rationale": {"type": "string"},
                },
                "required": [
                    "allocations",
                    "unallocated_budget_usd",
                    "creative_recommendations",
                    "comparisons",
                    "evidence_refs",
                    "rationale",
                ],
            },
        },
    },
]


def _jpeg_dimensions(path: Path) -> Dict[str, int]:
    """Minimal stdlib JPEG header dimension parser (no PIL needed)."""
    try:
        data = path.read_bytes()
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                break
            marker = data[i + 1]
            length = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return {"width_px": w, "height_px": h}
            i += 2 + length
    except OSError:
        pass
    return {}


class ToolSession:
    """Case-scoped read-only tool executor that tracks opened source IDs for citation guarding."""

    def __init__(self, dossier: CaseDossier, dataset_dir: Path, max_media_calls: int = 3) -> None:
        self.dossier = dossier
        self.dataset_dir = Path(dataset_dir)
        self.max_media_calls = max_media_calls
        self.media_calls = 0
        self.opened_source_ids: Set[str] = {dossier.request.case_id}

    def execute(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "get_case_dossier":
            return self._get_case_dossier()
        if name == "get_creative_context":
            return self._get_creative_context()
        if name == "inspect_ad_media":
            return self._inspect_ad_media(str(arguments.get("ad_id", "")))
        return {"error": f"Unknown read-only tool: {name}"}

    def _get_case_dossier(self) -> Dict[str, Any]:
        d = self.dossier
        for s in d.scopes:
            self.opened_source_ids.add(s["scope_id"])
        for c in d.candidates:
            self.opened_source_ids.add(c.ad_id)
            for dl in c.deliveries:
                self.opened_source_ids.add(dl["delivery_id"])
            for o in c.outcome_reports:
                self.opened_source_ids.add(o["report_id"])
            for sr in c.secondary_reports:
                self.opened_source_ids.add(sr["report_id"])
            if c.ad_limit is not None:
                self.opened_source_ids.add(c.ad_limit["limit_id"])

        return {
            "case_id": d.request.case_id,
            "as_of": d.request.as_of,
            "budget_usd": d.request.budget_usd,
            "objective": d.request.objective,
            "secondary_guardrail": {
                "metric": d.request.secondary_metric,
                "operator": d.request.secondary_operator,
                "limit_pct": d.request.secondary_limit_pct,
            },
            "scopes": [
                {
                    "scope_id": s["scope_id"],
                    "region": s.get("region") or s.get("country"),
                    "channel": s.get("channel"),
                    "audience": s.get("audience"),
                    "eligible": s.get("eligible"),
                    "max_spend_usd": s.get("max_spend_usd"),
                }
                for s in d.scopes
            ],
            "ad_limits": [
                {
                    "limit_id": lim["limit_id"],
                    "scope_id": lim["scope_id"],
                    "ad_id": lim["ad_id"],
                    "max_spend_usd": lim["max_spend_usd"],
                    "reported_on": lim.get("reported_on"),
                    "reason": lim.get("reason"),
                }
                for lim in d.ad_limits.values()
            ],
            "decision_metrics": [c.to_decision_metric_dict() for c in d.candidates],
            "canonical_allocations": d.canonical_allocations,
            "canonical_unallocated_usd": d.canonical_unallocated_usd,
            "evidence_refs": _build_evidence_refs(d),
            "fallback_rationale": _build_fallback_rationale(d),
        }

    def _get_creative_context(self) -> Dict[str, Any]:
        d = self.dossier
        self.opened_source_ids.add(d.request.campaign_id)
        for aid in d.ads:
            self.opened_source_ids.add(aid)
        for ab in d.ab_tests:
            self.opened_source_ids.add(ab["comparison_id"])
            if ab.get("arm_id"):
                self.opened_source_ids.add(ab["arm_id"])
        for vs in d.video_segments:
            if vs.get("segment_report_id"):
                self.opened_source_ids.add(vs["segment_report_id"])
            if vs.get("delivery_id"):
                self.opened_source_ids.add(vs["delivery_id"])

        return {
            "campaign_id": d.request.campaign_id,
            "ads": list(d.ads.values()),
            "ab_tests": d.ab_tests,
            "video_segments": d.video_segments,
            "campaign_brief_excerpt": d.brief_text[:2000],
        }

    def _inspect_ad_media(self, ad_id: str) -> Dict[str, Any]:
        if self.media_calls >= self.max_media_calls:
            return {"error": f"Media inspection budget ({self.max_media_calls}) reached."}
        self.media_calls += 1
        ad = self.dossier.ads.get(ad_id)
        if not ad:
            return {"error": f"ad_id {ad_id} not found in this case."}
        self.opened_source_ids.add(ad_id)
        rel = ad.get("media_path")
        if not rel:
            return {"ad_id": ad_id, "media_path": None, "note": "Text-only ad (no media asset)."}
        full = self.dataset_dir / rel
        if not full.exists():
            return {"ad_id": ad_id, "media_path": rel, "exists": False}
        info: Dict[str, Any] = {
            "ad_id": ad_id,
            "media_path": rel,
            "exists": True,
            "size_bytes": full.stat().st_size,
            "extension": full.suffix.lower(),
        }
        if full.suffix.lower() in (".jpg", ".jpeg"):
            info.update(_jpeg_dimensions(full))
        return info
