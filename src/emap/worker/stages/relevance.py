"""Relevance classifier backed by the OpenRouter Decisions API."""

from __future__ import annotations

from emap.worker.gateway import ModelGateway
from emap.worker.prompts import DECISION_QUESTIONS, decision_prompt_hash
from emap.worker.protocols import (
    ClaimedMessage,
    MessageContext,
    ModelCallRecord,
    RelevanceResult,
)


def format_channel_label(ctx: MessageContext) -> str:
    label = ctx.channel_label
    if ctx.source.default_city_name:
        return f"{label} (city: {ctx.source.default_city_name})"
    return label


class RelevanceStage:
    def __init__(
        self,
        gateway: ModelGateway,
        *,
        military_threshold: float = 0.90,
        civilian_threshold: float = 0.55,
    ) -> None:
        self._gateway = gateway
        self._military_threshold = military_threshold
        self._civilian_threshold = civilian_threshold
        self._prompt_hash = decision_prompt_hash()

    async def classify(
        self, msg: ClaimedMessage, ctx: MessageContext
    ) -> tuple[RelevanceResult, list[ModelCallRecord]]:
        state: dict[str, str] = {
            "channel": format_channel_label(ctx),
            "post": msg.text,
        }
        if ctx.source.description:
            state["channel_description"] = ctx.source.description
        if ctx.source.default_city_name:
            state["default_city"] = ctx.source.default_city_name
        if ctx.immediate_reply_text:
            state["reply_to"] = ctx.immediate_reply_text

        probs, calls = await self._gateway.decide(
            state=state,
            questions=DECISION_QUESTIONS,
            prompt_hash=self._prompt_hash,
        )
        mil = probs.get("military_threat", 0.0)
        civ = probs.get("civilian_emergency", 0.0)
        score = max(mil, civ)
        is_relevant = (mil >= self._military_threshold) or (civ >= self._civilian_threshold)
        result = RelevanceResult(
            is_relevant=is_relevant,
            score=score,
            military_prob=mil,
            civilian_prob=civ,
            call=calls[-1],
        )
        return result, calls
