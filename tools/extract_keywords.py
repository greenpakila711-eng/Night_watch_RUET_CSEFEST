"""Regenerate keywords.json from the published table constants.

Run from the project root:  python tools/extract_keywords.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from facts import BUILTIN_FACTS, EVENT_FIELDS  # noqa: E402
from features import FEATURE_NAMES  # noqa: E402
from rules import OPERATORS  # noqa: E402
from validate import (  # noqa: E402
    AGE_BANDS,
    DECISIONS,
    ENTRY_MODES,
    EVENT_TYPES,
    RAILS,
    REASONS,
    SEGMENTS,
    VERDICTS,
)


def build() -> dict:
    return {
        "source": "Night Watch Rule Language section 2 (keyword table)",
        "event_types": sorted(EVENT_TYPES),
        "event_fields": list(EVENT_FIELDS),
        "builtin_facts": list(BUILTIN_FACTS),
        "features": sorted(FEATURE_NAMES),
        "operators": sorted(OPERATORS),
        "decisions": sorted(DECISIONS),
        "reasons": sorted(REASONS),
        "enums": {
            "rail": sorted(RAILS),
            "entry_mode": sorted(ENTRY_MODES),
            "verdict": sorted(VERDICTS),
            "segment": sorted(SEGMENTS),
            "age_band": sorted(AGE_BANDS),
        },
        "outcome_words": {
            "APPROVE": "approve",
            "HOLD": "hold",
            "DECLINE": "decline",
            "ACCOUNT_TAKEOVER": "account takeover",
            "MULE_ACTIVITY": "mule activity",
            "SOCIAL_ENGINEERING_SCAM": "social engineering scam",
            "CARD_TESTING": "card testing",
            "DORMANT_REACTIVATION": "dormant reactivation",
            "NONE": "no fraud reason",
            "freeze": "freeze the account",
            "stop": "don't check any further rules",
            "continue": "keep checking the rest",
        },
    }


if __name__ == "__main__":
    target = ROOT / "keywords.json"
    target.write_text(
        json.dumps(build(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"wrote {target}")
