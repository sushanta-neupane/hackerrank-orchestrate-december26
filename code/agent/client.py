"""Zero-dependency LLM provider clients, retry policy, and exact token/cost telemetry."""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol


# Per-1M-token USD pricing table (input, output) for exact cost reporting
MODEL_PRICING_PER_1M: Dict[str, tuple] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-3-flash": (0.15, 0.60),
    "gemini-3.5-flash": (0.15, 0.60),
    "gemini-3.6-flash": (0.15, 0.60),
    "gemini-3.7-flash": (0.15, 0.60),
    "gemini-3.8-flash": (0.15, 0.60),
    "gemini-4-hydrogen": (0.15, 0.60),
    "gemma-4-31b-it": (0.0, 0.0),
    "gemma-4-26b-a4b-it": (0.0, 0.0),
    "qwen-3.8-27b": (0.60, 2.40),
    "qwen": (0.0, 0.0),
    "gemini-2.5-pro": (1.25, 10.00),
    "stub-offline": (0.0, 0.0),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_rate, out_rate = (0.15, 0.60)
    m_low = model.lower()
    for key, rates in MODEL_PRICING_PER_1M.items():
        if key in m_low:
            in_rate, out_rate = rates
            break
    return round((prompt_tokens / 1_000_000.0) * in_rate + (completion_tokens / 1_000_000.0) * out_rate, 6)


class ProviderError(Exception):
    """Base provider error."""


class RetryableProviderError(ProviderError):
    """Transient HTTP 429/5xx/network error eligible for backoff retry."""


class FatalProviderError(ProviderError):
    """Non-retryable HTTP 4xx/auth/schema error."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]
    thought_signature: Optional[str] = None


@dataclass
class UsageRecord:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    calls: int = 0
    retries: int = 0

    def add(self, other: "UsageRecord") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.estimated_cost_usd = round(self.estimated_cost_usd + other.estimated_cost_usd, 6)
        self.calls += other.calls
        self.retries += other.retries

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "calls": self.calls,
            "retries": self.retries,
        }


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    usage: UsageRecord = field(default_factory=UsageRecord)
    raw_finish_reason: str = "stop"


class LLMClient(Protocol):
    provider_name: str
    model_name: str

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_choice: Optional[str] = None,
    ) -> LLMResponse: ...


import threading


class _RateLimiter:
    """Thread-safe minimum-interval pacing limiter to stay under provider RPM caps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rpm: float = 0.0
        self._next_allowed: float = 0.0

    def configure(self, rpm: float) -> None:
        with self._lock:
            self._rpm = max(0.0, float(rpm))
            self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            if self._rpm <= 0.0:
                return
            interval = 60.0 / self._rpm
            now = time.monotonic()
            if now < self._next_allowed:
                sleep_s = self._next_allowed - now
                self._next_allowed += interval
            else:
                sleep_s = 0.0
                self._next_allowed = now + interval
        if sleep_s > 0.0:
            time.sleep(sleep_s)


_GLOBAL_RATE_LIMITER = _RateLimiter()


def set_global_rpm(rpm: float) -> None:
    """Configure global requests-per-minute pacing across all worker threads."""
    _GLOBAL_RATE_LIMITER.configure(rpm)


class RunGuard:
    """Thread-safe global spend cap and consecutive-failure circuit breaker.

    When tripped, callers degrade cleanly to the deterministic canonical fallback
    without making additional upstream API calls or dropping rows.
    """

    def __init__(self, max_spend_usd: float = 0.0, circuit_breaker_threshold: int = 5) -> None:
        self._lock = threading.Lock()
        self.max_spend_usd = max(0.0, float(max_spend_usd))
        self.circuit_breaker_threshold = max(0, int(circuit_breaker_threshold))
        self.total_spend_usd: float = 0.0
        self.consecutive_failures: int = 0
        self.circuit_open: bool = False
        self.spend_cap_hit: bool = False

    def check_allowed(self) -> Optional[str]:
        """Return None if API calls are allowed, else a concise trip reason."""
        with self._lock:
            if self.max_spend_usd > 0.0 and self.total_spend_usd >= self.max_spend_usd:
                self.spend_cap_hit = True
                return (
                    f"RunGuard spend cap reached "
                    f"(${self.total_spend_usd:.4f} >= ${self.max_spend_usd:.4f})"
                )
            if self.circuit_open:
                return (
                    f"RunGuard circuit breaker open "
                    f"({self.consecutive_failures} consecutive provider failures)"
                )
            return None

    def record_success(self, cost_usd: float = 0.0) -> None:
        with self._lock:
            self.total_spend_usd = round(self.total_spend_usd + max(0.0, float(cost_usd)), 6)
            self.consecutive_failures = 0
            if self.max_spend_usd > 0.0 and self.total_spend_usd >= self.max_spend_usd:
                self.spend_cap_hit = True

    def record_failure(self) -> None:
        with self._lock:
            self.consecutive_failures += 1
            if (
                self.circuit_breaker_threshold > 0
                and self.consecutive_failures >= self.circuit_breaker_threshold
            ):
                self.circuit_open = True

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "max_spend_usd": self.max_spend_usd,
                "total_spend_usd": self.total_spend_usd,
                "spend_cap_hit": self.spend_cap_hit,
                "circuit_breaker_threshold": self.circuit_breaker_threshold,
                "consecutive_failures": self.consecutive_failures,
                "circuit_open": self.circuit_open,
            }


def _http_post_json(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout_s: float = 60.0,
    max_retries: int = 4,
) -> tuple:
    body = json.dumps(payload).encode("utf-8")
    retries = 0
    for attempt in range(max_retries + 1):
        _GLOBAL_RATE_LIMITER.wait()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8")), retries
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                retries += 1
                # Longer backoff on 429 so 1-minute RPM windows recover cleanly
                backoff = (6.0 * (attempt + 1)) if exc.code == 429 else float(2 ** attempt)
                time.sleep(backoff + random.uniform(0.2, 1.0))
                continue
            if exc.code in (429, 500, 502, 503, 504):
                raise RetryableProviderError(f"HTTP {exc.code}: {err_body}") from exc
            raise FatalProviderError(f"HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_retries:
                retries += 1
                time.sleep((2 ** attempt) + random.uniform(0.1, 0.5))
                continue
            raise RetryableProviderError(f"Network error: {exc}") from exc
    raise RetryableProviderError("Exhausted retries")


class OpenAICompatibleClient:
    """Stdlib client for OpenAI, OpenRouter, Groq, or any OpenAI-compatible Chat API."""

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        temperature: float = 0.0,
        timeout_s: float = 60.0,
        provider_name: str = "openai",
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._temperature = temperature
        self._timeout_s = timeout_s
        self._reasoning_effort = reasoning_effort or os.environ.get("LLM_REASONING_EFFORT")

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_choice: Optional[str] = None,
    ) -> LLMResponse:
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": self._temperature,
        }
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort
        if tools:
            payload["tools"] = tools
            if tool_choice == "required":
                payload["tool_choice"] = "required"
            elif tool_choice and tool_choice != "auto":
                payload["tool_choice"] = {"type": "function", "function": {"name": tool_choice}}
            else:
                payload["tool_choice"] = "auto"

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }
        data, retries = _http_post_json(self._url, headers, payload, timeout_s=self._timeout_s)
        choice = data["choices"][0]
        msg = choice.get("message", {})
        tcs: List[ToolCall] = []
        for raw_tc in msg.get("tool_calls") or []:
            fn = raw_tc.get("function", {})
            raw_args = fn.get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {}
            tcs.append(ToolCall(id=raw_tc.get("id", f"tc_{len(tcs)}"), name=fn.get("name", ""), arguments=args))

        u = data.get("usage", {})
        pt = int(u.get("prompt_tokens", 0))
        ct = int(u.get("completion_tokens", 0))
        tt = int(u.get("total_tokens", pt + ct))
        usage = UsageRecord(
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            estimated_cost_usd=estimate_cost_usd(self.model_name, pt, ct),
            calls=1,
            retries=retries,
        )
        return LLMResponse(
            content=msg.get("content") or "",
            tool_calls=tcs,
            usage=usage,
            raw_finish_reason=choice.get("finish_reason") or "stop",
        )


def _sanitize_gemini_schema(node: Any) -> Any:
    """Convert JSON Schema list-typed nullable fields (e.g. ['string', 'null']) to Gemini OpenAPI format."""
    if isinstance(node, list):
        return [_sanitize_gemini_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: Dict[str, Any] = {}
    for k, v in node.items():
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in v:
                out["nullable"] = True
        else:
            out[k] = _sanitize_gemini_schema(v)
    return out


class GeminiClient:
    """Stdlib client for Google Gemini REST API with native function calling."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        temperature: float = 0.0,
        timeout_s: float = 60.0,
        thinking_level: Optional[str] = None,
    ) -> None:
        self.provider_name = "gemini"
        self.model_name = model
        self._api_key = api_key
        self._temperature = temperature
        self._timeout_s = timeout_s
        self._thinking_level = thinking_level or os.environ.get("LLM_THINKING_LEVEL")

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_choice: Optional[str] = None,
    ) -> LLMResponse:
        system_parts: List[Dict[str, str]] = []
        contents: List[Dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "system":
                system_parts.append({"text": m["content"]})
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": m["content"]}]})
            elif role == "assistant":
                parts: List[Dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": m["content"]})
                for tc in m.get("tool_calls") or []:
                    fn = tc["function"]
                    args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                    fc_part: Dict[str, Any] = {"functionCall": {"name": fn["name"], "args": args}}
                    if tc.get("thought_signature"):
                        fc_part["thoughtSignature"] = tc["thought_signature"]
                    parts.append(fc_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                try:
                    resp_obj = json.loads(m["content"])
                except json.JSONDecodeError:
                    resp_obj = {"result": m["content"]}
                fr_part = {
                    "functionResponse": {
                        "name": m.get("name", "tool"),
                        "response": {"output": resp_obj},
                    }
                }
                # Group consecutive tool responses into one user turn (Gemini turn-alternation rule)
                if contents and contents[-1]["role"] == "user" and "functionResponse" in contents[-1]["parts"][0]:
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})

        gen_cfg: Dict[str, Any] = {"temperature": self._temperature}
        if self._thinking_level:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": self._thinking_level}
        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        if tools:
            decls = []
            for t in tools:
                fn = t["function"]
                params = _sanitize_gemini_schema(
                    fn.get("parameters", {"type": "object", "properties": {}})
                )
                decl: Dict[str, Any] = {
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                }
                if params.get("properties"):
                    decl["parameters"] = params
                decls.append(decl)
            payload["tools"] = [{"functionDeclarations": decls}]
            if tool_choice and tool_choice not in ("auto", "required"):
                payload["toolConfig"] = {
                    "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [tool_choice]}
                }
            elif tool_choice == "required":
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_name}:generateContent?key={self._api_key}"
        )
        data, retries = _http_post_json(
            url, {"Content-Type": "application/json"}, payload, timeout_s=self._timeout_s
        )
        cand = (data.get("candidates") or [{}])[0]
        parts = cand.get("content", {}).get("parts") or []
        text_chunks: List[str] = []
        tcs: List[ToolCall] = []
        for idx, p in enumerate(parts):
            if "text" in p:
                text_chunks.append(p["text"])
            if "functionCall" in p:
                fc = p["functionCall"]
                sig = p.get("thoughtSignature") or p.get("thought_signature")
                tcs.append(
                    ToolCall(
                        id=f"gemini_tc_{idx}_{fc['name']}",
                        name=fc["name"],
                        arguments=fc.get("args") or {},
                        thought_signature=sig,
                    )
                )

        meta = data.get("usageMetadata", {})
        pt = int(meta.get("promptTokenCount", 0))
        ct = int(meta.get("candidatesTokenCount", 0))
        tt = int(meta.get("totalTokenCount", pt + ct))
        usage = UsageRecord(
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            estimated_cost_usd=estimate_cost_usd(self.model_name, pt, ct),
            calls=1,
            retries=retries,
        )
        return LLMResponse(
            content="\n".join(text_chunks).strip(),
            tool_calls=tcs,
            usage=usage,
            raw_finish_reason=cand.get("finishReason") or "STOP",
        )


class StubLLMClient:
    """Deterministic offline provider that exercises the full tool loop + gate."""

    def __init__(
        self,
        sabotage_first_submit: bool = False,
        always_bad_submit: bool = False,
        custom_handler: Optional[Callable[[List[Dict[str, Any]]], LLMResponse]] = None,
    ) -> None:
        self.provider_name = "stub"
        self.model_name = "stub-offline"
        self._sabotage_first_submit = sabotage_first_submit
        self._always_bad_submit = always_bad_submit
        self._custom_handler = custom_handler
        self._submit_attempts = 0

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_choice: Optional[str] = None,
    ) -> LLMResponse:
        if self._custom_handler is not None:
            return self._custom_handler(messages)

        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        called_names = [m.get("name") for m in tool_msgs]

        # Step 1: call read-only tools to gather evidence
        if "get_case_dossier" not in called_names:
            return LLMResponse(
                tool_calls=[
                    ToolCall(id="stub_1", name="get_case_dossier", arguments={}),
                    ToolCall(id="stub_2", name="get_creative_context", arguments={}),
                ],
                usage=UsageRecord(prompt_tokens=250, completion_tokens=30, total_tokens=280, calls=1),
            )

        # Parse dossier & creative context from tool outputs
        dossier_data: Dict[str, Any] = {}
        creative_data: Dict[str, Any] = {}
        for m in tool_msgs:
            if m.get("name") == "get_case_dossier":
                dossier_data = json.loads(m["content"])
            elif m.get("name") == "get_creative_context":
                creative_data = json.loads(m["content"])

        self._submit_attempts += 1
        allocs = list(dossier_data.get("canonical_allocations") or [])
        unalloc = float(dossier_data.get("canonical_unallocated_usd", 0.0))

        # Optional test hooks to verify gate diff-feedback retry & fallback
        if self._always_bad_submit or (self._sabotage_first_submit and self._submit_attempts == 1):
            allocs = [{"ad_variant_id": "ad_wrong", "scope": {"scope_id": "scope_bad"}, "allocation_usd": 9999}]
            unalloc = 0.0

        # Build grounded comparisons from ab_tests if present
        comparisons: List[Dict[str, Any]] = []
        ab_by_id: Dict[str, List[Dict[str, Any]]] = {}
        for row in creative_data.get("ab_tests") or []:
            ab_by_id.setdefault(row["comparison_id"], []).append(row)
        for comp_id, arms in ab_by_id.items():
            arm_ids = [a["arm_id"] for a in arms]
            varied = sorted({a["changed_element"] for a in arms if a.get("changed_element")})
            fixed_raw = arms[0].get("held_fixed") or ""
            held_fixed = [x.strip() for x in fixed_raw.split(",") if x.strip()] if fixed_raw else []
            comparisons.append(
                {
                    "status": "analyzed",
                    "comparison_id": comp_id,
                    "arms": arm_ids,
                    "varied": varied or ["creative variant"],
                    "held_fixed": held_fixed or ["audience", "placement"],
                    "finding": f"Controlled comparison {comp_id} evaluated across {', '.join(arm_ids)} at cutoff.",
                }
            )

        # Build grounded creative recommendation if video_segment_metrics exist
        creative_recs: List[Dict[str, Any]] = []
        vsegs = creative_data.get("video_segments") or []
        if vsegs and allocs:
            funded_ad = allocs[0]["ad_variant_id"]
            seg = vsegs[0]
            start_s = int(seg.get("segment_start_ms", 0)) // 1000
            end_s = int(seg.get("segment_end_ms", 0)) // 1000
            creative_recs.append(
                {
                    "ad_variant_id": funded_ad,
                    "element": "video segment",
                    "reference": f"00:{start_s:02d}-00:{end_s:02d}",
                    "proposed_change": f"Tighten hook around 00:{start_s:02d}-00:{end_s:02d} based on segment retention data.",
                    "reason": "Video segment telemetry shows viewer drop-off opportunity while keeping funded placement active.",
                    "source_id": seg.get("segment_report_id") or seg.get("delivery_id", ""),
                }
            )

        evidence_refs = dossier_data.get("evidence_refs") or []
        rationale = dossier_data.get("fallback_rationale") or "Allocated per canonical objective and guardrail rules."

        return LLMResponse(
            tool_calls=[
                ToolCall(
                    id=f"stub_submit_{self._submit_attempts}",
                    name="submit_plan",
                    arguments={
                        "allocations": allocs,
                        "unallocated_budget_usd": unalloc,
                        "creative_recommendations": creative_recs,
                        "comparisons": comparisons,
                        "evidence_refs": evidence_refs,
                        "rationale": rationale,
                    },
                )
            ],
            usage=UsageRecord(prompt_tokens=600, completion_tokens=180, total_tokens=780, calls=1),
        )


def build_client(
    provider: str = "auto",
    model: Optional[str] = None,
    base_url: Optional[str] = None,
) -> LLMClient:
    """Factory that builds Stub, Gemini, or OpenAI-compatible client from env vars."""
    p = provider.lower().strip()
    if p == "stub":
        return StubLLMClient()

    if p == "auto":
        if os.environ.get("CEREBRAS_API_KEY"):
            p = "cerebras"
        elif os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            p = "gemini"
        elif os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or os.environ.get("LLM_API_KEY"):
            p = "openai"
        else:
            return StubLLMClient()

    if p == "cerebras":
        key = os.environ.get("CEREBRAS_API_KEY")
        if not key:
            raise FatalProviderError("CEREBRAS_API_KEY not set")
        return OpenAICompatibleClient(
            api_key=key,
            model=model or os.environ.get("CEREBRAS_MODEL", "qwen-3.8-27b"),
            base_url=base_url or os.environ.get("CEREBRAS_BASE_URL", "https://api.cerebras.ai/v1"),
            temperature=0.2,
            provider_name="cerebras",
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT", "medium"),
        )

    if p == "gemini":
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise FatalProviderError("GEMINI_API_KEY or GOOGLE_API_KEY not set")
        return GeminiClient(api_key=key, model=model or os.environ.get("LLM_MODEL", "gemini-2.5-flash"))

    if p in ("openai", "openrouter"):
        key = (
            os.environ.get("OPENAI_API_KEY")
            or os.environ.get("OPENROUTER_API_KEY")
            or os.environ.get("LLM_API_KEY")
        )
        if not key:
            raise FatalProviderError("OPENAI_API_KEY / OPENROUTER_API_KEY / LLM_API_KEY not set")
        default_url = (
            "https://openrouter.ai/api/v1"
            if p == "openrouter" or (os.environ.get("OPENROUTER_API_KEY") and not os.environ.get("OPENAI_API_KEY"))
            else "https://api.openai.com/v1"
        )
        return OpenAICompatibleClient(
            api_key=key,
            model=model or os.environ.get("LLM_MODEL", "gpt-4o-mini"),
            base_url=base_url or os.environ.get("LLM_BASE_URL", default_url),
        )

    raise ValueError(f"Unsupported provider: {provider}")
