from pathlib import Path
import re

RULES_DIR = Path("rules")
TOPICS = ["joins_and_lookups", "entities_and_fanout", "dates_and_status", "ambiguity_and_safety"]


def test_rules_index_is_compact_and_links_all_topics():
    idx = (RULES_DIR / "rules_index.md").read_text()
    assert len(idx.splitlines()) <= 50
    for topic in TOPICS:
        assert topic in idx
        assert (RULES_DIR / f"{topic}.md").exists()


def test_rules_contain_no_hardcoded_sample_constants():
    forbidden = ["2026-11-30", "Harbour Family", "Southbay", "9001", "9030", "401", "1775", "42923"]
    for p in RULES_DIR.glob("*.md"):
        text = p.read_text()
        for token in forbidden:
            assert token not in text, f"Forbidden sample-specific token {token!r} in {p.name}"
