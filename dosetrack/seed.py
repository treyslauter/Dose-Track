"""Seed default data (idempotent: only adds what is missing)."""

from __future__ import annotations

from sqlalchemy.orm import Session


def seed_all(session: Session) -> dict[str, int]:
    from .alerts import seed_default_rules
    from .ecqm import seed_params, seed_protocol_categories
    from .letters import seed_templates
    from .protocols import seed_standard_protocols

    return {
        "alert rules": seed_default_rules(session),
        "standard protocols": seed_standard_protocols(session),
        "letter templates": seed_templates(session),
        "CMS1074 category parameters": seed_params(session),
        "CMS1074 protocol categories": seed_protocol_categories(session),
    }
