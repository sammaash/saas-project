"""Bot persona helpers shared by the bot runtime, its tools and evaluation."""
from __future__ import annotations

from typing import Any


def single_greeting(bot_persona: Any, business_hours: Any) -> tuple[dict[str, Any], Any]:
    """Retire the legacy ``business_hours.greeting``: the model gets one greeting.

    ``bot_persona.greeting`` (edited in Bot Studio -> Personality & guidelines) wins; the
    legacy value is used only when that is empty. The greeting is removed from the hours
    either way. Stored settings are not changed, so this is reversible."""
    persona = dict(bot_persona) if isinstance(bot_persona, dict) else {}
    if not isinstance(business_hours, dict) or "greeting" not in business_hours:
        return persona, business_hours
    hours = dict(business_hours)
    legacy = hours.pop("greeting")
    current = persona.get("greeting")
    if not (isinstance(current, str) and current.strip()) and isinstance(legacy, str) and legacy.strip():
        persona["greeting"] = legacy
    return persona, hours
