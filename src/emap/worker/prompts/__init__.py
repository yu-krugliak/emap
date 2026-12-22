"""Prompt loading and version hashing for tg-worker (decision + geo extraction)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent
SYSTEM_FILE = PROMPTS_DIR / "geo_extract.md"
SCHEMA_FILE = PROMPTS_DIR / "geo_schema.json"
EXAMPLES_FILE = PROMPTS_DIR / "geo_examples.jsonl"

_UNSUPPORTED = ("$schema", "pattern", "minItems")
RENDER_VERSION = b"field-guide-v4"

# Validated 2-question binary decision schema (poc/decision/eval-summary.md, prompt db6469fa).
DECISION_QUESTIONS: dict[str, Any] = {
    "military_threat": {
        "type": "noul",
        "instructions": (
            "Does this Telegram post report active or newly occurred movement, "
            "launches, strikes, or activity of military threats inside Ukraine (missiles, drones, "
            "guided bombs, aviation, artillery)? Do not flag posts that only report statistics. "
            "If channel_description is provided, use it to understand what the channel monitors "
            "(on air-threat monitoring channels, a bare place/district name reports an active "
            "aerial threat there). If reply_to is provided, use it only as context to understand "
            "the post. If default_city (or '(city: X)' in channel) is given, treat implicit city "
            "references or bare district/neighborhood/landmark alerts without another city as "
            "referring to that city unless another location is stated."
        ),
        "criteria": {
            "true": (
                "Active or newly occurred military threat in Ukraine: UAV/Shahed/FPV/jet "
                "drones (🛵, 🏍, БпЛА, шахед, мопед, реактивний БпЛА, реактив, FPV), missiles "
                "(🚀, ☄️, ракети, пуски, балістика, крилаті/аеробалістичні ракети, Калібр, Х-101, "
                "Іскандер, Кинджал, Бандероль, швидкісна ціль), guided aerial bombs (💣, КАБ), "
                "tactical aviation threats, shelling/strikes — including terse live monitor alerts "
                "(even a single place or district name on an air-threat monitoring channel)."
            ),
            "false": (
                "Air raid alert start or end (handled via a separate API), all-clear or target "
                "lost/ended messages (e.g. 'відбій', 'ціль втрачена', 'локаційно втрачено', "
                "'чисто'), posts with statistics or periodic summaries, forecasts of possible "
                "future attacks, retrospective digests, events outside Ukraine, politics, "
                "analysis, appeals, ads, channel promotion, test posts, or purely civilian "
                "incidents with no military threat."
            ),
        },
    },
    "civilian_emergency": {
        "type": "noul",
        "instructions": (
            "Does this Telegram post report active or newly occurred damage, "
            "destruction, or an emergency hazard at a civilian object or infrastructure inside "
            "Ukraine? Do not flag posts that only report statistics. "
            "If channel_description is provided, use it as context to understand the channel. "
            "If reply_to is provided, use it only as context to understand the post. "
            "If default_city (or '(city: X)' in channel) is given, treat implicit city references "
            "or bare district/neighborhood/landmark alerts without another city as referring to "
            "that city unless another location is stated."
        ),
        "criteria": {
            "true": (
                "Active or newly occurred damage or emergency in Ukraine: destroyed or "
                "damaged residential/civilian building, damaged or closed bridge, metro or rail "
                "disruption, fire or smoke, unplanned/emergency power, water, or heating outage, "
                "natural disaster (flood, storm, squall, earthquake), or technogenic/industrial "
                "accident (leak, chemical release)."
            ),
            "false": (
                "Routine road traffic accidents (ДТП), routine scheduled power outage "
                "timetables, air raid alert start or end, posts with statistics or periodic "
                "summaries, retrospective digests or crime/investigation updates without an active "
                "hazard, events outside Ukraine, politics, analysis, appeals, ads, "
                "channel promotion, or test posts."
            ),
        },
    },
}


@lru_cache(maxsize=1)
def decision_prompt_hash() -> str:
    raw = json.dumps(DECISION_QUESTIONS, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:8]


def field_guide(schema: dict[str, Any]) -> str:
    """Render schema field descriptions into a concise text guide for the system prompt."""
    defs = schema.get("$defs", {})
    lines: list[str] = []
    rendered: dict[str, str] = {}

    def walk(node: dict[str, Any], path: str) -> None:
        ref = next((a["$ref"] for a in node.get("anyOf", []) if "$ref" in a), None)
        if ref is not None:
            name = ref.rsplit("/", 1)[-1]
            if name in rendered:
                lines.append(f"- {path}: same fields as {rendered[name]}, or null.")
                return
            rendered[name] = path
            node = defs[name]
        desc = node.get("description")
        raw_enum = node.get("enum", [])
        nullable = None in raw_enum
        values = [v for v in raw_enum if v is not None]
        if path and (desc or values):
            line = f"- {path}"
            if values:
                line += f" (one of: {', '.join(values)}{', or null' if nullable else ''})"
            lines.append(line + (f": {desc}" if desc else ""))
        for name, child in node.get("properties", {}).items():
            walk(child, f"{path}.{name}" if path else name)
        if "items" in node and isinstance(node["items"], dict):
            walk(node["items"], f"{path}[]")

    walk(schema, "")
    return "Fields of the JSON answer:\n" + "\n".join(lines)


@dataclass(frozen=True)
class ExtractionPrompt:
    system: str
    schema: dict[str, Any]
    examples: list[dict[str, Any]]
    hash: str

    def user_message(
        self,
        channel: str,
        post: str,
        reply_to: str | None = None,
        city: str | None = None,
    ) -> str:
        header = f"Channel: {channel} (city: {city})" if city else f"Channel: {channel}"
        parts = [header]
        if reply_to:
            parts.append(
                "Reply to (context only — do NOT extract places or features from this message):\n"
                + reply_to
            )
        parts.append(f"Post:\n{post}")
        return "\n".join(parts)

    def messages(
        self,
        channel: str,
        post: str,
        reply_to: str | None = None,
        city: str | None = None,
    ) -> list[dict[str, str]]:
        system = self.system.rstrip() + "\n\n" + field_guide(self.schema) + "\n"
        out = [{"role": "system", "content": system}]
        for ex in self.examples:
            out.append(
                {
                    "role": "user",
                    "content": self.user_message(
                        ex["channel"], ex["post"], ex.get("reply_to"), ex.get("city")
                    ),
                }
            )
            out.append(
                {"role": "assistant", "content": json.dumps(ex["output"], ensure_ascii=False)}
            )
        out.append({"role": "user", "content": self.user_message(channel, post, reply_to, city)})
        return out

    def response_format(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {"name": "geo", "strict": True, "schema": self.schema},
        }


def _strip_unsupported(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_unsupported(v) for k, v in node.items() if k not in _UNSUPPORTED}
    if isinstance(node, list):
        return [_strip_unsupported(v) for v in node]
    return node


@lru_cache(maxsize=1)
def load_extraction_prompt() -> ExtractionPrompt:
    system_raw = SYSTEM_FILE.read_bytes()
    schema_raw = SCHEMA_FILE.read_bytes()
    examples_raw = EXAMPLES_FILE.read_bytes() if EXAMPLES_FILE.exists() else b""
    digest = hashlib.sha256(
        system_raw + b"\0" + schema_raw + b"\0" + examples_raw + b"\0" + RENDER_VERSION
    )
    examples = [
        json.loads(line) for line in examples_raw.decode("utf-8").splitlines() if line.strip()
    ]
    return ExtractionPrompt(
        system=system_raw.decode("utf-8"),
        schema=_strip_unsupported(json.loads(schema_raw.decode("utf-8"))),
        examples=examples,
        hash=digest.hexdigest()[:8],
    )
