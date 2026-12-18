import importlib.util
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "panel_overlap_report.py"
spec = importlib.util.spec_from_file_location("panel_overlap_report", SCRIPT)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


def inventory():
    return {
        "raw": {str(i): {"lane": lane} for i, lane in enumerate(("a", "b", "a", "a", "b", "b"))},
        "transitions": [
            {"stage": "report", "raw_id": str(i), "target": target}
            for i, target in enumerate(("cross", "cross", "same", "same"))
        ]
        + [{"stage": "report", "raw_id": "4", "after": {"disposition": "refuted"}}],
    }


def test_merges_drops_and_unaccounted():
    stats = report.round_stats(inventory())
    assert stats["cross_lane"] == 1
    assert stats["same_lane_merges"] == 1
    assert stats["unaccounted"] == 1
    result = report.aggregate([stats, stats])
    assert result["raw"] == 12
    assert result["rounds"] == 2
    assert result["cross_lane_share"] == 0.5
    assert result["dropped_share_by_disposition"]["refuted"] == 1 / 6
    assert result["lanes"]["b"] == {"raw": 6, "dropped": 2, "drop_rate": 1 / 3}
    assert result["lane_pairs"] == [{"lanes": ["a", "b"], "survivors": 2}]


def test_stage_priority_and_last_transition():
    account = inventory()
    account["transitions"] += [
        {"stage": "synthesize", "raw_id": "5", "target": "early"},
        {"stage": "dispatcher", "raw_id": "0", "after": {"disposition": "refuted"}},
        {"stage": "report", "raw_id": "0", "after": {"disposition": "unsupported"}},
    ]
    stats = report.round_stats(account)
    assert stats["cross_lane"] == 0
    assert stats["dropped"]["unsupported"] == 1
    assert stats["unaccounted"] == 1
    for stage in ("verify", "synthesize"):
        account["transitions"] = [{"stage": stage, "raw_id": "0", "target": "x"}]
        assert report.round_stats(account)["stage"] == stage
    account["transitions"] = []
    assert report.round_stats(account)["unaccounted"] == 6
    assert report.aggregate([])["cross_lane_share"] == 0


def test_loading_since_and_cli(tmp_path):
    event = json.dumps({"event": "finding_accounting", "accounting": inventory()})
    (tmp_path / "2026-11-01.jsonl").write_text(event + "\n")
    (tmp_path / "2026-11-02.jsonl").write_bytes(
        (event + '\ninvalid\n[]\n{"event":"other"}\n{"event":"finding_accounting"}\n').encode() + b"\xff\n"
    )
    rounds, malformed = report.load_rounds(tmp_path, "2026-11-02")
    assert len(rounds) == 1
    assert malformed == 4
    assert len(report.load_rounds(tmp_path)[0]) == 2
    command = [sys.executable, str(SCRIPT), "--telemetry-dir", str(tmp_path), "--since", "2026-11-02"]
    result = subprocess.run(command + ["--json"], check=True, capture_output=True, text=True)
    data = json.loads(result.stdout)
    assert data["rounds"] == 1
    assert data["malformed_lines"] == 4
    assert data["lanes"]["a"]["raw"] == 3
    text = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    assert "refuted: 1" in text
    assert "Cross-lane: 1 (50.0%)" in text
    assert "Malformed lines: 4" in text
