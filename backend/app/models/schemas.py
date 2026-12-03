from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Intent = Literal["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"]
Urgency = Literal["HIGH", "MEDIUM", "LOW"]

# Fields that can legitimately be missing from a message.
NULLABLE_FIELDS = ["contact_name", "email", "company_name", "company_domain", "budget"]


class Extracted(BaseModel):
    """What the LLM must return. Every key is required: a missing key is a
    validation error that triggers the repair retry, never a silent default."""

    model_config = ConfigDict(extra="ignore")

    contact_name: str | None
    email: str | None
    company_name: str | None
    company_domain: str | None
    intent: Intent
    urgency: Urgency
    budget: str | None
    summary: str
    confidence_score: float = Field(ge=0, le=1)
    missing_fields: list[str]

    @field_validator("contact_name", "email", "company_name", "company_domain", "budget", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str):
            v = v.strip()
            if v == "" or v.lower() in {"null", "none", "n/a", "unknown"}:
                return None
        return v

    @field_validator("summary", mode="before")
    @classmethod
    def _summary_text(cls, v):
        return v.strip() if isinstance(v, str) else v
