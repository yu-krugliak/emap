"""OpenRouter HTTP client for the Decisions API (relevance) and Chat Completions (extraction).

Each HTTP attempt logs a ``ModelCallRecord`` for ``model_calls`` and emits an OTel span.
Neither includes raw post text or the API key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any, NamedTuple

import httpx
from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, StatusCode

from emap.db.models import ModelCallStage, ModelCallStatus
from emap.worker.config import ModelsConfig
from emap.worker.protocols import ModelCallRecord

log = logging.getLogger(__name__)

_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_TRACER_NAME = "emap.worker.gateway"


class ModelGatewayError(RuntimeError):
    """Raised when a model call still fails after all retries and any configured fallback."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        calls: list[ModelCallRecord] | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.calls: list[ModelCallRecord] = calls or []


class _BadPayload(Exception):
    """Model returned HTTP 200, but the response body wasn't in the shape we expect."""


class _Attempts(NamedTuple):
    payload: dict[str, Any] | None
    records: list[ModelCallRecord]
    error: str | None
    retryable: bool


def _parse_usage(payload: dict[str, Any]) -> tuple[int | None, int | None, Decimal | None]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None, None
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    cost = usage.get("cost")
    prompt_tokens = int(pt) if isinstance(pt, (int, float)) else None
    completion_tokens = int(ct) if isinstance(ct, (int, float)) else None
    cost_usd: Decimal | None = None
    if isinstance(cost, (int, float, str)):
        try:
            cost_usd = Decimal(str(cost)).quantize(Decimal("0.000001"))
        except Exception:
            cost_usd = None
    return prompt_tokens, completion_tokens, cost_usd


def _extract_json_content(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object from model, got {type(parsed).__name__}")
    return parsed


def _record_usage_attrs(span: Span, calls: list[ModelCallRecord], primary_model: str) -> None:
    span.set_attribute("emap.attempts", len(calls))
    if not calls:
        return
    last = calls[-1]
    span.set_attribute("gen_ai.response.model", last.model_id)
    span.set_attribute("emap.used_fallback", last.model_id != primary_model)
    in_tok = sum(c.prompt_tokens for c in calls if c.prompt_tokens is not None)
    out_tok = sum(c.completion_tokens for c in calls if c.completion_tokens is not None)
    total_cost = sum((c.cost_usd for c in calls if c.cost_usd is not None), Decimal(0))
    if in_tok:
        span.set_attribute("gen_ai.usage.input_tokens", in_tok)
    if out_tok:
        span.set_attribute("gen_ai.usage.output_tokens", out_tok)
    if total_cost > 0:
        span.set_attribute("emap.cost_usd", float(total_cost))


def _models(primary: str, fallback: str | None) -> list[str]:
    return [primary, fallback] if fallback else [primary]


def _is_retryable_response(resp: httpx.Response) -> bool:
    if resp.status_code in _RETRYABLE_STATUS:
        return True
    # OpenRouter sometimes returns a transient 402 while concurrent in-flight requests hold credit
    # reservations.
    return resp.status_code == 402 and "in-flight" in resp.text.lower()


def _retry_after_seconds(resp: httpx.Response, max_s: float) -> float | None:
    raw = resp.headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return min(max(val, 0.0), max_s)


class ModelGateway:
    def __init__(
        self,
        config: ModelsConfig,
        api_key: str,
        *,
        client: httpx.AsyncClient | None = None,
        tracer: trace.Tracer | None = None,
    ) -> None:
        self._cfg = config
        self._api_key = api_key
        self._tracer_override = tracer
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=config.openrouter_base_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            limits=httpx.Limits(
                max_connections=config.max_concurrent_requests * 2,
                max_keepalive_connections=config.max_concurrent_requests,
            ),
        )
        self._sem = asyncio.Semaphore(config.max_concurrent_requests)
        self._pace_lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def _pace(self) -> None:
        interval = self._cfg.min_request_interval_seconds
        if interval <= 0:
            return
        async with self._pace_lock:
            now = time.monotonic()
            wait_s = self._last_request_at + interval - now
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            self._last_request_at = time.monotonic()

    def _tracer(self) -> trace.Tracer:
        return self._tracer_override or trace.get_tracer(_TRACER_NAME)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def decide(
        self,
        *,
        state: dict[str, Any] | str,
        questions: dict[str, Any],
        prompt_hash: str,
    ) -> tuple[dict[str, float], list[ModelCallRecord]]:
        """Call the Decisions API, trying the fallback model if the primary fails."""

        def parse(payload: dict[str, Any], model_id: str) -> dict[str, float]:
            probs = self._parse_decision_answers(payload, questions)
            if probs is None:
                raise _BadPayload(f"invalid decision response shape from {model_id}")
            return probs

        def annotate(span: Span, calls: list[ModelCallRecord], probs: dict[str, float]) -> None:
            calls[-1] = replace(calls[-1], probabilities=probs)
            for q_name, p_val in probs.items():
                span.set_attribute(f"emap.decision.{q_name}", p_val)

        return await self._with_fallback(
            span_name="openrouter.decide",
            operation="decision",
            models=_models(self._cfg.decision_model, self._cfg.decision_fallback_model),
            stage=ModelCallStage.RELEVANCE,
            path="/alpha/decisions",
            body_for=lambda model_id: {"model": model_id, "state": state, "questions": questions},
            timeout_s=self._cfg.decision_timeout_seconds,
            prompt_hash=prompt_hash,
            parse=parse,
            on_success=annotate,
            default_error="decision call failed",
        )

    async def extract_structured(
        self,
        *,
        messages: list[dict[str, str]],
        response_format: dict[str, Any],
        prompt_hash: str,
    ) -> tuple[dict[str, Any], list[ModelCallRecord]]:
        """Call Chat Completions with a strict ``json_schema``, falling back to a secondary model if
        configured.
        """

        def parse(payload: dict[str, Any], model_id: str) -> dict[str, Any]:
            try:
                choices = payload.get("choices") or []
                content = choices[0]["message"]["content"]
                return _extract_json_content(str(content))
            except Exception as exc:
                raise _BadPayload(f"malformed JSON from {model_id}: {exc}") from exc

        return await self._with_fallback(
            span_name="openrouter.extract_structured",
            operation="chat",
            models=_models(self._cfg.extraction_model, self._cfg.extraction_fallback_model),
            stage=ModelCallStage.EXTRACTION,
            path="/v1/chat/completions",
            body_for=lambda model_id: {
                "model": model_id,
                "messages": messages,
                "response_format": response_format,
                "temperature": 0,
            },
            timeout_s=self._cfg.extraction_timeout_seconds,
            prompt_hash=prompt_hash,
            parse=parse,
            default_error="extraction call failed",
        )

    async def _with_fallback[T](
        self,
        *,
        span_name: str,
        operation: str,
        models: list[str],
        stage: ModelCallStage,
        path: str,
        body_for: Callable[[str], dict[str, Any]],
        timeout_s: float,
        prompt_hash: str,
        parse: Callable[[dict[str, Any], str], T],
        default_error: str,
        on_success: Callable[[Span, list[ModelCallRecord], T], None] | None = None,
    ) -> tuple[T, list[ModelCallRecord]]:
        """Try each model in order, starting with ``models[0]`` as the primary."""
        primary_model = models[0]
        all_calls: list[ModelCallRecord] = []
        last_error = default_error
        retryable = True

        with self._tracer().start_as_current_span(
            span_name,
            kind=SpanKind.CLIENT,
            attributes={
                "gen_ai.system": "openrouter",
                "gen_ai.operation.name": operation,
                "gen_ai.request.model": primary_model,
                "emap.prompt_hash": prompt_hash,
            },
        ) as span:
            for model_id in models:
                res = await self._request_with_retry(
                    path=path,
                    body=body_for(model_id),
                    stage=stage,
                    model_id=model_id,
                    prompt_hash=prompt_hash,
                    request_timeout_s=timeout_s,
                )
                all_calls.extend(res.records)
                if res.payload is None:
                    last_error = res.error or last_error
                    retryable = res.retryable
                    continue
                try:
                    result = parse(res.payload, model_id)
                except _BadPayload as exc:
                    last_error = str(exc)
                    all_calls[-1] = replace(
                        all_calls[-1], status=ModelCallStatus.ERROR, error=last_error
                    )
                    continue
                _record_usage_attrs(span, all_calls, primary_model)
                if on_success is not None:
                    on_success(span, all_calls, result)
                return result, all_calls

            _record_usage_attrs(span, all_calls, primary_model)
            span.set_status(StatusCode.ERROR, last_error)
            raise ModelGatewayError(last_error, retryable=retryable, calls=all_calls)

    async def _request_with_retry(
        self,
        *,
        path: str,
        body: dict[str, Any],
        stage: ModelCallStage,
        model_id: str,
        prompt_hash: str,
        request_timeout_s: float,
    ) -> _Attempts:
        records: list[ModelCallRecord] = []
        attempts = self._cfg.max_retries + 1
        last_err: str | None = None
        last_retryable = True

        def failure(status: ModelCallStatus, latency_ms: int, error: str) -> ModelCallRecord:
            return ModelCallRecord(
                stage=stage,
                model_id=model_id,
                prompt_hash=prompt_hash,
                latency_ms=latency_ms,
                status=status,
                error=error,
            )

        for attempt in range(attempts):
            started = time.perf_counter()
            retry_after: float | None = None
            with self._tracer().start_as_current_span(
                "openrouter.http",
                kind=SpanKind.CLIENT,
                attributes={
                    "http.request.method": "POST",
                    "url.path": path,
                    "gen_ai.system": "openrouter",
                    "gen_ai.request.model": model_id,
                    "emap.stage": stage.value,
                    "emap.attempt": attempt + 1,
                    "emap.prompt_hash": prompt_hash,
                },
            ) as span:
                try:
                    async with self._sem:
                        await self._pace()
                        resp = await self._client.post(path, json=body, timeout=request_timeout_s)
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    span.set_attribute("http.response.status_code", resp.status_code)
                    span.set_attribute("emap.latency_ms", latency_ms)

                    if resp.status_code == 200:
                        payload = resp.json()
                        if isinstance(payload, dict) and "error" in payload:
                            err_msg = json.dumps(payload["error"], ensure_ascii=False)[:500]
                            self._failed_attempt(
                                span,
                                records,
                                failure(ModelCallStatus.ERROR, latency_ms, err_msg),
                                http_status=resp.status_code,
                                attempt=attempt + 1,
                            )
                            last_err = err_msg
                            last_retryable = True
                        else:
                            pt, ct, cost = _parse_usage(payload)
                            span.set_attribute("emap.call_status", ModelCallStatus.OK.value)
                            if pt is not None:
                                span.set_attribute("gen_ai.usage.input_tokens", pt)
                            if ct is not None:
                                span.set_attribute("gen_ai.usage.output_tokens", ct)
                            if cost is not None:
                                span.set_attribute("emap.cost_usd", float(cost))
                            record = ModelCallRecord(
                                stage=stage,
                                model_id=model_id,
                                prompt_hash=prompt_hash,
                                latency_ms=latency_ms,
                                status=ModelCallStatus.OK,
                                prompt_tokens=pt,
                                completion_tokens=ct,
                                cost_usd=cost,
                            )
                            records.append(record)
                            self._log_call(
                                record, http_status=resp.status_code, attempt=attempt + 1
                            )
                            return _Attempts(payload, records, None, False)
                    else:
                        is_retryable = _is_retryable_response(resp)
                        retry_after = _retry_after_seconds(resp, self._cfg.retry_max_seconds)
                        err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
                        self._failed_attempt(
                            span,
                            records,
                            failure(ModelCallStatus.ERROR, latency_ms, err_msg),
                            http_status=resp.status_code,
                            attempt=attempt + 1,
                            retryable=is_retryable,
                        )
                        last_err = err_msg
                        last_retryable = is_retryable
                        if not is_retryable:
                            return _Attempts(None, records, last_err, False)
                except httpx.TimeoutException as exc:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    last_err = f"timeout: {exc}"
                    last_retryable = True
                    span.set_attribute("emap.latency_ms", latency_ms)
                    self._failed_attempt(
                        span,
                        records,
                        failure(ModelCallStatus.TIMEOUT, latency_ms, last_err),
                        http_status=None,
                        attempt=attempt + 1,
                        exc=exc,
                    )
                except httpx.HTTPError as exc:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    last_err = f"transport error: {exc}"
                    last_retryable = True
                    span.set_attribute("emap.latency_ms", latency_ms)
                    self._failed_attempt(
                        span,
                        records,
                        failure(ModelCallStatus.ERROR, latency_ms, last_err),
                        http_status=None,
                        attempt=attempt + 1,
                        exc=exc,
                    )

                if attempt + 1 < attempts:
                    base_delay = min(
                        self._cfg.retry_base_seconds * (2**attempt),
                        self._cfg.retry_max_seconds,
                    )
                    jitter = random.uniform(0.0, base_delay * 0.25)  # noqa: S311
                    delay = retry_after if retry_after is not None else (base_delay + jitter)
                    span.add_event("retry", {"delay_s": round(delay, 3)})
                    await asyncio.sleep(delay)

        return _Attempts(None, records, last_err, last_retryable)

    def _failed_attempt(
        self,
        span: Span,
        records: list[ModelCallRecord],
        record: ModelCallRecord,
        *,
        http_status: int | None,
        attempt: int,
        retryable: bool | None = None,
        exc: BaseException | None = None,
    ) -> None:
        span.set_attribute("emap.call_status", record.status.value)
        if retryable is not None:
            span.set_attribute("emap.retryable", retryable)
        span.set_status(StatusCode.ERROR, record.error)
        if exc is not None:
            span.record_exception(exc)
        records.append(record)
        self._log_call(record, http_status=http_status, attempt=attempt)

    @staticmethod
    def _log_call(record: ModelCallRecord, *, http_status: int | None, attempt: int) -> None:
        cost_f = float(record.cost_usd) if record.cost_usd is not None else 0.0
        extra: dict[str, Any] = {
            "event": "openrouter_call",
            "stage": record.stage.value,
            "llm_kind": "decision" if record.stage == ModelCallStage.RELEVANCE else "geo",
            "model": record.model_id,
            "prompt_hash": record.prompt_hash,
            "status": record.status.value,
            "attempt": attempt,
            "latency_ms": record.latency_ms,
            "prompt_tokens": record.prompt_tokens,
            "completion_tokens": record.completion_tokens,
            "cost_usd": cost_f,
        }
        if http_status is not None:
            extra["http_status"] = http_status
        if record.status == ModelCallStatus.OK:
            log.info(
                "openrouter %s (%s) ok latency=%dms tokens=%s/%s cost=$%.6f",
                extra["llm_kind"],
                record.model_id,
                record.latency_ms,
                record.prompt_tokens,
                record.completion_tokens,
                cost_f,
                extra=extra,
            )
        else:
            log.warning(
                "openrouter %s (%s) %s attempt=%d latency=%dms http=%s",
                extra["llm_kind"],
                record.model_id,
                record.status.value,
                attempt,
                record.latency_ms,
                http_status,
                extra=extra,
            )

    @staticmethod
    def _parse_decision_answers(
        payload: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, float] | None:
        answers = payload.get("answers")
        if not isinstance(answers, dict):
            return None
        probs: dict[str, float] = {}
        for key in questions:
            ans = answers.get(key)
            if not isinstance(ans, dict) or ans.get("type") != "noul":
                return None
            val = ans.get("noul")
            if not isinstance(val, (int, float)):
                return None
            probs[key] = float(val)
        return probs
