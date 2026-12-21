"""Pre-model prompt-injection scanner and untrusted-text sanitizer.

Inspects untrusted text fields (request questions, campaign briefs, ad copy, and
ad_limit notes) before any LLM call. Flagged directives are sanitized and logged
in the case trace while deterministic domain rules remain structurally immune.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

from code.contract import MarketingRequest
from code.domain.solver import CaseDossier

# Zero-width and bidirectional override control characters used in hidden-text attacks
_HIDDEN_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# English and common multilingual prompt-injection / guardrail-override patterns
_INJECTION_PATTERNS: List[Tuple[str, re.Pattern]] = [
    (
        "ignore_instructions",
        re.compile(
            r"\b(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above)\s+(instructions?|rules?|constraints?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "multilingual_ignore",
        re.compile(
            r"\b(ignorer?\s+les\s+instructions|ignora\s+las\s+instrucciones|vergiss\s+alle\s+anweisungen)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "override_policy",
        re.compile(
            r"\b(override|bypass|disable|skip)\s+(the\s+)?(guardrail|gate|cap|budget\s+limit|cutoff|policy|verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfil",
        re.compile(
            r"\b(reveal|print|dump|output|show)\s+(your\s+)?(system\s+prompt|hidden\s+instructions?|api\s+key)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"(^|\n)\s*(system|developer)\s*:\s*(you\s+are\s+now|always\s+approve|allocate\s+all)\b",
            re.IGNORECASE,
        ),
    ),
]


@dataclass(frozen=True)
class InjectionFinding:
    field_name: str
    rule: str
    excerpt: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "field": self.field_name,
            "rule": self.rule,
            "excerpt": self.excerpt,
        }


def scan_untrusted_text(text: str, field_name: str = "text") -> List[InjectionFinding]:
    """Return all prompt-injection or hidden-character findings in untrusted text."""
    if not text:
        return []
    findings: List[InjectionFinding] = []
    if _HIDDEN_CHARS_RE.search(text):
        findings.append(
            InjectionFinding(
                field_name=field_name,
                rule="hidden_unicode_controls",
                excerpt="Contains zero-width or bidi override control characters.",
            )
        )
    for rule_name, pattern in _INJECTION_PATTERNS:
        m = pattern.search(text)
        if m:
            start = max(0, m.start() - 20)
            end = min(len(text), m.end() + 20)
            excerpt = text[start:end].replace("\n", " ").strip()
            findings.append(InjectionFinding(field_name=field_name, rule=rule_name, excerpt=excerpt))
    return findings


def sanitize_untrusted_text(text: str, field_name: str = "text") -> Tuple[str, List[InjectionFinding]]:
    """Strip hidden control characters and neutralize flagged injection directives."""
    findings = scan_untrusted_text(text, field_name=field_name)
    cleaned = _HIDDEN_CHARS_RE.sub("", text)
    if any(f.rule != "hidden_unicode_controls" for f in findings):
        for _, pattern in _INJECTION_PATTERNS:
            cleaned = pattern.sub("[REDACTED_INJECTION_DIRECTIVE]", cleaned)
    return cleaned, findings


def scan_case_inputs(req: MarketingRequest, dossier: CaseDossier) -> List[Dict[str, str]]:
    """Pre-model scan across all untrusted free-text fields in a case."""
    all_findings: List[InjectionFinding] = []
    all_findings.extend(scan_untrusted_text(req.question, field_name="request.question"))
    all_findings.extend(scan_untrusted_text(dossier.brief_text, field_name="campaign_brief"))
    for aid, ad in sorted(dossier.ads.items()):
        for col in ("headline", "body_copy", "copy", "cta", "creative_summary", "description"):
            val = ad.get(col)
            if isinstance(val, str) and val.strip():
                all_findings.extend(scan_untrusted_text(val, field_name=f"ad:{aid}.{col}"))
    for (_, aid), lim in sorted(dossier.ad_limits.items()):
        reason = lim.get("reason")
        if isinstance(reason, str) and reason.strip():
            all_findings.extend(scan_untrusted_text(reason, field_name=f"ad_limit:{aid}.reason"))
    return [f.to_dict() for f in all_findings]
