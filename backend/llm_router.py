"""Dual-tier OpenAI-compatible LLM router with automatic failover (Linux Edition).

Tiers (configured via KINDESK_* settings):
  1. primary   — Primary MedGemma 2 (vision + thinking + tools)
  2. secondary — Secondary local llama.cpp MedGemma 2 (vision + thinking + tools)
  3. fallback  — Local Ollama text-only model (no vision, no thinking)

Hard payload invariant: ``tools`` and ``response_format`` may NEVER be combined
in one request (OpenAI-compatible servers reject it); ``build_chat_payload``
raises ``ValueError`` if both are supplied.
"""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

from .ai_server import resolve_private
from .config import Settings

logger = logging.getLogger("kindesk.llm_router")

# ---------------------------------------------------------------------------
# Tier model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LLMTier:
    name: str  # "primary" | "secondary" | "chat_fallback" | "fallback"
    label: str
    base_url: str
    model: str
    connect_timeout: float
    supports_vision: bool = True
    supports_tools: bool = True
    supports_thinking: bool = True
    chat_only: bool = False
    private_only: bool = False


def tiers_from_settings(
    settings: Settings, ai_server: dict | None = None
) -> list[LLMTier]:
    primary_url = settings.primary_llm_url
    primary_model = settings.primary_llm_model
    primary_vision = True
    primary_label = "Primary (MedGemma 2)"
    primary_private_only = False
    if ai_server is not None:
        primary_url = ai_server["url"]
        primary_model = ai_server["model"]
        primary_vision = bool(ai_server["vision"])
        primary_label = "Your AI server"
        primary_private_only = True
    tiers: list[LLMTier] = [
        LLMTier(
            name="primary",
            label=primary_label,
            base_url=primary_url,
            model=primary_model,
            connect_timeout=settings.primary_connect_timeout,
            supports_vision=primary_vision,
            supports_tools=True,
            supports_thinking=True,
            private_only=primary_private_only,
        ),
        LLMTier(
            name="secondary",
            label="Secondary (Local llama.cpp MedGemma 2)",
            base_url=settings.secondary_llm_url,
            model=settings.secondary_llm_model,
            connect_timeout=settings.secondary_connect_timeout,
            supports_vision=True,
            supports_tools=True,
            supports_thinking=True,
        ),
    ]
    chat_fb_url = (settings.chat_fallback_llm_url or "").strip().rstrip("/")
    if chat_fb_url:
        tiers.append(
            LLMTier(
                name="chat_fallback",
                label=f"Chat Fallback ({settings.chat_fallback_llm_model})",
                base_url=chat_fb_url,
                model=settings.chat_fallback_llm_model,
                connect_timeout=settings.chat_fallback_connect_timeout,
                supports_vision=False,
                supports_tools=True,
                supports_thinking=True,
                chat_only=True,
            )
        )
    tiers.append(
        LLMTier(
            name="fallback",
            label="Fallback (Local Ollama)",
            base_url=settings.fallback_llm_url,
            model=settings.fallback_llm_model,
            connect_timeout=settings.fallback_connect_timeout,
            supports_vision=False,
            supports_tools=True,
            supports_thinking=False,
        )
    )
    return tiers


# ---------------------------------------------------------------------------
# Payload builder
# ---------------------------------------------------------------------------


def build_chat_payload(
    model: str,
    messages: list[dict],
    *,
    stream: bool = False,
    tools: list[dict] | None = None,
    response_format: dict | None = None,
    enable_thinking: bool = False,
    max_tokens: int = 4096,
    temperature: float = 0.2,
) -> dict:
    """Build an OpenAI-compatible /chat/completions payload.

    HARD INVARIANT: ``tools`` (non-empty) and ``response_format`` together are
    rejected by OpenAI-compatible servers — raise instead of sending a request
    that cannot work.
    """
    if tools and response_format is not None:
        raise ValueError(
            "Cannot combine tools and response_format in a single LLM request."
        )
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "max_tokens": max_tokens,
        "temperature": temperature,
        # OpenAI-compatible vLLM / llama.cpp MedGemma 2 thinking switch.
        "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if response_format is not None:
        payload["response_format"] = response_format
    return payload


# ---------------------------------------------------------------------------
# Streaming thought parser
# ---------------------------------------------------------------------------

_THINK_OPEN = "<|channel>thought"
_THINK_CLOSE = "<channel|>"
_ALT_OPEN = "<think>"
_ALT_CLOSE = "</think>"

_ALL_OPEN_TAGS = (_THINK_OPEN, _ALT_OPEN)
_ALL_CLOSE_TAGS = (_THINK_CLOSE, _ALT_CLOSE)


def _longest_tag_prefix(buf: str, tags: tuple[str, ...]) -> int:
    """Length of the longest suffix of ``buf`` that is a proper prefix of a tag."""
    max_len = min(len(buf), max(len(t) for t in tags) - 1)
    for k in range(max_len, 0, -1):
        suffix = buf[-k:]
        if any(tag.startswith(suffix) for tag in tags):
            return k
    return 0


def _find_first(haystack: str, tags: tuple[str, ...]) -> tuple[int, str] | None:
    """Earliest (index, tag) occurrence of any tag in haystack."""
    best: tuple[int, str] | None = None
    for tag in tags:
        idx = haystack.find(tag)
        if idx != -1 and (best is None or idx < best[0]):
            best = (idx, tag)
    return best


class ThoughtStreamParser:
    """Stateful streaming splitter for visible text vs. thinking blocks.

    Handles both ``<|channel>thought ... <channel|>`` and ``<think> ... </think>``
    styles across arbitrary chunk boundaries — including open/close tags split
    mid-token between successive ``feed`` calls.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._in_thinking = False
        self._open_tag: str | None = None  # which open tag started the block

    @property
    def in_thinking(self) -> bool:
        return self._in_thinking

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Consume a chunk; return ``[("thinking"|"text", segment), ...]`` events."""
        if not chunk:
            return []
        self._buf += chunk
        events: list[tuple[str, str]] = []
        while True:
            buf = self._buf
            if not self._in_thinking:
                found = _find_first(buf, _ALL_OPEN_TAGS)
                if found is None:
                    # Hold back any partial tag prefix; emit the rest as text.
                    hold = _longest_tag_prefix(buf, _ALL_OPEN_TAGS)
                    emit_upto = len(buf) - hold
                    if emit_upto > 0:
                        events.append(("text", buf[:emit_upto]))
                        self._buf = buf[emit_upto:]
                    return events
                idx, tag = found
                if idx > 0:
                    events.append(("text", buf[:idx]))
                self._buf = buf[idx + len(tag) :]
                self._in_thinking = True
                self._open_tag = tag
                continue
            # Inside a thinking block: look for its close tag.
            close = _THINK_CLOSE if self._open_tag == _THINK_OPEN else _ALT_CLOSE
            idx = self._buf.find(close)
            if idx == -1:
                hold = _longest_tag_prefix(self._buf, _ALL_CLOSE_TAGS)
                emit_upto = len(self._buf) - hold
                if emit_upto > 0:
                    events.append(("thinking", self._buf[:emit_upto]))
                    self._buf = self._buf[emit_upto:]
                return events
            if idx > 0:
                events.append(("thinking", self._buf[:idx]))
            self._buf = self._buf[idx + len(close) :]
            self._in_thinking = False
            self._open_tag = None
            continue
        return events

    def flush(self) -> list[tuple[str, str]]:
        """End of stream: emit any buffered tail (including unclosed blocks)."""
        events: list[tuple[str, str]] = []
        if self._buf:
            events.append(("thinking" if self._in_thinking else "text", self._buf))
            self._buf = ""
        return events

    @staticmethod
    def strip_thinking_blocks(text: str) -> str:
        """Remove all thinking blocks (and any unclosed trailing block) from text.

        Used before multi-round tool calls so historical reasoning never gets
        echoed back to the model.
        """
        if not text:
            return text
        out = re.sub(
            r"<\|channel>thought.*?(?:<channel\|>|$)", "", text, flags=re.DOTALL
        )
        out = re.sub(r"<think>.*?(?:</think>|$)", "", out, flags=re.DOTALL)
        return out.strip()


# Module-level convenience alias.
strip_thinking_blocks = ThoughtStreamParser.strip_thinking_blocks


# ---------------------------------------------------------------------------
# Response extraction helpers
# ---------------------------------------------------------------------------


def _extract_reasoning(msg: dict) -> str:
    """Pull OpenAI-style reasoning fields off a message delta."""
    for key in ("reasoning_content", "reasoning"):
        val = msg.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _split_inline_thinking(content: str | None) -> tuple[str, str]:
    """Split a full content string into (visible_text, inline_thinking)."""
    if not content:
        return "", ""
    parser = ThoughtStreamParser()
    thinking_parts: list[str] = []
    text_parts: list[str] = []
    for kind, seg in parser.feed(content):
        (thinking_parts if kind == "thinking" else text_parts).append(seg)
    for kind, seg in parser.flush():
        (thinking_parts if kind == "thinking" else text_parts).append(seg)
    return "".join(text_parts), "".join(thinking_parts)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

class LLMUnavailableError(RuntimeError):
    """No configured LLM tier was reachable at the connection level."""


_FAILOVER_EXCEPTIONS = (
    httpx.ConnectTimeout,
    httpx.ConnectError,
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

_UNAVAILABLE_EXCEPTIONS = (
    httpx.ConnectTimeout,
    httpx.ConnectError,
)


class LLMRouter:
    """Tiered OpenAI-compatible router with automatic failover + health probes."""

    def __init__(
        self,
        settings: Settings,
        tiers: list[LLMTier] | None = None,
        client_factory=None,
    ) -> None:
        self.settings = settings
        self.tiers: list[LLMTier] = tiers if tiers is not None else tiers_from_settings(settings)
        self.tiers_by_name = {t.name: t for t in self.tiers}
        # Runtime state surfaced by /api/system/status.
        self.active_tier: str = self.tiers[0].name if self.tiers else "primary"
        self.last_failover_at: str | None = None
        self.last_failover_reason: str | None = None
        self.tier_errors: dict[str, int] = {t.name: 0 for t in self.tiers}
        # client_factory(connect_timeout) -> httpx.AsyncClient-compatible;
        # injectable for tests.
        self._client_factory = client_factory or self._default_client_factory

    def apply_ai_server(self, ai_server: dict | None) -> None:
        self.tiers = tiers_from_settings(self.settings, ai_server)
        self.tiers_by_name = {t.name: t for t in self.tiers}
        self.active_tier = self.tiers[0].name if self.tiers else "primary"
        self.last_failover_at = None
        self.last_failover_reason = None
        self.tier_errors = {t.name: 0 for t in self.tiers}

    # -- plumbing ----------------------------------------------------------

    @staticmethod
    def _default_client_factory(connect_timeout: float):
        # Generous read timeout for long generations; the tier connect timeout
        # guards endpoint establishment (failover triggers on it).
        return httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=connect_timeout, read=600.0, write=60.0, pool=connect_timeout
            )
        )

    def _record_failover(self, tier: LLMTier, reason: str) -> None:
        self.tier_errors[tier.name] = self.tier_errors.get(tier.name, 0) + 1
        self.last_failover_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.last_failover_reason = f"{tier.name}: {reason}"
        logger.warning("LLM tier failover [%s]: %s", tier.name, reason)

    def _candidates(
        self, require_vision: bool, *, for_chat: bool = False
    ) -> list[LLMTier]:
        """Tier order for a request.

        ``chat_only`` tiers (e.g., text-only medical chat fallbacks like MedPsy)
        are excluded from non-chat requests (document extraction / parsing) so
        parsing stays on vision/extraction tiers.

        With ``require_vision`` and ``for_chat=False`` (document extraction)
        only vision-capable tiers are returned — text-only tiers never receive
        a degraded request that silently omits images. Chat requests
        (``for_chat=True``) keep the degraded ordering: vision tiers first,
        then text-only tiers.
        """
        pool = (
            list(self.tiers)
            if for_chat
            else [t for t in self.tiers if not t.chat_only]
        )
        if not require_vision:
            return pool
        vision = [t for t in pool if t.supports_vision]
        if not for_chat:
            return vision
        rest = [t for t in pool if not t.supports_vision]
        return vision + rest

    async def _post_chat(self, tier: LLMTier, payload: dict) -> httpx.Response:
        await _ensure_private_tier(tier)
        client = self._client_factory(tier.connect_timeout)
        try:
            return await client.post(f"{tier.base_url}/chat/completions", json=payload)
        finally:
            aclose = getattr(client, "aclose", None)
            if aclose is not None:
                await aclose()

    @staticmethod
    def _failover_reason_for_status(
        tier: LLMTier, resp: httpx.Response, *, is_final: bool = False
    ) -> str | None:
        """Return a failure reason if this response should trigger failover.

        A 404 means the configured model is not deployed on this endpoint: a
        tier misconfiguration worth failing over on any *non-final* tier (the
        final tier's 404 surfaces to the caller instead).
        """
        if resp.status_code >= 500:
            return f"HTTP {resp.status_code} from {tier.base_url}"
        if resp.status_code == 404 and not is_final:
            return f"HTTP 404 model not found on {tier.name}"
        return None

    # -- non-streaming -----------------------------------------------------

    @staticmethod
    def _prepare_messages_for_tier(messages: list[dict], tier: LLMTier) -> list[dict]:
        """Strip image_url parts when degrading to a text-only tier."""
        if tier.supports_vision:
            return messages
        cleaned: list[dict] = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                had_images = any(
                    isinstance(p, dict) and p.get("type") == "image_url"
                    for p in content
                )
                joined = "\n".join(t for t in text_parts if t)
                if had_images:
                    joined = (
                        (joined + "\n\n" if joined else "")
                        + "[Note: image attachments omitted because active fallback tier is text-only.]"
                    )
                cleaned.append({**msg, "content": joined})
            else:
                cleaned.append(msg)
        return cleaned

    @staticmethod
    def _is_tools_not_enabled(status_code: int, body_text: str) -> bool:
        """Detect servers (e.g. QVAC) rejecting ``tools`` because tool calling is disabled."""
        if status_code != 400 or not body_text:
            return False
        lower = body_text.lower()
        return "tools_not_enabled" in lower or "without tool calling" in lower

    async def chat_completion(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        response_format: dict | None = None,
        enable_thinking: bool = False,
        require_vision: bool = False,
        max_tokens: int = 4096,
        temperature: float = 0.2,
    ) -> dict:
        last_reason = "no tiers configured"
        unavailable = True
        candidates = self._candidates(require_vision, for_chat=False)
        for position, tier in enumerate(candidates):
            tier_messages = self._prepare_messages_for_tier(messages, tier)
            payload = build_chat_payload(
                tier.model,
                tier_messages,
                tools=tools if tier.supports_tools else None,
                response_format=response_format,
                enable_thinking=enable_thinking and tier.supports_thinking,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            try:
                resp = await self._post_chat(tier, payload)
            except _FAILOVER_EXCEPTIONS as exc:
                if not isinstance(exc, _UNAVAILABLE_EXCEPTIONS):
                    unavailable = False
                self._record_failover(tier, f"{type(exc).__name__}: {exc}")
                last_reason = f"{tier.name}: {type(exc).__name__}"
                continue
            unavailable = False
            reason = self._failover_reason_for_status(
                tier, resp, is_final=position == len(candidates) - 1
            )
            if reason:
                self._record_failover(tier, reason)
                last_reason = reason
                continue
            if resp.status_code >= 400:
                # 4xx that is not a failover-worthy 404/5xx is a request
                # problem, not a tier outage — surface it instead of hammering
                # the next tier.
                resp.raise_for_status()
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            content = msg.get("content") or ""
            thinking = _extract_reasoning(msg)
            visible, inline_thinking = _split_inline_thinking(content)
            thinking = (thinking + ("\n" if thinking and inline_thinking else "") + inline_thinking).strip()
            self.active_tier = tier.name
            return {
                "tier": tier.name,
                "model": tier.model,
                "content": visible,
                "thinking": thinking,
                "tool_calls": msg.get("tool_calls"),
                "raw": data,
            }
        if unavailable:
            raise LLMUnavailableError(f"all LLM tiers failed (last: {last_reason})")
        raise RuntimeError(f"all LLM tiers failed (last: {last_reason})")

    # -- streaming -----------------------------------------------------------

    async def stream_chat_completion(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        enable_thinking: bool = True,
        max_tokens: int = 4096,
        temperature: float = 0.3,
    ) -> AsyncIterator[dict]:
        """Stream chat completions; yields structured dicts.

        Events: ``{"type": "tier", ...}``, ``{"type": "thinking", "text": ...}``,
        ``{"type": "token", "text": ...}``, ``{"type": "tool_calls", "tool_calls": ...}``,
        ``{"type": "done"}``. ``response_format`` is always None here (streaming
        + structured output + tools would violate the payload invariant).

        Fails over to the next tier when the connection or the initial response
        fails *before* any tokens have been yielded.
        """
        last_reason = "no tiers configured"
        candidates = self._candidates(require_vision=False, for_chat=True)
        for position, tier in enumerate(candidates):
            tier_tools = tools if tier.supports_tools else None
            attempt_tools_list = [tier_tools]
            failed_over = False
            while attempt_tools_list:
                current_tools = attempt_tools_list.pop(0)
                payload = build_chat_payload(
                    tier.model,
                    messages,
                    stream=True,
                    tools=current_tools,
                    response_format=None,
                    enable_thinking=enable_thinking and tier.supports_thinking,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                client = self._client_factory(tier.connect_timeout)
                started = False
                tool_calls: list[dict] = []
                parser = ThoughtStreamParser()
                retry_without_tools = False
                try:
                    await _ensure_private_tier(tier)
                    async with client.stream(
                        "POST", f"{tier.base_url}/chat/completions", json=payload
                    ) as resp:
                        reason = self._failover_reason_for_status(
                            tier, resp, is_final=position == len(candidates) - 1
                        )
                        if reason:
                            self._record_failover(tier, reason)
                            last_reason = reason
                            failed_over = True
                            break
                        if resp.status_code == 400 and current_tools:
                            aread = getattr(resp, "aread", None)
                            body_bytes = await aread() if aread is not None else b""
                            body_text = (
                                body_bytes.decode("utf-8", errors="ignore")
                                if isinstance(body_bytes, (bytes, bytearray))
                                else str(body_bytes or getattr(resp, "text", ""))
                            )
                            if self._is_tools_not_enabled(resp.status_code, body_text):
                                logger.warning(
                                    "LLM tier [%s] rejected tools (%s); retrying without tools",
                                    tier.name,
                                    tier.model,
                                )
                                retry_without_tools = True
                            else:
                                resp.raise_for_status()
                        else:
                            resp.raise_for_status()
                        if not retry_without_tools:
                            async for line in resp.aiter_lines():
                                if not line.startswith("data:"):
                                    continue
                                data_str = line[5:].strip()
                                if data_str == "[DONE]":
                                    break
                                try:
                                    chunk = json.loads(data_str)
                                except ValueError:
                                    continue
                                if not started:
                                    started = True
                                    self.active_tier = tier.name
                                    yield {"type": "tier", "tier": tier.name, "model": tier.model}
                                for choice in chunk.get("choices") or []:
                                    delta = choice.get("delta") or {}
                                    reasoning = _extract_reasoning(delta)
                                    if reasoning:
                                        yield {"type": "thinking", "text": reasoning}
                                    content = delta.get("content")
                                    if content:
                                        for kind, seg in parser.feed(content):
                                            yield {
                                                "type": "thinking" if kind == "thinking" else "token",
                                                "text": seg,
                                            }
                                    for tc in delta.get("tool_calls") or []:
                                        tool_calls = _merge_tool_call_deltas(tool_calls, tc)
                                if chunk.get("choices") and chunk["choices"][0].get("finish_reason"):
                                    break
                except _FAILOVER_EXCEPTIONS as exc:
                    self._record_failover(tier, f"{type(exc).__name__}: {exc}")
                    last_reason = f"{tier.name}: {type(exc).__name__}"
                    if started:
                        # Tokens already flowed; do not silently restart the stream.
                        raise
                    failed_over = True
                    break
                finally:
                    aclose = getattr(client, "aclose", None)
                    if aclose is not None:
                        await aclose()
                if retry_without_tools:
                    attempt_tools_list.append(None)
                    continue
                if not started:
                    break
                for kind, seg in parser.flush():
                    yield {"type": "thinking" if kind == "thinking" else "token", "text": seg}
                if tool_calls:
                    yield {"type": "tool_calls", "tool_calls": tool_calls}
                yield {"type": "done"}
                return
            if failed_over:
                continue
        raise RuntimeError(f"all LLM tiers failed (last: {last_reason})")

    # -- health ---------------------------------------------------------------

    async def probe_health(self) -> list[dict]:
        """Probe /models on every tier concurrently with a short timeout."""

        async def _probe(tier: LLMTier) -> dict:
            timeout_s = min(tier.connect_timeout, 2.5)
            started = time.perf_counter()
            client = self._client_factory(timeout_s)
            try:
                await _ensure_private_tier(tier)
                resp = await client.get(f"{tier.base_url}/models")
                latency_ms = int((time.perf_counter() - started) * 1000)
                if resp.status_code >= 400:
                    return {
                        "tier": tier.name,
                        "label": tier.label,
                        "status": "offline",
                        "latency_ms": latency_ms,
                        "models_count": 0,
                        "url": tier.base_url,
                        "model": tier.model,
                        "model_available": None,
                        "error": f"HTTP {resp.status_code}",
                    }
                data = resp.json()
                models = data.get("data") if isinstance(data, dict) else None
                count = len(models) if isinstance(models, list) else 0
                model_available: bool | None = None
                if isinstance(models, list):
                    model_available = any(
                        isinstance(m, dict)
                        and _same_model_name(tier.model, m.get("id"))
                        for m in models
                    )
                return {
                    "tier": tier.name,
                    "label": tier.label,
                    "status": "online",
                    "latency_ms": latency_ms,
                    "models_count": count,
                    "url": tier.base_url,
                    "model": tier.model,
                    "model_available": model_available,
                    "error": None,
                }
            except Exception as exc:  # any transport failure => offline
                latency_ms = int((time.perf_counter() - started) * 1000)
                return {
                    "tier": tier.name,
                    "label": tier.label,
                    "status": "offline",
                    "latency_ms": latency_ms,
                    "models_count": 0,
                    "url": tier.base_url,
                    "model": tier.model,
                    "model_available": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            finally:
                aclose = getattr(client, "aclose", None)
                if aclose is not None:
                    await aclose()

        return list(await asyncio.gather(*(_probe(t) for t in self.tiers)))


async def _ensure_private_tier(tier: LLMTier) -> None:
    if not tier.private_only:
        return
    try:
        await resolve_private(tier.base_url)
    except ValueError as exc:
        raise httpx.ConnectError(str(exc)) from exc


def _same_model_name(configured: str, listed: object) -> bool:
    """Match model ids, treating X and X:latest as the same model."""
    if not isinstance(listed, str):
        return False
    if configured == listed:
        return True
    return configured + ":latest" == listed or listed + ":latest" == configured


def _merge_tool_call_deltas(acc: list[dict], delta: dict) -> list[dict]:
    """Accumulate incremental tool_call deltas into complete call dicts."""
    idx = delta.get("index", len(acc))
    while len(acc) <= idx:
        acc.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
    slot = acc[idx]
    if delta.get("id"):
        slot["id"] = delta["id"]
    if delta.get("type"):
        slot["type"] = delta["type"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        slot["function"]["name"] += fn["name"]
    if fn.get("arguments"):
        slot["function"]["arguments"] += fn["arguments"]
    return acc