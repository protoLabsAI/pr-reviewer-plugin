"""A hung panel stage ends quickly, named (issue #397).

The step budgets live inside the runner, so a runner (or the gateway behind it) that stops
answering never honours them: mythxengine #1165 and #1298 both hung to the 9000s round
cancel with nothing saying which stage stalled. The dispatcher now times the stage the
host last reported via `on_step` and cancels the ATTEMPT when it outruns its budget +
grace — retried, then concluded as "stage <X> timed out" with no verdict.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from pr_reviewer import dispatch
from pr_reviewer.dispatch import STAGE_TIMEOUT_GRACE_S, StageTimeout

from tests.dispatch_helpers import HEAD, REPORT, RoutedGH, facts, make

# The recipe step the host reports for each stage, and the steps that precede it.
STAGE_STEPS = {
    "finders": ["find_correctness"],
    "synthesize": ["find_correctness", "synthesize"],
    "verify": ["find_correctness", "synthesize", "verify"],
    "report": ["find_correctness", "synthesize", "verify", "report"],
}

# Generous backstops: a stage timeout must end the round long before either of them.
BACKSTOPS = {"panel_attempt_timeout": 60, "round_timeout": 120, "shadow_mode": False}


def events(d, name):
    return [e for e in d.telemetry.read_all() if e.get("event") == name]


@pytest.fixture
def tiny_budgets(monkeypatch):
    """Every stage gets 0.1s (its step budget is 0 ⇒ the recipe default) + a 0.05s grace."""
    monkeypatch.setattr(dispatch, "STAGE_TIMEOUT_GRACE_S", 0.05)
    monkeypatch.setattr(dispatch, "_STAGE_DEFAULT_BUDGET_S", {s: 0.1 for s in dispatch.PANEL_STAGES})
    return 0.15


def hang_at(stage, *, hangs=1, done=None):
    """A runner that reports its steps up to `stage`, then never returns — for the first
    `hangs` attempts. Later attempts walk every stage and deliver the report."""
    calls = []

    async def runner(name, inputs, on_step=None):
        calls.append(name)
        if len(calls) <= hangs:
            for step in STAGE_STEPS[stage]:
                on_step(step)
            await asyncio.Event().wait()  # the dependency stopped answering
        for step in STAGE_STEPS["report"]:
            on_step(step)
        return {"output": REPORT, "failed": []}

    runner.calls = calls
    return runner


@pytest.mark.parametrize("stage", list(STAGE_STEPS))
async def test_a_hung_stage_ends_the_round_quickly_and_named(tmp_path, tiny_budgets, stage):
    escalations: list[str] = []
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    d = make(
        tmp_path,
        cfg={**BACKSTOPS, "panel_retries": 0},
        gh=gh,
        runner=hang_at(stage),
        inbox=lambda text, **_kw: escalations.append(text),
    )
    started = time.monotonic()
    outcome = await asyncio.wait_for(d.handle_pr_event("o/r", 1, HEAD, "opened"), timeout=5)
    assert time.monotonic() - started < 5
    assert outcome == "error:stage-timeout"  # not drop:round-timeout, not error:run-timed-out
    assert not [e for e in events(d, "drop") if e.get("reason") == dispatch.DROP_ROUND_TIMEOUT]

    # The operator is told WHICH stage hung, for how long, and that the PR is unreviewed.
    (text,) = escalations
    assert f"`{stage}`" in text and f"{tiny_budgets:g}s" in text and "UNREVIEWED" in text
    (ev,) = events(d, "stage_timeout")
    assert ev["stage"] == stage and ev["timeout_s"] == pytest.approx(tiny_budgets)

    # The review check goes red, titled with the stage — and no verdict is posted (#209).
    patches = [w for w in gh.check_writes if w["method"] == "PATCH"]
    assert patches and patches[-1]["conclusion"] == "failure"
    assert patches[-1]["output[title]"] == f"QA panel stage `{stage}` timed out — no verdict"
    assert gh.reviews_posted == []


async def test_a_hang_on_a_non_final_attempt_is_retried_and_the_retry_posts(tmp_path, tiny_budgets):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    runner = hang_at("verify", hangs=1)
    escalations: list[str] = []
    d = make(
        tmp_path,
        cfg={**BACKSTOPS, "panel_retries": 1},
        gh=gh,
        runner=runner,
        inbox=lambda text, **_kw: escalations.append(text),
    )
    outcome = await asyncio.wait_for(d.handle_pr_event("o/r", 1, HEAD, "opened"), timeout=5)
    assert outcome == "reviewed:FAIL"  # the default REPORT's confirmed major, posted normally
    assert len(runner.calls) == 2
    (retry,) = events(d, "panel_retry")
    assert retry["crashed"] == "stage-timeout:verify" and retry["stage"] == "verify" and retry["attempt"] == 1
    assert len(gh.reviews_posted) == 1
    assert not events(d, "stage_timeout") and escalations == []


async def test_a_host_that_swallows_the_cancel_still_posts_no_verdict(tmp_path, tiny_budgets):
    gh = RoutedGH(pr_facts=facts(), reviews=[])

    async def runner(name, inputs, on_step=None):
        on_step("synthesize")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # a host that eats the cancel and returns what it had
        return {"output": REPORT, "failed": []}

    d = make(tmp_path, cfg={**BACKSTOPS, "panel_retries": 0}, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    outcome = await asyncio.wait_for(d.handle_pr_event("o/r", 1, HEAD, "opened"), timeout=5)
    assert outcome == "error:stage-timeout"
    assert gh.reviews_posted == []


async def test_stages_inside_their_budget_are_never_cancelled(tmp_path, monkeypatch):
    # 0.3s per stage + 0.05s grace; each stage takes 0.15s, so the WHOLE run (0.6s) is past
    # any one stage's bound — the clock restarts per stage, it is not a round budget.
    monkeypatch.setattr(dispatch, "STAGE_TIMEOUT_GRACE_S", 0.05)
    monkeypatch.setattr(dispatch, "_STAGE_DEFAULT_BUDGET_S", {s: 0.3 for s in dispatch.PANEL_STAGES})
    gh = RoutedGH(pr_facts=facts(), reviews=[])

    async def runner(name, inputs, on_step=None):
        for step in ("find_correctness", "find_crossfile", "synthesize", "verify", "report"):
            on_step(step)
            await asyncio.sleep(0.15)
        return {"output": REPORT, "failed": []}

    d = make(tmp_path, cfg={**BACKSTOPS, "panel_retries": 0}, gh=gh, runner=runner)
    assert (await asyncio.wait_for(d.handle_pr_event("o/r", 1, HEAD, "opened"), timeout=5)) == "reviewed:FAIL"
    assert len(gh.reviews_posted) == 1
    assert not events(d, "panel_retry") and not events(d, "stage_timeout")


async def test_a_runner_without_on_step_is_left_to_the_attempt_backstop(tmp_path, tiny_budgets):
    gh = RoutedGH(pr_facts=facts(), reviews=[])

    async def runner(name, inputs):
        await asyncio.sleep(0.3)  # past every tiny stage bound, but no stage was ever reported
        return {"output": REPORT, "failed": []}

    d = make(tmp_path, cfg={**BACKSTOPS, "panel_retries": 0}, gh=gh, runner=runner)
    assert (await d.handle_pr_event("o/r", 1, HEAD, "opened")) == "reviewed:FAIL"


def test_the_stage_budget_is_the_step_budget_plus_grace(tmp_path):
    assert STAGE_TIMEOUT_GRACE_S == 120
    d = make(
        tmp_path,
        cfg={"finder_timeout_s": 600, "synthesize_timeout_s": 200, "verify_timeout_s": 400},
    )
    assert d.stage_budget_s("finders") == 600 + 120
    assert d.stage_budget_s("synthesize") == 200 + 120
    assert d.stage_budget_s("report") == 200 + 120  # synth_timeout covers report too
    assert d.stage_budget_s("verify") == 400 + 120


def test_an_unset_step_budget_falls_back_to_the_recipe_default_plus_grace(tmp_path):
    d = make(tmp_path, cfg={"finder_timeout_s": 0, "synthesize_timeout_s": 0, "verify_timeout_s": 0})
    for stage in ("synthesize", "verify", "report"):
        assert d.stage_budget_s(stage) == 300 + 120
    # The finders' recipe default is 900s (workflows/code-review-structural.yaml), so an
    # unset finder budget never cuts a finder the engine would still let run.
    assert d.stage_budget_s("finders") == 900 + 120


def test_the_structural_seat_and_the_report_step_map_to_their_stages():
    assert dispatch._stage_for_phase(dispatch._phase_for_step("find_structural")) == "finders"
    assert dispatch._stage_for_phase(dispatch._phase_for_step("report")) == "report"
    assert str(StageTimeout("verify", 420)) == "stage verify timed out after 420s"
