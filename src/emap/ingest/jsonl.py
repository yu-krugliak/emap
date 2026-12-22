"""Versioned JSONL format shared by export and replay (all reading/writing lives here).

Line 1 is a header listing the sources so each file is self-contained. Every following line is
a single post whose ``source`` matches a header ``key`` (channel username, or name if there
isn't one). We don't include DB IDs, queue state, or edit history, just the final post text.
"""

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Literal, TextIO

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

FORMAT_VERSION: Literal[1] = 1

_STRICT = ConfigDict(frozen=True, extra="forbid")


class SourceRecord(BaseModel):
    model_config = _STRICT

    key: str = Field(min_length=1)
    name: str = Field(min_length=1)
    tg_username: str | None = None
    is_official: bool = False
    trust: Decimal = Field(ge=0, le=1)
    default_region_code: str | None = None


class HeaderRecord(BaseModel):
    model_config = _STRICT

    type: Literal["header"] = "header"
    v: Literal[1] = FORMAT_VERSION
    sources: list[SourceRecord]


class MessageRecord(BaseModel):
    model_config = _STRICT

    type: Literal["message"] = "message"
    source: str
    external_id: int = Field(gt=0)
    text: str = Field(min_length=1)
    published_at: AwareDatetime
    edited_at: AwareDatetime | None = None
    received_at: AwareDatetime | None = None
    reply_to_external_id: int | None = None
    fwd_from_peer_id: int | None = None
    fwd_from_msg_id: int | None = None
    grouped_id: int | None = None


class FileFormatError(ValueError):
    def __init__(self, path: Path, line: int, why: str) -> None:
        super().__init__(f"{path}:{line}: {why}")


def write_line(out: TextIO, record: HeaderRecord | MessageRecord) -> None:
    out.write(record.model_dump_json(exclude_none=True))
    out.write("\n")


def read_file(path: Path) -> tuple[HeaderRecord, Iterator[MessageRecord]]:
    """Parse the header eagerly so bad files fail before any writes, then stream messages lazily."""
    fh = path.open(encoding="utf-8")
    try:
        first = fh.readline()
        try:
            header = HeaderRecord.model_validate_json(first)
        except ValidationError as exc:
            raise FileFormatError(
                path, 1, f"not a v{FORMAT_VERSION} header: {_short(exc)}"
            ) from exc
    except BaseException:
        fh.close()
        raise
    keys = {s.key for s in header.sources}
    if len(keys) != len(header.sources):
        fh.close()
        raise FileFormatError(path, 1, "duplicate source key in the header")

    def messages() -> Iterator[MessageRecord]:
        with fh:
            for number, line in enumerate(fh, start=2):
                if not line.strip():
                    continue
                try:
                    msg = MessageRecord.model_validate_json(line)
                except ValidationError as exc:
                    raise FileFormatError(path, number, _short(exc)) from exc
                if msg.source not in keys:
                    raise FileFormatError(path, number, f"unknown source {msg.source!r}")
                yield msg

    return header, messages()


def _short(exc: ValidationError) -> str:
    # Only include field names and messages so we don't leak raw post text into logs/errors.
    parts = []
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = ".".join(map(str, err["loc"])) or "(line)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)
