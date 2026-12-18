"""Tests never write state into the developer's real `~/.protoagent/pr-reviewer`: the
autouse `_isolated_state_home` fixture points `PR_REVIEWER_HOME` at a temp dir, so a
plugin registered with no `state_root` writes its telemetry there."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

REAL_HOME = Path.home() / ".protoagent" / "pr-reviewer"
PAYLOAD = b'{"action": "opened", "repository": {"full_name": "o/r"}}'


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def test_pr_reviewer_home_is_a_temp_dir_not_the_real_home():
    home = Path(os.environ["PR_REVIEWER_HOME"])
    assert home.is_dir()
    assert not _inside(home, Path.home() / ".protoagent")


def test_a_registration_without_state_root_writes_telemetry_under_the_temp_home(monkeypatch):
    import pr_reviewer

    from tests.conftest import FakeRegistry

    monkeypatch.setenv("PR_REVIEWER_WEBHOOK_SECRET", "env-secret")
    home = Path(os.environ["PR_REVIEWER_HOME"])
    reg = FakeRegistry({})  # no state_root: the PR_REVIEWER_HOME fallback decides
    pr_reviewer.register(reg)
    public, _prefix = reg.routers[0]
    app = FastAPI()
    app.include_router(public, prefix="/plugins/pr-reviewer")

    r = TestClient(app).post(
        "/plugins/pr-reviewer/webhook",
        content=PAYLOAD,
        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64, "X-GitHub-Event": "pull_request"},
    )
    assert r.status_code == 403

    lines = [line for f in (home / "telemetry").glob("*.jsonl") for line in f.read_text().splitlines()]
    assert any('"bad-signature"' in line for line in lines), lines
    assert not _inside(home, REAL_HOME)
