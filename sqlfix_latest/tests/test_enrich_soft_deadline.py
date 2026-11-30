"""The pipeline's per-lead soft deadline must be shorter than its hard cap, or the cap discards partial enrichment."""
import re
from pathlib import Path

PIPELINE = (Path(__file__).resolve().parents[1] / "app/integrations/prod/pipeline.py").read_text(encoding="utf-8")


def test_soft_deadline_is_a_fraction_of_the_hard_cap():
    m = re.search(r"enrichment_soft_budget_seconds = max\(0\.05, enrichment_timeout_seconds \* ([0-9.]+)\)", PIPELINE)
    assert m and 0 < float(m.group(1)) < 1


def test_worker_hands_the_soft_deadline_to_the_enrichment_layer():
    # enrich_for_pipeline reads lead["_enrichment_deadline_seconds"] first; without it the layer uses the same value as the
    # hard wait_for cap, the cap wins the race and the partial row is thrown away.
    assert 'lead.setdefault("_enrichment_deadline_seconds", enrichment_soft_budget_seconds)' in PIPELINE
    assert PIPELINE.index('lead.setdefault("_enrichment_deadline_seconds"') < PIPELINE.index("timeout=enrichment_timeout_seconds,")
