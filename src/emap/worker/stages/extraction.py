"""Structured geo extraction using a ``json_schema`` chat completion."""

from __future__ import annotations

import re
from typing import Any

from emap.db.models import EventCategory
from emap.gazetteer.schemas import GeoExtractionInput
from emap.worker.gateway import ModelGateway
from emap.worker.prompts import ExtractionPrompt, load_extraction_prompt
from emap.worker.protocols import (
    ClaimedMessage,
    ExtractionResult,
    MessageContext,
    ModelCallRecord,
)

# Map threat subtypes from geo_schema.json onto our EventCategory enum.
THREAT_TO_CATEGORY: dict[str, EventCategory] = {
    "drone": EventCategory.DRONE,
    "jet_drone": EventCategory.DRONE,
    "fpv_drone": EventCategory.DRONE,
    "cruise_missile": EventCategory.MISSILE,
    "ballistic_missile": EventCategory.MISSILE,
    "aeroballistic_missile": EventCategory.MISSILE,
    "missile": EventCategory.MISSILE,
    "kab": EventCategory.KAB,
    "aviation": EventCategory.OTHER,
    "artillery": EventCategory.OTHER,
    "unspecified": EventCategory.OTHER,
    "fire": EventCategory.FIRE,
    "infrastructure": EventCategory.INFRASTRUCTURE,
    "natural": EventCategory.NATURAL,
    "technogenic": EventCategory.TECHNOGENIC,
    "transport": EventCategory.TRANSPORT,
    "other": EventCategory.OTHER,
}

# Ukrainian and Russian hedging phrases ("unconfirmed", "allegedly", "possibly", etc.).
_UNCERTAINTY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bза\s+непідтверджен\w+\s+дани\w+", re.IGNORECASE),
    re.compile(r"\bпо\s+неподтвержд[её]нн\w+\s+данн\w+", re.IGNORECASE),
    re.compile(r"\bза\s+попередні\w+\s+дани\w+", re.IGNORECASE),
    re.compile(r"\bпо\s+предварительн\w+\s+данн\w+", re.IGNORECASE),
    re.compile(r"\bнепідтверджен\w+", re.IGNORECASE),
    re.compile(r"\bнібито\b", re.IGNORECASE),
    re.compile(r"\bякобы\b", re.IGNORECASE),
    re.compile(r"\bпопередньо\b", re.IGNORECASE),
    re.compile(r"\bпредварительно\b", re.IGNORECASE),
    re.compile(r"\bймовірно\b", re.IGNORECASE),
    re.compile(r"\bвероятно\b", re.IGNORECASE),
    re.compile(r"\bможливо\b", re.IGNORECASE),
    re.compile(r"\bвозможно\b", re.IGNORECASE),
    re.compile(r"\bуточнюється\b", re.IGNORECASE),
    re.compile(r"\bуточняется\b", re.IGNORECASE),
    re.compile(r"\bза\s+чутками\b", re.IGNORECASE),
    re.compile(r"\bпо\s+слухам\b", re.IGNORECASE),
)


def map_threat_to_category(threat: str) -> EventCategory:
    return THREAT_TO_CATEGORY.get(threat, EventCategory.OTHER)


def detect_uncertainty(text: str) -> bool:
    """Check if the post uses hedging language like 'unconfirmed' or 'allegedly'."""
    return any(p.search(text) is not None for p in _UNCERTAINTY_PATTERNS)


def _normalize_vector_lists(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce a bare string or null into a list where the schema expects a list of place IDs."""
    features = raw.get("features")
    if isinstance(features, list):
        for feat in features:
            if not isinstance(feat, dict):
                continue
            vec = feat.get("vector")
            if isinstance(vec, dict):
                for key in ("from", "to", "via"):
                    val = vec.get(key)
                    if val is None:
                        vec[key] = []
                    elif isinstance(val, str):
                        vec[key] = [val]
    return raw


class ExtractionStage:
    def __init__(
        self,
        gateway: ModelGateway,
        *,
        prompt: ExtractionPrompt | None = None,
    ) -> None:
        self._gateway = gateway
        self._prompt = prompt or load_extraction_prompt()

    async def extract(
        self, msg: ClaimedMessage, ctx: MessageContext
    ) -> tuple[ExtractionResult, list[ModelCallRecord]]:
        messages = self._prompt.messages(
            channel=ctx.channel_label,
            post=msg.text,
            reply_to=ctx.immediate_reply_text,
            city=ctx.source.default_city_name,
        )
        raw_obj, calls = await self._gateway.extract_structured(
            messages=messages,
            response_format=self._prompt.response_format(),
            prompt_hash=self._prompt.hash,
        )
        extraction = GeoExtractionInput.model_validate(_normalize_vector_lists(raw_obj))
        result = ExtractionResult(
            extraction=extraction,
            uncertainty_detected=detect_uncertainty(msg.text),
            call=calls[-1],
        )
        return result, calls
