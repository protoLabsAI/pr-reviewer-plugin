"""Changed-line measurement preserves output unless explicitly enforced."""

from unittest.mock import AsyncMock, Mock

import pytest
from pr_reviewer import protopatch as pp

from tests.test_mapping import RECORD

RANGES = {"lib/cache.ts": [(10, 10)]}


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce", "unknown"])
@pytest.mark.parametrize(
    "ranges,evidence,outside",
    [
        (RANGES, RECORD["evidence"], True),
        (None, RECORD["evidence"], False),
        ({}, RECORD["evidence"], False),
        (RANGES, [], False),
        (RANGES, [{"quote": "no path"}], False),
        (RANGES, RECORD["evidence"] + [{"path": "lib/cache.ts", "startLine": 15}], False),
        (RANGES, [{"path": "lib/cache.ts", "startLine": 5}], False),
        (RANGES, [{"path": "lib/cache.ts", "startLine": 16}], True),
    ],
)
def test_scope(tmp_path, mode, ranges, evidence, outside):
    record = {**RECORD, "evidence": evidence}
    assert pp.outside_changed_lines(record, ranges) is outside
    dropped = []
    findings = pp.read_findings(tmp_path, None, ranges, cached=[record, record], line_scope=mode, would_drop=dropped)
    assert len(findings) == (0 if mode == "enforce" and outside else 1)
    assert len(dropped) == int(outside and mode != "off")
    assert pp.read_findings(tmp_path, None, ranges, cached=[record]) == [pp.map_finding(record, ranges)]


def test_file_confinement_and_reportability(tmp_path):
    dropped = []
    assert (
        pp.read_findings(tmp_path, {"other.py"}, RANGES, cached=[RECORD], line_scope="shadow", would_drop=dropped) == []
    )
    assert (
        pp.read_findings(
            tmp_path, None, RANGES, cached=[{**RECORD, "status": "fixed"}], line_scope="shadow", would_drop=dropped
        )
        == []
    )
    assert dropped == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "shadow", "enforce", "off", "unknown"])
async def test_render(tmp_path, monkeypatch, mode):
    cfg = {"state_root": str(tmp_path), "structural_result_cache": False}
    if mode is not None:
        cfg["structural_line_scope"] = mode
    runner = pp.ProtoPatchRunner(cfg)
    runner._changed_ranges = AsyncMock(return_value=RANGES)
    runner.lint.check = AsyncMock(side_effect=lambda checkout, findings: (findings, [], ""))
    monkeypatch.setattr(pp, "premark_refuted", lambda *args: 0)
    sink = Mock()
    monkeypatch.setattr(pp, "_telemetry", lambda cfg: sink)
    record = {**RECORD, "title": "x" * 250}
    args = dict(
        pr=1,
        repo="o/r",
        head_sha="head",
        base_sha="base",
        checkout=tmp_path,
        changed={"lib/cache.ts"},
        state_dir=tmp_path,
        elapsed=1,
        cached=[{"records": [record, record]}],
    )
    output = await runner._render_findings(**args)
    effective = mode if mode in ("off", "enforce") else "shadow"
    assert runner.line_scope == effective
    if effective == "off":
        sink.emit.assert_not_called()
    else:
        sink.emit.assert_called_once_with(
            "structural_line_scope",
            repo="o/r",
            pr=1,
            sha="head",
            mode=effective,
            reported=int(effective != "enforce"),
            would_drop=1,
            dropped=[{"file": "lib/cache.ts", "line": 42, "severity": "major", "claim": "x" * 200}],
        )
    runner.line_scope = "off"
    baseline = await runner._render_findings(**args)
    assert (output == baseline) is (effective != "enforce")
