"""Read-only SQLite loaders and cutoff-aware record resolution."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class DatabaseStore:
    """Read-only interface to all 8 SQLite databases and 30 campaign briefs."""

    def __init__(self, dataset_dir: Path) -> None:
        self.dataset_dir = Path(dataset_dir)
        self._conns: Dict[str, sqlite3.Connection] = {}
        self._briefs_by_campaign: Optional[Dict[str, str]] = None

    def _conn(self, filename: str) -> sqlite3.Connection:
        if filename not in self._conns:
            path = self.dataset_dir / filename
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            self._conns[filename] = conn
        return self._conns[filename]

    def close(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()

    def __enter__(self) -> "DatabaseStore":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def get_case_scopes(self, case_id: str) -> List[Dict[str, Any]]:
        rows = self._conn("case_scopes.sqlite").execute(
            "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
            (case_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_deliveries_for_scopes(
        self, scope_ids: List[str], as_of: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if not scope_ids:
            return []
        ph = ",".join("?" * len(scope_ids))
        sql = f"SELECT * FROM delivery_report WHERE scope_id IN ({ph})"
        params: List[Any] = list(scope_ids)
        if as_of:
            sql += " AND (delivery_date IS NULL OR delivery_date <= ?)"
            params.append(as_of)
        sql += " ORDER BY delivery_date, delivery_id"
        rows = self._conn("delivery_report.sqlite").execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_ad_limits_for_scopes(
        self, scope_ids: List[str], as_of: str
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Return the latest active ad_limit per (scope_id, ad_id) known by as_of."""
        if not scope_ids:
            return {}
        ph = ",".join("?" * len(scope_ids))
        rows = self._conn("ad_limits.sqlite").execute(
            f"""
            SELECT * FROM ad_limits
            WHERE scope_id IN ({ph})
              AND (reported_on IS NULL OR reported_on <= ?)
              AND (effective_on IS NULL OR effective_on <= ?)
            ORDER BY reported_on ASC, effective_on ASC, limit_id ASC
            """,
            (*scope_ids, as_of, as_of),
        ).fetchall()
        latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            latest[(d["scope_id"], d["ad_id"])] = d
        return latest

    def get_outcome_reports(
        self, delivery_ids: List[str], as_of: str
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Return outcome_reports visible at or before as_of, grouped by delivery_id."""
        if not delivery_ids:
            return {}
        ph = ",".join("?" * len(delivery_ids))
        rows = self._conn("outcome_reports.sqlite").execute(
            f"""
            SELECT * FROM outcome_reports
            WHERE delivery_id IN ({ph})
              AND (reported_on IS NULL OR reported_on <= ?)
            ORDER BY reported_on ASC, report_id ASC
            """,
            (*delivery_ids, as_of),
        ).fetchall()
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            grouped.setdefault(d["delivery_id"], []).append(d)
        return grouped

    def get_secondary_reports(
        self, delivery_ids: List[str], as_of: str
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Return secondary_reports visible at or before as_of, grouped by delivery_id."""
        if not delivery_ids:
            return {}
        ph = ",".join("?" * len(delivery_ids))
        rows = self._conn("secondary_reports.sqlite").execute(
            f"""
            SELECT * FROM secondary_reports
            WHERE delivery_id IN ({ph})
              AND (reported_on IS NULL OR reported_on <= ?)
            ORDER BY reported_on ASC, report_id ASC
            """,
            (*delivery_ids, as_of),
        ).fetchall()
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            grouped.setdefault(d["delivery_id"], []).append(d)
        return grouped

    def get_ads(self, ad_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        if not ad_ids:
            return {}
        ph = ",".join("?" * len(ad_ids))
        rows = self._conn("ads.sqlite").execute(
            f"SELECT * FROM ads WHERE ad_id IN ({ph})", ad_ids
        ).fetchall()
        return {r["ad_id"]: dict(r) for r in rows}

    def get_campaign_ads(self, campaign_id: str) -> List[Dict[str, Any]]:
        rows = self._conn("ads.sqlite").execute(
            "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id", (campaign_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_ab_tests(
        self, delivery_ids: List[str], as_of: str
    ) -> List[Dict[str, Any]]:
        if not delivery_ids:
            return []
        ph = ",".join("?" * len(delivery_ids))
        rows = self._conn("ab_tests.sqlite").execute(
            f"""
            SELECT * FROM ab_tests
            WHERE delivery_id IN ({ph})
              AND (reported_on IS NULL OR reported_on <= ?)
            ORDER BY comparison_id, arm_id
            """,
            (*delivery_ids, as_of),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_video_segments(
        self, delivery_ids: List[str], as_of: str
    ) -> List[Dict[str, Any]]:
        if not delivery_ids:
            return []
        ph = ",".join("?" * len(delivery_ids))
        rows = self._conn("video_segment_metrics.sqlite").execute(
            f"""
            SELECT * FROM video_segment_metrics
            WHERE delivery_id IN ({ph})
              AND (reported_on IS NULL OR reported_on <= ?)
            ORDER BY delivery_id, segment_start_ms
            """,
            (*delivery_ids, as_of),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_campaign_brief(self, campaign_id: str) -> str:
        """Load the markdown brief matching campaign_id."""
        if self._briefs_by_campaign is None:
            self._briefs_by_campaign = {}
            brief_dir = self.dataset_dir / "campaign_briefs"
            if brief_dir.exists():
                for p in sorted(brief_dir.glob("*.md")):
                    text = p.read_text(encoding="utf-8")
                    # Match campaign_XX inside brief header/body
                    for line in text.splitlines()[:25]:
                        if "campaign_" in line:
                            for tok in line.replace("`", " ").replace("*", " ").split():
                                tok_clean = tok.strip(".,:;()[]")
                                if tok_clean.startswith("campaign_"):
                                    self._briefs_by_campaign[tok_clean] = text
                                    break
        return self._briefs_by_campaign.get(campaign_id, "")
