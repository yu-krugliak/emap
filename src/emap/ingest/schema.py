"""DTOs passed between message sources and the repository."""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from emap.db.models import Origin


class RawMessageIn(BaseModel):
    """A single text-bearing channel post ready to be persisted.

    Fields are explicitly whitelisted so we never carry author info. Sources construct these and
    only the repository consumes them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_id: int = Field(gt=0)
    external_id: int = Field(gt=0)
    text: str = Field(min_length=1)
    published_at: AwareDatetime
    received_at: AwareDatetime
    edited_at: AwareDatetime | None = None
    reply_to_external_id: int | None = None
    fwd_from_peer_id: int | None = None
    fwd_from_msg_id: int | None = None
    grouped_id: int | None = None
    origin: Origin

    @field_validator("text", mode="before")
    @classmethod
    def _no_nul(cls, value: object) -> object:
        # Postgres rejects NUL bytes in text columns, so strip them upfront instead of failing
        # inserts.
        return value.replace("\x00", "") if isinstance(value, str) else value

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        # Keep the raw text intact without stripping, just reject whitespace-only posts.
        if not value.strip():
            raise ValueError("text must contain non-whitespace characters")
        return value
