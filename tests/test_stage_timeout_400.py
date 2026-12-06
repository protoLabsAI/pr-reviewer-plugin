"""A hung finder ends as a named Gap and the panel still posts a verdict (issue #400).

#397 bounded every panel stage dispatcher-side, but a finders stage that ran past its budget
discarded the whole round — even when four of five lanes had answered. The host reports each
finished step on `on_step({"phase": "end", "step_id", "output"})`, so the dispatcher keeps
those outputs, seeds them into a re-run with a Gap for every lane that never answered, and
lets synthesize → verify → report finish the round. A hung tail stage still never yields a
verdict (#209), and a round with nothing to carry on (no lane finished, a runner without
`seed_outputs`, a failed continuation) ends exactly as #397 does.
"""

from __future__ import annotations

import asyncio
from urllib.parse import unquote

import pytest
from pr_reviewer import dispatch
from pr_reviewer.finding_accounting import LANES

from tests.dispatch_helpers import HEAD, REPORT, RoutedGH, facts, make

FINDERS = ("find_correctness", "find_removed_behavior", "find_crossfile", "find_conventions")
FINDER_OUT = "FINDER_STATUS: reviewed n=0\n\n```json\n[]\n```"
TAIL = ("synthesize", "verify", "report")
BACKSTOPS = {"panel_attempt_timeout": 60, "round_timeout": 120, "shadow_mode": False, "panel_retries": 0}
BUDGET = 0.15  # 0.1s stage default + 0.05s grace (the `tiny_budgets` fixture)


@pytest.fixture(autouse=True)
def tiny_budgets(monkeypatch):
    monkeypatch.setattr(dispatch, "STAGE_TIMEOUT_GRACE_S", 0.05)
    monkeypatch.setattr(dispatch, "_STAGE_DEFAULT_BUDGET_S", {s: 0.1 for s in dispatch.PANEL_STAGES})


def events(d, name):
    return [e for e in d.telemetry.read_all() if e.get("event") == name]


def start(step):
    return {"phase": "start", "step_id": step, "subagent": "reviewer"}


def end(step, output):
    return {"phase": "end", "step_id": step, "subagent": "reviewer", "output": output}


def is_continuation(seed_outputs) -> bool:
    return bool(seed_outputs) and any(str(s).startswith("find_") for s in seed_outputs)


def panel(*, lanes=FINDERS, hung=("find_crossfile",), tail_hang=None, tail_failed=None):
    """A host-shaped runner: it starts every finder lane, finishes all but `hung` (reporting
    each output on its `end` event), then stops answering. A seeded continuation walks the
    tail — hanging at `tail_hang`, or failing `tail_failed` — and delivers REPORT."""
    calls: list[dict | None] = []

    async def runner(name, inputs, on_step=None, *, seed_outputs=None):
        calls.append(dict(seed_outputs) if seed_outputs is not None else None)
        if not is_continuation(seed_outputs):
            for lane in lanes:
                on_step(start(lane))
            for lane in lanes:
                if lane not in hung:
                    on_step(end(lane, FINDER_OUT))
            await asyncio.Event().wait()  # the hung lane's dependency stopped answering
        for step in TAIL:
            on_step(start(step))
            if step == tail_hang:
                await asyncio.Event().wait()
            on_step(end(step, REPORT if step == "report" else "ok"))
        if tail_failed:
            return {"output": "", "steps": dict(seed_outputs), "failed": [tail_failed]}
        return {"output": REPORT, "steps": {"report": REPORT}, "failed": []}

    runner.calls = calls
    return runner


def body_of(gh):
    (review,) = gh.reviews_posted
    return unquote(review.get("body", ""))


def assert_no_verdict(gh, d, outcome, stage):
    assert outcome == "error:stage-timeout"
    patches = [w for w in gh.check_writes if w["method"] == "PATCH"]
    assert patches and patches[-1]["conclusion"] == "failure"
    assert patches[-1]["output[title]"] == f"QA panel stage `{stage}` timed out — no verdict"
    assert gh.reviews_posted == []
    assert not events(d, "stage_timeout_degraded")
    (ev,) = events(d, "stage_timeout")
    assert ev["stage"] == stage


async def run(d):
    return await asyncio.wait_for(d.handle_pr_event("o/r", 1, HEAD, "opened"), timeout=5)


async def test_a_hung_finder_becomes_a_named_gap_and_the_round_posts_a_verdict(tmp_path):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    runner = panel()
    escalations: list[str] = []
    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda text, **_k: escalations.append(text))
    outcome = await run(d)

    assert outcome == "reviewed:FAIL"  # REPORT's confirmed major, posted normally
    assert not events(d, "stage_timeout") and escalations == []

    # The continuation was seeded with every lane that answered, verbatim, and a Gap for the
    # lane that did not — so the runner dispatched only the tail.
    first, continuation = runner.calls
    assert first is None
    assert {s: continuation[s] for s in FINDERS if s != "find_crossfile"} == {
        s: FINDER_OUT for s in FINDERS if s != "find_crossfile"
    }
    assert continuation["find_crossfile"].startswith("Gap: step find_crossfile exceeded its 0.15s time budget")
    assert continuation["find_crossfile"].rstrip().endswith("```json\n[]\n```")

    # The review lists the Gap: stage, lane, budget and the suspected dependency.
    body = body_of(gh)
    assert "`find_crossfile` (stage `finders` timed out after 0.15s" in body
    assert "suspected dependency: model gateway" in body
    assert "Coverage incomplete" in body

    (ev,) = events(d, "stage_timeout_degraded")
    assert ev["repo"] == "o/r" and ev["pr"] == 1 and ev["sha"] == HEAD
    assert ev["stage"] == "finders" and ev["lanes"] == ["find_crossfile"]
    assert ev["timeout_s"] == pytest.approx(BUDGET)
    (reviewed,) = events(d, "reviewed")
    assert "find_crossfile" in (reviewed.get("degraded") or [])


async def test_the_structural_recipe_carries_the_finished_lanes_through_finding_accounting(tmp_path):
    gh = RoutedGH(pr_facts=facts(changed_files=6, additions=150), reviews=[])
    runner = panel(lanes=LANES, hung=("find_crossfile", "find_structural"))
    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    outcome = await run(d)

    assert outcome.startswith("reviewed:")
    assert not events(d, "stage_timeout")
    (ev,) = events(d, "stage_timeout_degraded")
    assert ev["lanes"] == ["find_crossfile", "find_structural"]
    continuation = runner.calls[-1]
    assert set(LANES) <= set(continuation)  # every lane seeded: no finder is dispatched again
    body = body_of(gh)
    assert "`find_crossfile` (stage `finders` timed out after 0.15s" in body
    assert "`find_structural` (stage `finders` timed out after 0.15s" in body


async def test_no_finder_finished_ends_the_round_with_no_verdict(tmp_path):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    runner = panel(hung=FINDERS)
    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    assert_no_verdict(gh, d, await run(d), "finders")
    assert runner.calls == [None]  # nothing to carry on: no continuation ran


@pytest.mark.parametrize("stage", ["synthesize", "verify"])
async def test_a_hung_tail_stage_never_yields_a_verdict(tmp_path, stage):
    # Every finder finished; the tail stage then hangs on the panel run itself (#209).
    gh = RoutedGH(pr_facts=facts(), reviews=[])

    async def runner(name, inputs, on_step=None, *, seed_outputs=None):
        for lane in FINDERS:
            on_step(start(lane))
            on_step(end(lane, FINDER_OUT))
        for step in TAIL:
            on_step(start(step))
            if step == stage:
                await asyncio.Event().wait()
        return {"output": REPORT, "failed": []}

    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    assert_no_verdict(gh, d, await run(d), stage)


@pytest.mark.parametrize("stage", ["synthesize", "verify"])
async def test_a_continuation_whose_tail_hangs_never_yields_a_verdict(tmp_path, stage):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    runner = panel(tail_hang=stage)
    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    # The continuation is watched by the same watchdog, and it names the tail stage it cut.
    assert_no_verdict(gh, d, await run(d), stage)
    assert len(runner.calls) == 2


async def test_a_runner_without_seed_outputs_falls_back_to_no_verdict(tmp_path):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    seeded = panel()

    async def runner(name, inputs, on_step=None):
        return await seeded(name, inputs, on_step=on_step)

    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    assert_no_verdict(gh, d, await run(d), "finders")
    assert seeded.calls == [None]


async def test_a_failed_continuation_falls_back_to_the_finders_timeout(tmp_path):
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    runner = panel(tail_failed="synthesize")
    d = make(tmp_path, cfg=BACKSTOPS, gh=gh, runner=runner, inbox=lambda *_a, **_k: None)
    assert_no_verdict(gh, d, await run(d), "finders")
    assert len(runner.calls) == 2


async def test_a_continuation_past_the_attempt_deadline_falls_back(tmp_path, monkeypatch):
    # The continuation runs inside what is left of the attempt's budget: here 0.4s, so a
    # tail that takes 1s is cut by the attempt bound, not left to run on (the tail stages'
    # own budget is set past it, so the bound that fires is the attempt's).
    monkeypatch.setattr(
        dispatch, "_STAGE_DEFAULT_BUDGET_S", {"finders": 0.1, "synthesize": 5, "verify": 5, "report": 5}
    )
    gh = RoutedGH(pr_facts=facts(), reviews=[])
    calls: list = []

    async def runner(name, inputs, on_step=None, *, seed_outputs=None):
        calls.append(seed_outputs)
        if not is_continuation(seed_outputs):
            for lane in FINDERS:
                on_step(start(lane))
            on_step(end("find_correctness", FINDER_OUT))
            await asyncio.Event().wait()
        await asyncio.sleep(1)  # no step reported: only the attempt deadline can end it
        return {"output": REPORT, "failed": []}

    d = make(
        tmp_path, cfg={**BACKSTOPS, "panel_attempt_timeout": 0.4}, gh=gh, runner=runner, inbox=lambda *_a, **_k: None
    )
    assert d.panel_attempt_timeout_s == pytest.approx(0.4)
    assert_no_verdict(gh, d, await run(d), "finders")
    assert len(calls) == 2


async def test_a_host_end_event_records_the_lane_output_and_a_start_only_the_lane(tmp_path):
    d = make(tmp_path)
    watch = dispatch._RoundWatch("o/r", 1, HEAD)
    d._watch_step(watch, start("find_correctness"))
    d._watch_step(watch, end("find_correctness", "out mentions verify and synthesize"))
    d._watch_step(watch, "find_crossfile")  # an older host: the bare step name, a start
    assert watch.started == {"find_correctness", "find_crossfile"}
    assert watch.finished == {"find_correctness": "out mentions verify and synthesize"}
    # The phase is read from the event's step id, never from the output text it carries.
    assert watch.stage == "finders"
    watch.reset_stage()
    assert watch.started == set() and watch.finished == {}
