"""Checked-in synthetic examples must match the current templates and schema."""

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_checked_in_previews_match_renderer():
    previews = runpy.run_path(str(ROOT / "scripts/preview-pipeline-report.py"))["build_previews"]()
    examples = ROOT / "docs/pipeline-report-examples"
    assert {path.name for path in examples.glob("*.html")} | {
        path.name for path in examples.glob("*.txt")
    } == previews.keys()
    for name, content in previews.items():
        assert (examples / name).read_text(encoding="utf-8") == content
