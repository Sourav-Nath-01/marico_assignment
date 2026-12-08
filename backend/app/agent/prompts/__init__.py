"""Prompt templates, rendered once per call (the rendered text is then frozen for that call)."""

from __future__ import annotations

from importlib import resources

SYSTEM_PROMPT_RESOURCE = "system_prompt.md"


def system_prompt_template() -> str:
    return resources.files(__package__).joinpath(SYSTEM_PROMPT_RESOURCE).read_text(encoding="utf-8")


def render_system_prompt(*, retailer_name: str, retailer_id: str, preferred_language: str, snapshot_date: str,
                         business_date: str) -> str:
    """Only identity-safe facts go into the system prompt: no history, stock or orders."""
    return system_prompt_template().format(
        retailer_name=retailer_name, retailer_id=retailer_id, preferred_language=preferred_language,
        snapshot_date=snapshot_date, business_date=business_date,
    )
