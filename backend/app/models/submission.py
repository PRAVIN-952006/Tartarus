"""Pydantic model for an uploaded image submission."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SubmissionStatus = Literal["queued", "running", "completed", "failed", "expired"]


def hash_options(options: Mapping[str, Any]) -> str:
    """Return a stable hash of the analysis options.

    The keys are sorted before hashing, so ``{"a": 1, "b": 2}`` and
    ``{"b": 2, "a": 1}`` produce the same hash. Without that, the same
    image analysed with the same options could be stored twice just
    because the JSON key order differed.
    """
    payload = json.dumps(
        dict(options), sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Submission(BaseModel):
    """One uploaded image plus the analysis options it was queued with."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    filename: str = Field(min_length=1, max_length=255)
    mime: str = Field(pattern=r"^image/[a-z0-9][a-z0-9.+-]*$")
    size: int = Field(gt=0)
    status: SubmissionStatus = "queued"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime
    options: dict[str, Any] = Field(default_factory=dict)
    options_hash: str = ""
    encrypted_password: str | None = Field(default=None, repr=False)
    planned_analyzers: int = Field(default=0, ge=0)
    attempt_id: str | None = None

    @field_validator("sha256", mode="before")
    @classmethod
    def normalise_sha256(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("filename", mode="before")
    @classmethod
    def reject_paths(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        if cleaned in {".", ".."} or any(sep in cleaned for sep in ("/", "\\")):
            raise ValueError("filename must be a plain file name, not a path")
        return cleaned

    @field_validator("created_at", "expires_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def fill_options_hash(self) -> Submission:
        # Derived field: it always follows options, so callers cannot
        # send a hash that does not match the options they asked for.
        self.options_hash = hash_options(self.options)
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        return self

    def to_document(self) -> dict[str, Any]:
        """Return the MongoDB document for this submission."""
        # options can be changed after validation, so refresh the derived
        # hash here to keep the unique (sha256, options_hash) index honest.
        self.options_hash = hash_options(self.options)
        document = self.model_dump()
        document["_id"] = document.pop("id")
        return document

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Submission:
        """Build a submission from a MongoDB document."""
        data = dict(document)
        data["id"] = data.pop("_id")
        return cls.model_validate(data)
