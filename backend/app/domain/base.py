"""Shared base class for the immutable result and context models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class FrozenModel(BaseModel):
    """Immutable model with a closed shape: no unknown fields, no mutation after construction."""

    model_config = ConfigDict(frozen=True, extra="forbid")
