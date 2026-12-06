"""The review dispatcher — webhook/sweep to posted verdict, deterministically (ADR 0078 C).

The model reviews; everything around the review is code:

  gate (allowlist, BEFORE any GitHub call) → chokepoint (typed drops) → facts
  (PR JSON + full file list + prior reviews, all server-side) → structural
  trigger → recipe run (STATE.workflow_run) → fail-closed exhaustion check →
  pure verdict mapping → post (shadow: always COMMENT) → telemetry.

Identity: the dispatcher never reviews the token's own PRs (self-approval loops).
Prior-review recall reads our marker line out of the PR's posted reviews (GitHub is
the store, ADR 0078 D5); the recalled findings JSON becomes the recipe's
`prior_findings` input (delta re-review).

Fail-closed exhaustion (D3): after the retry is spent, a run posts nothing and escalates
to the operator inbox when a CRITICAL step (synthesize/verify/report) failed, any
non-finder step failed, or EVERY finder failed — a partial panel with no delivering finder
must never produce a verdict. A single finder lane that still fails after the retry while
the other lanes deliver is the one exception (#357): it is carried as a coverage Gap (like
an overran lane, #176) — the round posts a WARN-capped, complete=false verdict, not an
exhausted round.

Blocking verdicts (formal mode) go out only against terminal CI — the same #863
policy the github-plugin tools enforce against the MODEL, enforced here in code for
the deterministic path.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy as _copy
import functools
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from collections import deque
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

from . import absence_search as _absence
from . import epic as _epic
from . import finding_accounting as _accounting
from . import incremental as _inc
from . import repo_search as _repo_search
from . import review_rules as _review_rules
from .absence_search import AbsenceSearcher, render_absence_search_footnote
from .approve import (
    HOLD_ALREADY_PROMOTED,
    HOLD_NO_CLEAR_VERDICT,
    HOLD_NOT_OWNER,
    HOLD_ROUND_IN_FLIGHT,
    HOLD_THREADS_UNRESOLVED,
    HOLD_UNVERIFIED,
    PROMOTE,
    Observations,
    promotion_decision,
)
from .checks import (
    CHECK_NAME,
    COMPLETED,
    FAILURE,
    IN_PROGRESS,
    NEUTRAL,
    SUCCESS,
    CheckRun,
    check_for,
    closed_run,
    queued_run,
    reviewing_run,
)
from .chokepoint import DISPATCH_ACTIONS, DROP_IN_FLIGHT, Chokepoint
from .evidence_guard import (
    MANIFESTS,
    apply_evidence_guard,
    needs_dependencies,
    parse_dependencies,
    render_evidence_footnote,
)
from .gh_cli import bad_repo, gh_json_rows, run_gh
from .grounding import (
    UNREADABLE,
    apply_grounding,
    correct_line_numbers,
    diff_truncation,
    ground_absence_claims,
    ground_finding,
    is_absence_claim,
    mentioned_paths,
    render_absence_footnote,
    render_grounding_footnote,
    render_unreadable_footnote,
    resolve_cited_paths,
)
from .pr_description import render as render_pr_description
from .protopatch import (
    STRUCTURAL_GAP_MARKERS,
    is_partial_output,
    outage_reason,
    set_bound_repo,
    set_structural_scope,
    structural_outage,
)
from .refutations import _norm_path as _norm_ref_path
from .refutations import (
    refuted_before_marks,
    remembered_for,
    render_refuted_before,
    render_refuted_before_note,
    settle_refuted_before,
    structural_refutations_in_change,
)
from .rounds import (
    DEFAULT_CONVERGENCE_ROUNDS,
    MAX_PRIOR_RECHECK,
    RECHECK_CONFIRMED_NOTE,
    VERIFY_RETRY_DUE,
    VERIFY_RETRY_EXHAUSTED,
    align_recheck,
    carried_debt,
    converge,
    credited_minors,
    delta_ranges,
    diff_identity,
    disposition_display,
    disposition_record,
    disputed_anchors,
    encode_disposition_record,
    in_delta,
    last_substantive_round,
    ledger_debt,
    matches_group,
    needs_recheck,
    normalize_relisted_priors,
    panel_rounds,
    parse_dispositions,
    prior_ledger,
    recheck_clears,
    recheck_payload,
    relisted_blocking_priors,
    render_credited_minors,
    render_debt_verdict_note,
    render_deferred_note,
    render_degraded_note,
    render_evidence_gone_note,
    render_held_note,
    render_incomplete_note,
    render_notes_section,
    render_prior_requests,
    render_promotion_findings,
    render_recheck_cleared_note,
    render_unaccounted_note,
    resolve_relisting,
    round_cap_reached,
    row_names,
    same_prior,
    settle_fixed_priors,
    spent_rounds,
    superseded_fails,
    supersedes,
    undispositioned,
    unexplained_clearance,
    verdict_with_debt,
    verify_retry_state,
)
from .runner_contract import context_note, validate_result
from .selection import DEFAULT_MAX_PATCH_CHARS, ChangedFile, select_files, selected_paths
from .telemetry import REAFFIRM_DIFF, REAFFIRM_HEAD, REAFFIRM_MISS, REAFFIRM_RECORDED, VERIFY_CONTRADICTED, Telemetry
from .trigger import structural_trigger
from .verdicts import (
    FAIL,
    FINDER_STEP_PREFIX,
    IN_DIFF_SCOPE,
    PASS,
    PRE_EXISTING_SCOPE,
    STRUCTURAL_SOURCE,
    WARN,
    _norm_path,
    base_reproduction_precondition,
    confine_findings,
    coverage_gaps,
    coverage_verdict,
    demote_stale_findings,
    extract_brief,
    finder_completed,
    format_stage_causes,
    is_pre_existing,
    lane_repo_violation,
    map_base_line_to_head,
    mark_nearby,
    mentions_any,
    merge_carried_findings,
    merge_lost_findings,
    nearby_structural,
    overrun_lanes,
    parse_hunks,
    parse_reviewed_files,
    parse_verdict_marker,
    pre_existing_dedup_key,
    render_nearby_footnote,
    render_pre_existing_section,
    render_verdict_body,
    report_hard_stopped,
    restate_findings,
    selection_record,
    stage_causes,
    structural_relay_ok,
    undelivered_stages,
    unreviewed_selected,
    verdict_for,
    verification_ran,
    verifier_contradicts_synthesis,
    verifier_ignored_synthesis,
    verify_delivered,
)

log = logging.getLogger("protoagent.plugins.pr_reviewer")

DROP_SELF_AUTHORED = "self-authored"
DROP_PR_NOT_ELIGIBLE = "pr-not-eligible"  # closed, draft, LOCKED, or facts unreadable
DROP_NO_RUNNER = "no-workflow-runner"
DROP_PAUSED = "paused-by-operator"  # `@vera pause` (issue #28)
DROP_REVIEWS_UNREADABLE = "reviews-unreadable"  # blind on our own history (issue #71)
DROP_VIEWER_UNKNOWN = "viewer-unknown"  # blind on our own IDENTITY — can't rule out self-review
DROP_POST_REFUSED = "post-refused"  # GitHub keeps rejecting this verdict post (issue #78)
DROP_ROUND_TIMEOUT = "round-timeout"  # a round outlived round_timeout_s and was cancelled
DROP_SUPERSEDED = "superseded"  # the PR moved past this round's head mid-panel; cancelled (#245)
DROP_EXHAUSTION_BACKOFF = "exhaustion-backoff"  # this head exhausted recently; backfill waits (#297)
# The PR merged / was closed while the round ran (#261): nothing is posted, and there is no head
# to hand the slot to. `drop:superseded-merged` / `drop:superseded-closed`.
DROP_SUPERSEDED_MERGED = "superseded-merged"
DROP_SUPERSEDED_CLOSED = "superseded-closed"
# Consecutive superseded-round handoffs one slot will make before leaving the rest to the
# sweep's backfill (#245) — a bound on a pathological push storm, not a normal limit.
MAX_SUPERSEDE_HANDOFFS = 5
# Phases whose step is worth a head read before it runs (#245): the expensive tail, after
# which nothing a newer head needs can come out of this round.
_SUPERSEDE_CHECK_PHASES = ("synthesize", "verify")

# Our own reviews could not be read this pass (issue #71). Distinct from every other
# hold because it says nothing about the PR — only that we are blind — and blind is
# precisely when acting is most expensive. Emitted rather than folded into a
# neighbouring hold so a degradation is VISIBLE in telemetry: the 2026-08-17 loop ran
# 2.5h without a single log line naming the read failure that caused it.
HOLD_REVIEWS_UNREADABLE = "hold:reviews-unreadable"
HOLD_MERGE_HOLD = "hold:merge-hold"
MERGE_HOLD_LABEL = "merge-hold"


def merge_held(facts: dict) -> bool:
    """Whether the PR carries the operator's merge hold label."""
    return any(str(label).strip().lower() == MERGE_HOLD_LABEL for label in facts.get("labels") or [])


# Head-branch prefixes of release PRs (issue #396). protoAgent's Prepare Release opens
# them from `prepare-release/vX.Y.Z`, and its release procedure merges them BY HAND,
# pinned to the reviewed head and tagged — so approve-on-green may approve one but never
# arms auto-merge on it, whatever opted the repo or PR in.
RELEASE_BRANCH_PREFIXES = ("prepare-release/",)
AUTO_MERGE_SKIP_RELEASE_BRANCH = "release-branch"


def release_branch(facts: dict) -> bool:
    """Whether the PR's head branch is a release branch (RELEASE_BRANCH_PREFIXES).
    A missing or empty `head_ref` is not one."""
    head_ref = str(facts.get("head_ref") or "")
    return bool(head_ref) and head_ref.startswith(RELEASE_BRANCH_PREFIXES)


# Posting a verdict is the LAST step of the most expensive thing this plugin does, and
# it used to be the only step with no retry — a transient refusal discarded the whole
# panel run (issue #72). Bounded, because #6: a refusal GitHub means must not re-attempt
# forever. Backoff is per-retry; the tuple's last value repeats if attempts ever grow.
POST_MAX_ATTEMPTS = 3
POST_RETRY_BACKOFF_S = (2, 8)

# Consecutive NON-transient post refusals on one repo#pr@head before the panel stops
# being spent on it (issue #78). Retry (above) handles a GitHub blip; this handles a
# GitHub *decision* — a locked conversation, a body it will not accept — where the
# review runs in full, is refused, is discarded, and the sweep backfills it again on
# the next tick, forever. Transient failures deliberately do NOT count: a degradation
# must not latch a PR out of review. A new head is a new key, so a real fix re-enters,
# and it is in-memory, so a restart grants one more look.
POST_MAX_FAILURES = 2

# gh exit codes / stderr shapes worth a second attempt. 5xx and the secondary
# rate-limit texts are the ones observed in production; a 4xx other than 429 is GitHub
# rejecting the REQUEST, and retrying an unchanged request cannot fix it.
_TRANSIENT_GH_TEXT = (
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "no server is currently available",
    "secondary rate limit",
    "api rate limit exceeded",
    "was submitted too quickly",
    "timed out",
    "connection reset",
    "eof occurred",
    # A response body that got cut short mid-transfer (connection dropped, proxy
    # hiccup) fails `gh`'s own JSON decode before we ever see a status line — the
    # same transient-network family as "connection reset", just caught one layer
    # up. Without this, `transient_gh_failure` classified it as a hard refusal and
    # `_post_review_with_retry` gave up on attempt 1 (issue #72's failure class
    # recurring under a different error shape): 4 verdict-lost events in one day,
    # one of which (ebay-plugin#3) merged with zero visible reviews because that
    # repo also lacked a required-review gate.
    "unexpected end of json input",
)

# The four LLM review-finder steps in `code-review-structural.yaml` — everything
# except the non-LLM structural relay, which has its own completeness check
# (`structural_relay_ok`) since its contract (call a tool once, relay verbatim) is
# narrower than "review the code and report."
LLM_FINDER_STEPS = ("find_correctness", "find_removed_behavior", "find_crossfile", "find_conventions")

# The non-finder panel steps (issue #209). A finder the engine times out degrades to a
# one-lane Gap and the panel reviews with one fewer angle — fine. These three MUST NOT
# degrade that way: an empty `synthesize`/`report` posts a clean-looking PASS and an empty
# `verify` an unverified verdict — the exact silent outcomes their step timeouts exist to
# prevent. When the engine times one out and hands it back as an empty `degraded` step, the
# dispatcher promotes it to a FAILED step so the round is retried and, if it recurs,
# concludes with NO verdict (D3 exhaustion) — the same visible end as an attempt timeout.
CRITICAL_PANEL_STEPS = ("synthesize", "verify", "report")

# Hard ceilings on the review's timeouts (issue #209). A saturated gateway held a panel's
# in-flight slot for ~90 min because nothing bounded the config overlay: Vera's overlay set
# finder 2100s / attempt 2400s, so one round could run (panel_retries+1)×2400+600 = 5400s,
# and both the finder budget and the attempt budget were otherwise unbounded. A configured
# value (config overlay OR env) above its ceiling is CLAMPED to it with a `log.warning`
# naming the key — never silently. `MAX_ROUND_TIMEOUT_S` is derived from the attempt ceiling
# ((1 retry + 1) attempts + 600) so the two can never drift apart.
#
# The attempt ceiling is 3000s = a 2100s finder + the three tail steps at their 300s default
# (synthesize, verify, report — 900s worst case). The first cut, 1800s, sat BELOW a
# deployment's legitimate finder budget: on large Rust/protoAgent diffs a healthy round is
# 1200–2300s (Vera, 2026-09: p90 1167s, max 2262s, all complete), so the clamp turned
# finders that finish into finders cut mid-work — the failure `finder_timeout_s` exists to
# avoid. The SHIPPED default stays 1800s; only the ceiling an operator may raise it to moves.
#
# Raised 3000 → 4200s (2026-10-19) so a 32-feature structural pass fits: protoPatch's feature cap
# went 16 → 32 on Vera, and at 4 concurrent jobs her protoAgent passes take ~353s per feature slot
# at p90 (86 passes), so 8 slots ≈ 2824s. A 3000s time_budget_s + 150s for the relay = a 3150s
# finder, + 900s of tail steps = a 4050s attempt. 4200 leaves 150s of headroom over that and
# still bounds a round: (1 + 1) × 4200 + 600 = 9000s.
MAX_PANEL_ATTEMPT_TIMEOUT_S = 4200  # one attempt = one runner(recipe, inputs) call
MAX_STEP_TIMEOUT_S = 900  # any single synthesize/verify/report step
MAX_ROUND_TIMEOUT_S = 2 * MAX_PANEL_ATTEMPT_TIMEOUT_S + 600  # a whole round: (1 + 1) attempts + 600

# The dispatcher-side per-stage bound (issue #397). The step budgets above are enforced
# INSIDE the runner, so a runner (or the model gateway behind it) that stops answering never
# honours them, and a hung round used to run to `round_timeout_s` (9000s on mythxengine #1165,
# #1298) with nothing saying which stage stalled. The dispatcher now times the stage the host
# last reported via `on_step` itself: past the stage's step budget + STAGE_TIMEOUT_GRACE_S
# (room for the engine's own cut-off to land first) the ATTEMPT is cancelled, retried, and on
# the last attempt concluded as "stage <X> timed out". A budget of 0 means the recipe's default
# (finders 900s, the tail steps 300s — workflows/code-review-structural.yaml). The attempt
# and round bounds stay as backstops for a host that never calls `on_step`.
STAGE_TIMEOUT_GRACE_S = 120
PANEL_STAGES = ("finders", "synthesize", "verify", "report")
_STAGE_DEFAULT_BUDGET_S = {"finders": 900, "synthesize": 300, "verify": 300, "report": 300}
_STAGE_BUDGET_FALLBACK_S = 300  # a stage with no recipe default of its own

# Recipes whose finder prompts REQUIRE the `FINDER_STATUS` line (`finder_completed`). The
# small-diff `code-review` recipe lives in protoAgent and asks for no such line, so its
# finders are judged by what they delivered alone — reading a line nobody asked for as
# missing marked every small-diff review incomplete.
STATUS_LINE_RECIPES = frozenset({"code-review-structural"})

# Compare calls one round may spend re-proving carried findings against the heads they
# were raised at (`_since_ranges`). Carried findings of one PR share a handful of heads.
SINCE_RANGES_LIMIT = 4

# The review panel's default per-review diff char budget (issue #209). The workflow engine
# trims the base↔head diff to this before the finders read it; a 309 KB diff over this budget
# dropped the alphabetically-late `tests/` files, and their absence was then asserted as a
# blocking "no test file" major. Used only to DETECT that the panel's diff was truncated so an
# ungroundable absence claim never gates — the truncation itself lives in the engine.
DIFF_CHAR_BUDGET = 200_000


def ineligible_reason(facts: dict | None) -> str | None:
    """Why this PR cannot be reviewed, or None if it can.

    Conditions, in order: `facts-unreadable`, `not-open`, `archived`, `draft`,
    `locked`. They used to collapse into one opaque `pr-not-eligible`, and one of
    them (`locked`) skipped silently in the sweep with no telemetry at all — so
    "ignored because the conversation is locked" was indistinguishable from "never
    seen". That is the same invisibility that let a duplicate-review loop run 2.5h
    and a 422 loop run all evening: the system knew, and never said.

    `archived` (issue #366): an archived repo is read-only, so GitHub refuses every
    write with `422 Repository was archived so is read-only` — the panel would run in
    full, post nothing, and the PR would be reported UNREVIEWED. Never start.
    """
    if not facts:
        return "facts-unreadable"
    if facts.get("state") != "open":
        return "not-open"
    if facts.get("archived"):
        return "archived"
    if facts.get("draft"):
        return "draft"
    if facts.get("locked"):
        return "locked"  # GitHub refuses reviews here: `422 lock prevents review`
    return None


def pr_ended(facts: dict | None) -> str | None:
    """ "merged" / "closed" when READABLE PR facts say the PR is no longer open, else None.
    Unreadable facts are None: an unknown never stops a round or withholds a verdict (#261)."""
    if not facts or not facts.get("state") or facts.get("state") == "open":
        return None
    return "merged" if facts.get("merged") else "closed"


def is_own_login(author: str, viewer: str) -> bool:
    """Is `author` our own account, given our login `viewer`? Case-insensitive.

    Exactly `viewer`, and — only when `viewer` has no `[bot]` suffix — also
    `<viewer>[bot]`: a bare login may be the slug of the App whose reviews post as
    `<slug>[bot]`, and GitHub allows no App name that collides with an existing account,
    so that form can only be ours. Never the reverse: for `viewer` = `x[bot]`, a plain
    account named `x` is a different account and is not ours.
    """
    a = (author or "").strip().lower()
    v = (viewer or "").strip().lower()
    if not a or not v:
        return False
    return a == v or (not v.endswith("[bot]") and a == f"{v}[bot]")


# Severity order for the strictest-verdict-wins tie-break (issue #89): a higher rank
# is stricter, so a FAIL for a head can never be shadowed by a co-landed PASS.
_VERDICT_RANK = {PASS: 0, WARN: 1, FAIL: 2}


def coverage_only_round(round_: dict) -> bool:
    """Is this round's verdict the incomplete-coverage cap and nothing more?

    True for an INCOMPLETE round (a lane did not deliver a full pass — marker
    `complete=false`, #49) that recorded an explicit, EMPTY findings array. Its WARN is
    `coverage_verdict` capping a clean PASS (#117): a statement that the panel covered
    less, not that it found anything. A COMPLETE round for the same head answers exactly
    that question, so this round stops speaking for the head once one exists.

    Everything else is a real verdict and keeps its full #89 weight: a FAIL (whatever its
    completeness), any round with findings, and a round whose findings record is absent
    or malformed (`findings_recorded` False) — we cannot prove it raised nothing, so it
    fails closed and is never discarded.
    """
    return (
        not round_.get("complete", True)
        and round_.get("verdict") in (PASS, WARN)
        and bool(round_.get("findings_recorded"))
        and not round_.get("findings")
    )


@contextlib.asynccontextmanager
async def _review_session(key: str):
    """Give every model call made inside this block ONE gateway session id (#286).

    The protolabs gateway pins a request carrying `x-litellm-session-id` to the replica lane
    that served that session's first request, so the panel's passes (they share one large PR
    diff as a prompt prefix) stay on a lane whose prefix cache already holds it. The host
    derives the id from the LangGraph `thread_id` or, failing that, the tracing session. A
    workflow run started from a webhook has neither, so every pass went out with no id and
    could land on either lane and re-prefill the diff.

    `tracing.trace_session` sets that session contextvar even when Langfuse is off. A caller's
    own session wins (a review run inside a chat turn keeps the turn's id), and a host without
    `observability` (the test suite) runs the block unscoped: affinity is a latency
    optimisation and must never fail or delay a review.
    """
    try:
        from observability import tracing

        if tracing.current_session_id():
            scope = contextlib.nullcontext()
        else:
            scope = tracing.trace_session(key, name="pr-review", metadata={"review_session": key})
    except Exception:  # noqa: BLE001 — optimisation only
        scope = contextlib.nullcontext()
    if hasattr(scope, "__aenter__"):
        async with scope:
            yield
    else:
        with scope:
            yield


# The module the host loads github-plugin under (`graph/plugins/loader.py::_plugin_module_name`).
_GITHUB_PLUGIN_GH_ISSUE = "protoagent_plugin_github.gh_issue"


# Review-session keys whose passes ran inside github-plugin's round scope. Set only once the scope
# was actually ENTERED, so the lane guard never trusts a scope that failed (#370 review).
_GITHUB_SCOPED: dict[str, None] = {}


def _review_key(repo: str, pr, head: str) -> str:
    return f"pr-review:{repo}#{pr}@{head}"


def _github_round_scoped(repo: str, pr, head: str) -> bool:
    """Did this round's passes run inside github-plugin's scope? Then a `github_*` call that omitted
    `repo` resolved to the round's repo, and the lane guard judges it so (#367)."""
    return _review_key(repo, pr, head) in _GITHUB_SCOPED


@contextlib.contextmanager
def _github_repo_scope(repo: str, key: str = ""):
    """Make the round's repo the default for every github-plugin tool call the round makes (#367).

    Vera reviews 170 repos with `github.default_repo: ""`, so a `github_*` call that omits `repo`
    resolved to `github.repos[0]` — protoAgent — and a finder reviewing mythxengine#966 read
    protoAgent's CHANGELOG and pyproject. github-plugin >= 0.12.0 exposes
    `scoped_default_repo(repo)`, a context-variable scope that follows the round into the
    subagents it starts; an explicit `repo` still wins, so `lane_repo_violation` still catches a
    lane that NAMES the wrong repo. Looked up at call time, never imported: an older github
    plugin (or none, in the test suite) runs the round unscoped — the guard stays the backstop.
    `key` (the review-session key) is recorded only when the scope was entered."""
    module = sys.modules.get(_GITHUB_PLUGIN_GH_ISSUE)
    factory = getattr(module, "scoped_default_repo", None) if module is not None else None
    stack = contextlib.ExitStack()
    entered = False
    if callable(factory) and repo:
        try:
            stack.enter_context(factory(repo))
            entered = True
        except Exception:  # noqa: BLE001 — a broken seam must never stop a review
            log.warning("[pr-reviewer] github repo scope unavailable; the round runs unscoped", exc_info=True)
    if entered and key:
        _remember(_GITHUB_SCOPED, key)
    with stack:
        yield


def _in_review_session(runner, repo: str, pr: int, head: str):
    """`runner`, with every call made inside one session keyed on repo + PR + head.

    All passes of one head share the key, including retries, verify re-runs and the fallback
    panel; a new push is a new head and gets a new id. Never per request or per pass: the
    gateway needs the id stable to pin a lane. `functools.wraps` keeps the signature
    visible, so `_accepts_keyword(runner, "seed_outputs" | "on_step")` still sees through it.
    """
    key = _review_key(repo, pr, head)
    # A new round starts unscoped on the record: only a scope THIS round enters marks it, so a
    # stale mark from an earlier round of the same head can never vouch for this one (#370 review).
    _GITHUB_SCOPED.pop(key, None)

    @functools.wraps(runner)
    async def scoped(*args, **kwargs):
        # The same wrapper scopes github-plugin's default repo to this round (#367): every pass
        # of the round — retries, verify re-runs, the prior re-check, the fallback panel — runs
        # through it.
        with _github_repo_scope(repo, key):
            async with _review_session(key):
                return await runner(*args, **kwargs)

    return scoped


def _accounting_runner(runner, *, invoke=None):
    """Use the host's existing seed API to place a deterministic barrier before synthesis.

    Seeded retries reuse the original inventory; only a fresh finder pass mints IDs.
    The caller checks seed_outputs support before installing this adapter.
    """
    current = None
    lane_seeds = {}
    finder_context = {}
    finder_gaps = {}

    async def physical(recipe, inputs, *, seed_source=None, **kwargs):
        if invoke is not None:
            return await invoke(runner, recipe, inputs, seed_source=seed_source, **kwargs)
        return await runner(recipe, inputs, **kwargs)

    @functools.wraps(runner)
    async def run(recipe, inputs, **kwargs):
        nonlocal current, lane_seeds, finder_context, finder_gaps
        # The dispatcher's finders-stage continuation (#400): every lane is seeded from what the
        # cut run reported, so the inventory is taken from THOSE seeds — never a stale one an
        # earlier attempt left here. Ours, like `authored`; never the host runner's.
        fresh = kwargs.pop("fresh_inventory", None)
        if recipe != "code-review-structural":
            kwargs.pop("authored", None)  # ours, for `_invoke_runner`; never the host runner's
            return await runner(recipe, inputs, **kwargs)
        seed_source = kwargs.pop("seed_source", None)
        seeds = dict(kwargs.pop("seed_outputs", {}) or {})
        first = None
        if fresh is not None and all(lane in seeds for lane in _accounting.LANES):
            binding = {
                "attempt": uuid.uuid4().hex,
                "repo": inputs.get("repo"),
                "head": inputs.get("head_sha"),
                "pr": inputs.get("pr"),
            }
            current = _accounting.inventory(seeds, binding)
            for lane in fresh:
                if lane in _accounting.LANES:
                    current["gaps"].append(f"{lane}: execution failed or degraded")
            lane_seeds = {lane: seeds[lane] for lane in _accounting.LANES}
            finder_context, finder_gaps = {}, {}
        elif not all(lane in seeds for lane in _accounting.LANES):
            binding = {
                "attempt": uuid.uuid4().hex,
                "repo": inputs.get("repo"),
                "head": inputs.get("head_sha"),
                "pr": inputs.get("pr"),
            }
            first = await physical(
                recipe, inputs, seed_outputs={s: "```json\n[]\n```" for s in _accounting.STAGES}, **kwargs
            )
            finder_context = {
                lane: {k: first.get(k) for k in ("run_id", "review_context", "tool_receipts")}
                for lane in _accounting.LANES
            }
            finder_gaps = {
                k: v for k, v in (first.get("isolation_gaps") or {}).items() if k in (*_accounting.LANES, "execution")
            }
            steps = first.get("steps") if isinstance(first.get("steps"), dict) else {}
            current = _accounting.inventory(steps, binding)
            for lane in list(first.get("degraded") or []) + list(first.get("failed") or []):
                if lane in _accounting.LANES:
                    current["gaps"].append(f"{lane}: execution failed or degraded")
            # Seed the finder outputs EXACTLY as the first run returned them (#343). The host links
            # a seeded step to its source run only when the seeded text equals what that run
            # persisted; an id-annotated copy never does, so every lane came back with an unknown
            # origin and every structural round read "Runner independence unverified". The raw ids
            # reach the synthesizer through `inputs.finding_accounting`, which carries each id with
            # its lane and its finding; nothing downstream reads them out of the lane text.
            seeds = {lane: str(steps.get(lane) or "") for lane in _accounting.LANES}
            lane_seeds = dict(seeds)
            seed_source = first
        elif current is not None and (
            any(seeds[lane] != lane_seeds.get(lane) for lane in _accounting.LANES)
            or any(
                current["binding"].get(k) != inputs.get(i)
                for k, i in (("head", "head_sha"), ("repo", "repo"), ("pr", "pr"))
            )
        ):
            current = _copy.deepcopy(current)
            current["gaps"].append("seeded rerun: stale or foreign finder inputs")
        if current is None:
            current = _accounting.inventory({}, {"head": inputs.get("head_sha"), "attempt": "unobserved"})
        payload = dict(inputs, finding_accounting=json.dumps(current, sort_keys=True))
        result = await physical(recipe, payload, seed_outputs=seeds, seed_source=seed_source, **kwargs)
        returned_steps = result.get("steps") or {}
        if any(lane in returned_steps and returned_steps[lane] != seeds[lane] for lane in _accounting.LANES):
            current["gaps"].append("runner changed seeded finder outputs")
        result = {**result, "steps": {**seeds, **returned_steps}}
        if first:
            result = {
                **result,
                "steps": {**{s: "" for s in _accounting.STAGES}, **result["steps"]},
                "failed": list(first.get("failed") or []) + list(result.get("failed") or []),
                "degraded": list(first.get("degraded") or []) + list(result.get("degraded") or []),
                "timings": {
                    **(result.get("timings") or {}),
                    **{k: v for k, v in (first.get("timings") or {}).items() if k in _accounting.LANES},
                },
                "tool_calls": {
                    **(result.get("tool_calls") or {}),
                    **{k: v for k, v in (first.get("tool_calls") or {}).items() if k in _accounting.LANES},
                },
            }
        return {
            **result,
            "isolation_gaps": {**(result.get("isolation_gaps") or {}), **finder_gaps},
            "context_adoptions": {**(result.get("context_adoptions") or {}), **finder_context},
            "finding_accounting": _copy.deepcopy(current),
        }

    run._accounting_physical_validation = invoke is not None
    return run


def _accepts_keyword(fn, name: str) -> bool:
    """Does `fn` take keyword `name`? The host runner grew `seed_outputs` in
    protoAgent#3571; an older host's (and a test fake's) does not, and calling it so
    would turn a re-run into a crash."""
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _remember(keys: dict[str, None], key: str, *, cap: int = 1024, keep: int = 512) -> None:
    """Add `key` to an insertion-ordered key set, bounded like the other per-head maps: past
    `cap` entries the oldest are dropped down to the newest `keep`."""
    keys[key] = None
    if len(keys) > cap:
        for old in list(keys)[: len(keys) - keep]:
            del keys[old]


# The annotations the post-panel checks write onto a verdict-input finding, and the flags that
# mark one of theirs. `regrade_record` copies them onto the recorded row, so the posted array says
# what the verdict read: the #259 checks, and #209's absence demotion (#265), which used to demote
# only the verdict's copy and post the row `confirmed`.
_REGRADE_FLAGS = (
    "absence_demoted",
    "absence_refuted",
    "absence_unsearched",
    "absence_searched",
    "evidence_restated",
    "semantics_unquoted",
)
_REGRADE_KEYS = ("verdict", "note", "ungrounded", *_REGRADE_FLAGS)
# A re-anchored line (#261): the record carries the evidence's real line, and the panel's own.
_LINE_KEYS = ("line", "line_original", "line_corrected")
MAX_RELATED_READS = 10  # files read per round because a finding names them in its evidence (#261)


def _scope_key(finding: dict) -> tuple[str, object, str]:
    """A finding's (file, line, normalized claim) — how a verdict-list copy finds its scope
    ruling on the recorded row when the two are not the same object (#300)."""
    return (
        _norm_path(str(finding.get("file") or "")),
        finding.get("line"),
        " ".join(str(finding.get("claim") or "").lower().split()),
    )


def regrade_record(reported: list[dict], findings: list[dict]) -> list[dict]:
    """`reported` with each row a check demoted or re-anchored in `findings` replaced by an
    annotated copy.

    The verdict list is no longer position-aligned with the record (confinement, nearby
    scoping), and its rows are copies, so they are matched by (file, claim). A demotion only
    ever moves a row TOWARDS `uncertain`: the keys copied are the demotions' own, and a finding
    with none of them leaves its recorded row's verdict untouched. A re-anchor copies only the
    line keys (#259, #261, #265)."""
    changed: dict[tuple[str, str], dict] = {}
    for f in findings:
        if any(f.get(k) for k in _REGRADE_FLAGS) or "line_original" in f:
            changed.setdefault((_norm_path(str(f.get("file") or "")), str(f.get("claim") or "")), f)
    if not changed:
        return reported
    out = []
    for row in reported:
        src = changed.get((_norm_path(str(row.get("file") or "")), str(row.get("claim") or "")))
        if src is None:
            out.append(row)
            continue
        updated = dict(row)
        keys = (_REGRADE_KEYS if any(src.get(k) for k in _REGRADE_FLAGS) else ()) + (
            _LINE_KEYS if "line_original" in src else ()
        )
        for k in keys:
            if k in src:
                updated[k] = src[k]
        out.append(updated)
    return out


def strictest_head_round(reviews: list[dict], head: str) -> dict | None:
    """The STRICTEST panel round posted for `head`, or None when the head has none.

    Two concurrent reviews can complete for the same head and land as two separate
    reviews — a FAIL and a PASS — and GitHub returns them in an arbitrary order.
    `panel_rounds` folds a head's reviews into ONE round, keeping whichever it saw
    LAST, so a PASS arriving after a co-landed FAIL would shadow it and auto-approve
    straight past the blocker (issue #89). Collapsing by STRICTEST verdict instead
    (FAIL > WARN > PASS) fails closed: the harsher verdict wins the tie regardless of
    arrival order. Findings/`complete` come from the NEWEST round bearing that verdict,
    so a promoted WARN still carries its most recent findings forward (issue #22).

    Coverage recovered: once a COMPLETE round exists for the head, a `coverage_only_round`
    (incomplete, zero findings — its WARN is the coverage cap alone) is left out of the
    tie-break. Otherwise ONE blind lane poisoned the head for good: the strictest pick
    stayed that `WARN complete=false` round however many complete PASSes followed, so
    promotion held `hold:incomplete-coverage` and the `QA panel` check sat at "Incomplete
    pass" until a new commit (qaEngineer#59 @ 13fbcaba). Order-free, like the tie-break.
    A FAIL or any round with findings still competes — incomplete or not — so this never
    promotes past a real finding. If such an incomplete round wins, its verdict and
    findings govern, but the head's coverage WAS recovered by the complete round, so the
    pick is judged complete (WARN ⇒ the threads/findings gate), not held forever — as long
    as its findings record is readable; an unreadable one still holds, fail-closed.

    Promotions (`promoted=true`) are not rounds and are excluded, same as `panel_rounds`.

    A FAIL that a later round SUPERSEDES (#234, `rounds.supersedes`) leaves the tie-break
    first: a newer complete, verified round on the same head refuted every one of its
    blocking findings with evidence, and the refutation was honoured. Racing rounds (#89)
    never name each other, so they still settle by strictest. `scripts/review_at_head.py`
    applies the same `superseded_fails`, so `Review at head` and `QA panel` agree.
    """
    rounds = [
        r
        for rev in reviews or []
        if not rev.get("promoted") and str(rev.get("head") or "") == head
        for r in panel_rounds([rev])
    ]
    if not rounds:
        return None
    gone = {id(fail) for fail, _by in superseded_fails(rounds)}
    # Never empties the list: the newest round can supersede but is never superseded.
    rounds = [r for r in rounds if id(r) not in gone]
    recovered = any(r["complete"] for r in rounds)
    if recovered:
        # Never empties the list: a complete round is not coverage-only by definition.
        rounds = [r for r in rounds if not coverage_only_round(r)]
    strictest = max(_VERDICT_RANK.get(r["verdict"], -1) for r in rounds)
    pick = next(r for r in reversed(rounds) if _VERDICT_RANK.get(r["verdict"], -1) == strictest)
    # Only a pick whose findings we can READ is judged complete: its findings then govern
    # through the threads gate and carry forward on promotion. One with an absent or
    # malformed record stays incomplete (holds) — promoting it would carry nothing forward
    # while it may hold a real finding.
    if recovered and not pick["complete"] and pick.get("findings_recorded"):
        pick = {**pick, "complete": True}
    # Verification recovered (#170): one round whose verifier flaked (`verified=false`,
    # #167) outranked every VERIFIED round that followed at the same head — WARN > PASS —
    # so the head held `hold:unverified` until a new commit; the documented remedy, a
    # re-summon, could never clear it (mythxengine-sdk#384). Only a verified round that
    # came AFTER the pick lifts the hold: that round was handed the pick's findings as
    # open prior requests and re-raised or dispositioned them, so the head's claims were
    # checked. An earlier verified round never saw them and proves nothing — so this is
    # NOT order-free like the coverage rule; it reads GitHub's monotonic review ids. The
    # pick's verdict and findings still govern; only the hold lifts — and only for a pick
    # whose findings record is readable, fail-closed like coverage.
    if (
        not pick.get("verified", True)
        and pick.get("findings_recorded")
        and any(r.get("verified", True) and r.get("id", 0) > pick.get("id", 0) for r in rounds)
    ):
        pick = {**pick, "verified": True}
    return pick


def _with_api_detail(err: str, out: str) -> str:
    """Fold GitHub's own error text (on stdout) into `gh`'s terse stderr line.

    A failed `gh api` prints its status to stderr and the API's JSON body to stdout.
    The body is where the reason lives — `{"message": "...", "errors": [...]}` — so a
    log built from stderr alone says "Unprocessable Entity (HTTP 422)" and nothing an
    operator can act on. Best-effort: a non-JSON body is appended verbatim, truncated.
    """
    text = (out or "").strip()
    if not text:
        return err
    detail = ""
    try:
        payload = json.loads(text)
    except ValueError:
        detail = text[:200]
    else:
        if isinstance(payload, dict):
            parts = [str(payload.get("message") or "").strip()]
            errors = payload.get("errors")
            if isinstance(errors, list):
                # entries are either strings or {resource, field, code} objects
                parts += [e if isinstance(e, str) else json.dumps(e) for e in errors[:3]]
            detail = " — ".join(p for p in parts if p)[:300]
    return f"{err} :: {detail}" if detail else err


def transient_gh_failure(rc: int, err: str) -> bool:
    """Is this `gh` failure worth retrying? Timeout (124) always; else by stderr shape."""
    if rc == 124:  # our own timeout kill
        return True
    if rc == 127:  # gh missing — no amount of retrying installs it
        return False
    return any(t in (err or "").lower() for t in _TRANSIENT_GH_TEXT)


HOLD_PROMOTE_BACKOFF = "hold:promote-backoff"
# Consecutive APPROVE failures on one repo#pr@head before the sweep stops retrying
# (issue #6): a promotion GitHub keeps refusing (422, persistent 5xx) otherwise
# re-attempts every tick forever. A NEW head is a new key, so a real fix always
# re-enters; in-memory, so a restart retries once more — fail-open by one attempt,
# same posture as the chokepoint.
PROMOTE_MAX_FAILURES = 3

# Re-gate (issue #16): _post_verdict decides COMMENT-vs-REQUEST_CHANGES once, at
# review time, and a FAIL that landed while CI was still pending stays non-blocking
# for that head forever — the sweep only ever promoted, it never re-gated. These are
# the typed outcomes of the sweep's second look. Same backoff posture as promotion.
REGATE = "regate"
HOLD_REGATE_SHADOW = "hold:regate-shadow"
HOLD_REGATE_DISABLED = "hold:regate-disabled"
HOLD_REGATE_NO_FAIL = "hold:regate-no-current-fail"
HOLD_REGATE_ALREADY = "hold:regate-already-blocking"
HOLD_REGATE_CHECKS_UNKNOWN = "hold:regate-checks-unknown"
HOLD_REGATE_CHECKS_PENDING = "hold:regate-checks-pending"
HOLD_REGATE_BACKOFF = "hold:regate-backoff"
REGATE_MAX_FAILURES = 3

# Backfill (issue #17): a PR with no verdict for its current head is unreviewable by
# the promotion path forever — it holds `no-clear-verdict` on every tick. Dispatch
# actions only fire for LIVE events, so anything opened before the reviewer existed
# (or while it was down, or that exhausted its panel) never gets a first review.
BACKFILL_ACTION = "sweep-backfill"
# `reconcile_pr` outcomes for a backfill the sweep did not wait for (`_detach_backfill`).
BACKFILL_STARTED = "backfill:started"
BACKFILL_DEFERRED = "backfill:deferred"  # the per-pass cap of outstanding backfills is full
# The automatic re-run of a head held at `hold:unverified` (#220) — `_retry_unverified`.
VERIFY_RETRY_ACTION = "verify-retry"
VERIFY_RETRY_STARTED = "verify-retry:started"
VERIFY_RETRY_RAN = "verify-retry:ran"
VERIFY_RETRY_GAVE_UP = "verify-retry:exhausted"
# Re-publishing the gate the moment a round ends (issue #268). Before, a PASS only reached
# the `QA panel` check on the next sweep pass for that PR — ~9 min on homelab-iac#292 —
# while a FAIL wrote it inline. The refresh waits for the round's slots to free (a gate
# evaluated while its own round still counts as in flight just reports
# `hold:round-in-flight`), but never longer than this: past it, a NEWER round holds the PR
# and will refresh the gate itself, and the sweep stays the backstop either way.
GATE_REFRESH_WAIT_S = 30.0
GATE_REFRESH_POLL_S = 0.25

# How long an enumerated GitHub App installation scope is reused before re-reading it.
# The sweep ticks every ~3 min and installation membership changes rarely, so this
# keeps the extra call to roughly one per TTL while a newly-installed repo still comes
# under review within a few minutes.
INSTALLATION_REPOS_TTL_S = 600

# Marks our "the panel could not finish" comments (#61) so they can be deduplicated when
# posted AND found again when a later verdict makes them false. Shared by both sides on
# purpose: two copies of this string is how a notice gets posted but never cleared.
EXHAUSTION_MARKER = "protoagent-qa-exhausted"

_NON_TERMINAL = {"queued", "in_progress", "waiting", "requested", "pending"}
_GREEN = {"success", "neutral", "skipped"}

# The dispatch-path check run (#95), keyed to the reviewed head. Distinct from checks.py's
# `QA panel` (the promotion gate): that one reports whether a head is CLEARED for merge and
# only writes where this agent owns promotion, so a shadow deployment publishes nothing and
# an EXHAUSTED panel — no verdict — leaves it sitting `in_progress`, indistinguishable from
# a head still under review. `protoReview` is different in kind: opened for every panel that
# proceeds past the drop/skip gates, and concluded by the SAME review that opened it, so it
# never dangles and is safe to require even in shadow mode. Its whole job is the closure an
# advisory review could not give — an exhausted panel leaves a red X, not the silence that
# let 12 PRs merge unreviewed. The name is the required-status context branch protection
# pins, so it is a constant, not config (renaming it silently unrequires the gate).
REVIEW_CHECK_NAME = "protoReview"

# Both of our own check runs sit `in_progress` while the panel runs; neither is a check we
# WAIT on (see `_checks_state`), or the gate deadlocks on itself.
OUR_CHECK_NAMES = frozenset({CHECK_NAME, REVIEW_CHECK_NAME})


def _env_repos() -> list[str]:
    """Managed allowlist from PR_REVIEWER_REPOS — comma/space/newline separated."""
    return [r for r in re.split(r"[,\s]+", os.environ.get("PR_REVIEWER_REPOS", "").strip()) if r]


def _repo_set(value) -> set[str]:
    """Case-folded `owner/name` entries from a YAML list or a comma/whitespace-separated
    string (the separators `PR_REVIEWER_REPOS` accepts), so matching is case-insensitive
    and the cfg list, a cfg comma string and the env variable all parse to the same set."""
    parts = value if isinstance(value, (list, tuple, set)) else [value]
    return {token.lower() for part in parts for token in re.split(r"[,\s]+", str(part or "").strip()) if token}


def _age_s(stamp) -> float | None:
    """Seconds since an ISO-8601 GitHub timestamp, or None when it is absent or unreadable."""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime

        return time.time() - datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _env_bool(name: str, default: bool) -> bool:
    """A tri-state env flag: unset → default; else truthy iff 1/true/yes/on."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    """An int env knob; unreadable/negative → default (never raises at boot)."""
    try:
        value = int(str(os.environ.get(name, "")).strip())
    except ValueError:
        return default
    return value if value >= 0 else default


# The panel a task is running under, so `Dispatcher.report_phase` can update the RIGHT
# `PanelQueue` running entry from deep inside `_review` without threading a handle through
# every call. `PanelQueue.slot` sets it on acquire and resets it on release; each panel
# runs in its own task, so the copied context keeps concurrent panels from crossing wires.
# Off the PanelQueue path (a plain semaphore or nullcontext) it stays None and every
# phase report is a no-op.
_CURRENT_PANEL: contextvars.ContextVar = contextvars.ContextVar("pr_reviewer_current_panel", default=None)

# The retry tally of the round a task is running under (issue #209). `_bounded_review` sets it
# when a round starts; the gateway-retry log handler reads it to attribute a model/SDK retry to
# the round in flight, and `Dispatcher._round_retries` reads it for the telemetry field. asyncio
# tasks copy the context, so a finder subagent the runner spawns shares this SAME counter object
# by reference and its retries land on the round that spawned it. Unset (a retry logged outside
# any round) ⇒ the retry only joins the process-wide window, never a round.
_CURRENT_ROUND_RETRIES: contextvars.ContextVar = contextvars.ContextVar(
    "pr_reviewer_current_round_retries", default=None
)

# The panel phases the /queue endpoint reports, in run order. `posting` is the dispatcher's
# own step (it posts the verdict after the runner returns); the rest name recipe steps.
PANEL_PHASES = ("finders", "structural", "verify", "synthesize", "posting")


def _phase_for_step(step: str) -> str:
    """A recipe step name → the coarse phase the operator sees. Unknown steps read as
    `finders` (the panel's opening, and the safe default for a step we can't place)."""
    s = str(step or "").lower()
    if "structural" in s:
        return "structural"
    if "verify" in s:
        return "verify"
    if "synth" in s:
        return "synthesize"
    if "report" in s or "post" in s:
        return "posting"
    if s.startswith("find") or "finder" in s:
        return "finders"
    return "finders"


def _stage_for_phase(phase: str) -> str:
    """A coarse phase (`_phase_for_step`) → the timed panel stage (#397). The structural
    seat runs inside the finders stage, and the report step shows as `posting`."""
    if phase == "structural":
        return "finders"
    if phase == "posting":
        return "report"
    return phase if phase in PANEL_STAGES else "finders"


def _step_event(step, kwargs: dict) -> tuple[str, str, str | None]:
    """One `on_step` call → (step id, event phase, output). protoAgent's workflows plugin
    calls `on_step({"phase": "start" | "end", "step_id", "subagent"[, "output"]})`; an older
    host (and the test fakes) pass the bare step name, optionally with `phase=`/`output=`
    keywords. The output is only returned for an `end` event that carries text (#400)."""
    if isinstance(step, dict):
        sid = str(step.get("step_id") or step.get("step") or "")
        phase, output = str(step.get("phase") or ""), step.get("output")
    else:
        sid = str(step or "")
        phase, output = str(kwargs.get("phase") or ""), kwargs.get("output")
    return sid, phase, output if phase == "end" and isinstance(output, str) else None


def _hung_lane_why(stage: str, seconds: float, started: bool) -> str:
    """The coverage Gap for a finder lane the stage watchdog cut (#400): the stage, its budget
    and the dependency that most likely stalled — a lane the runner dispatched but that never
    answered waits on the model gateway; one it never dispatched, on the workflow runner."""
    dependency = "model gateway" if started else "workflow runner"
    return (
        f"stage `{stage}` timed out after {seconds:g}s before this lane answered "
        f"(suspected dependency: {dependency}); the verdict stands on the lanes that finished"
    )


class StageTimeout(Exception):
    """A panel stage outran its dispatcher-side bound (#397): `stage` hung for `seconds`."""

    def __init__(self, stage: str, seconds: float):
        super().__init__(f"stage {stage} timed out after {seconds:g}s")
        self.stage, self.seconds = stage, seconds


def _percentile(data: list[float], pct: float) -> float | None:
    """Nearest-rank percentile of `data` (0–100), or None when empty. Used for the rolling
    p50/p90 panel durations behind the queue's ETAs."""
    if not data:
        return None
    ordered = sorted(data)
    rank = max(1, min(len(ordered), math.ceil(pct / 100 * len(ordered))))
    return ordered[rank - 1]


def _eta_start_for(position: int, rem_sorted: list[float], limit: int, eta_p: float | None) -> float | None:
    """Seconds a panel at 1-based queue `position` waits before it STARTS.

    The k-th smallest remaining time across running panels (`rem_sorted`) is when the k-th
    slot frees; positions past `limit` wrap to a later wave, each wave adding one `eta_p`
    (issue #209 §4). None when there is no duration data to estimate from."""
    if eta_p is None:
        return None
    lanes = max(1, limit)
    idx = (position - 1) % lanes
    base = rem_sorted[idx] if idx < len(rem_sorted) else 0.0
    wave = (position - 1) // lanes  # == ceil(position / limit) − 1
    return base + wave * eta_p


class _Waiter:
    """One panel parked on the queue, in FIFO order — what the endpoint reads as `queued`."""

    __slots__ = ("repo", "pr", "head", "kind", "enqueued_at", "mono")

    def __init__(self, *, repo: str, pr: int, head: str, kind: str, enqueued_at: float, mono: float):
        self.repo, self.pr, self.head, self.kind = repo, pr, head, kind
        self.enqueued_at, self.mono = enqueued_at, mono


class _Running:
    """One panel holding a slot — what the endpoint reads as `running`. `phase` is updated
    by the dispatcher's step callback; `model_retries` is incremented live by the gateway
    retry handler (#209) as the round's model/SDK calls retry. `ran` flips true the first time a phase is reported (i.e. the
    round reached the runner) — a slot that exits without ever running a panel (an early
    `drop:`/`reaffirmed:` return still holding the slot) leaves it false and so contributes
    NO duration to the rolling window (that near-zero would drag p50/p90 and every ETA
    toward 0)."""

    __slots__ = ("repo", "pr", "head", "kind", "started_at", "mono", "attempt", "phase", "model_retries", "ran")

    def __init__(self, *, repo: str, pr: int, head: str, kind: str, started_at: float, mono: float):
        self.repo, self.pr, self.head, self.kind = repo, pr, head, kind
        self.started_at, self.mono = started_at, mono
        self.attempt = 1
        self.phase = "finders"
        self.model_retries = 0
        self.ran = False


async def _settle_attempt(task: asyncio.Task) -> None:
    """Make sure a panel attempt's runner task has ENDED before the round moves on (#246).

    What the tests show (`test_a_timed_out_*_leaves_no_pending_runner_task`, with a
    runner whose cleanup takes 50ms; the same on Python 3.11 and 3.12): when the attempt
    timeout, the round timeout or a shutdown cancels the round, asyncio passes that cancel
    to the runner task the round is awaiting. The round wakes only after the runner has
    finished, cleanup included. So this already finds the task done on the timeout,
    shutdown, supersede and normal paths, and it cancels nothing there.

    A related limit it does NOT fix: a host that catches the cancel and keeps running holds
    the round until it returns. asyncio has passed the timeout's cancel to the runner, so
    `asyncio.timeout` never fires; the round waits, rather than orphaning the runner.

    It is the guard for any exit that leaves the `await` while the runner is still going:
    there, it cancels the runner and waits for it instead of leaving it on the model lane.

    `asyncio.wait`, not `await task` under `suppress(CancelledError)`: if the ROUND is
    cancelled again while it waits here, that suppress would swallow the round's own
    cancel. `wait` lets that propagate and never raises the task's result."""
    if task.done():
        return
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled():
        task.exception()  # retrieved, so a swallowed-cancel failure is not logged as lost


class _RoundWatch:
    """One running panel round's supersede watch (issue #245).

    The runner runs the whole recipe in one call, so the only step boundaries the
    dispatcher sees are the host's `on_step` callbacks. At a boundary worth checking — the
    synthesize/verify tail, or any step once a newer head has been signalled for the PR — a
    head read is scheduled; if the PR's head is readable and is no longer `head`, the
    attempt task is cancelled and `superseded_by` names the head that replaced it.
    """

    __slots__ = (
        "repo",
        "pr",
        "head",
        "task",
        "superseded_by",
        "closed",
        "checking",
        "phase",
        "check",
        "poll",
        "stage",
        "stage_started",
        "stage_timer",
        "stage_timeout",
        "started",
        "finished",
    )

    def __init__(self, repo: str, pr: int, head: str):
        self.repo, self.pr, self.head = repo, pr, head
        self.task: asyncio.Task | None = None
        self.superseded_by: str | None = None
        self.closed: str | None = None  # "merged" / "closed" once a check saw the PR end (#261)
        self.checking = False
        self.phase = ""
        self.check: asyncio.Task | None = None  # the head read in progress, if any
        self.poll: asyncio.TimerHandle | None = None  # the in-step supersede poll (#258)
        # The stage the host last reported, when it started (loop time) and its watchdog
        # timer; `stage_timeout` is set when that watchdog cancelled the attempt (#397).
        self.stage = ""
        self.stage_started: float | None = None
        self.stage_timer: asyncio.TimerHandle | None = None
        self.stage_timeout: StageTimeout | None = None
        # The finder lanes this attempt's host reported starting, and those it reported
        # finishing with their output (#400): the host's `on_step` sends `{"phase": "end",
        # "step_id", "output"}` once a step is done, so a finders stage the watchdog cuts
        # still knows which lanes answered and what they said.
        self.started: set[str] = set()
        self.finished: dict[str, str] = {}

    def reset_stage(self) -> None:
        """A fresh attempt starts with no stage, no armed watchdog (#397) and no lanes (#400)."""
        if self.stage_timer is not None:
            self.stage_timer.cancel()
        self.stage, self.stage_started, self.stage_timer, self.stage_timeout = "", None, None, None
        self.started, self.finished = set(), {}


class PanelQueue(asyncio.Semaphore):
    """The cross-PR panel cap (#96) with the depth/positions/ETA the `queued` telemetry
    could only hint at (#209). It IS an `asyncio.Semaphore` — same acquire/release/`locked`
    semantics, same lazy loop binding at register-time, and reused across re-registration
    (#198) — so a caller that just does `async with queue` still works and the sweep's
    injected-plain-semaphore path is untouched. On top it tracks, for `GET /queue`:

      - an ordered waiter list (repo, pr, head, kind, enqueued_at) — FIFO, matching the
        Semaphore's own grant order, so a position is the wait order;
      - a running set (repo, pr, head, kind, started_at, attempt, phase, model_retries);
      - a rolling window of recently completed-round durations for p50/p90 and the ETAs.

    Acquire the tracked slot with `async with queue.slot(repo=…, pr=…, head=…, kind=…)`.
    Cancellation while waiting drops the waiter; any exception in the body still releases
    the slot and clears the running entry (both in `_PanelSlot.__aexit__`).
    """

    def __init__(
        self,
        limit: int,
        *,
        telemetry=None,
        clock=None,
        wall=None,
        history: int = 200,
        durations=None,
    ):
        n = max(1, int(limit))
        super().__init__(n)
        self.limit = n
        self.telemetry = telemetry
        self._clock = clock or time.monotonic  # monotonic, for elapsed/ETA math
        self._wall = wall or time.time  # wall epoch, for the displayed timestamps
        self._pending: list[_Waiter] = []  # NOT `_waiters`: that name is the Semaphore's own
        self._active: list[_Running] = []
        self._durations: deque[float] = deque(durations or (), maxlen=max(1, history))

    def slot(self, *, repo: str, pr: int, head: str = "", kind: str = "webhook", on_wait=None) -> _PanelSlot:
        """The tracked acquire/release context manager. Emits the `queued` telemetry when it
        must wait (kept from the raw-semaphore path), registers the running entry, and
        records the round's duration on a clean exit.

        `on_wait(ahead, eta_s)` is an optional async callback fired ONCE, the moment this slot
        has to wait — with the panels-ahead count and the estimated seconds-until-start. It
        runs OUTSIDE any queue bookkeeping (the counts are snapshotted synchronously first),
        so the callback is free to make a network call — the webhook uses it to publish the
        `queued` check on the waiting head (#209). A slot acquired immediately never fires it."""
        return _PanelSlot(self, repo=repo, pr=pr, head=head, kind=kind, on_wait=on_wait)

    def _queued_estimate(
        self, waiter: _Waiter, *, now: float | None = None, degraded: bool = False
    ) -> tuple[int, float | None]:
        """(panels-ahead, eta_start_s) for a JUST-ENQUEUED waiter — pure in-memory, no lock,
        no network (#209). `ahead` = (position − 1) + the panels running; `eta_start_s` reuses
        the queue's own ETA math and is None until there is duration data."""
        now = self._clock() if now is None else now
        eta_p = _percentile(list(self._durations), 90 if degraded else 50)
        try:
            position = self._pending.index(waiter) + 1
        except ValueError:  # gone already (raced) — fall back to the tail
            position = len(self._pending)
        ahead = (position - 1) + len(self._active)
        rem_sorted = sorted(max(0.0, eta_p - max(0.0, now - r.mono)) for r in self._active) if eta_p is not None else []
        return ahead, _eta_start_for(position, rem_sorted, self.limit, eta_p)

    def record_duration(self, seconds: float) -> None:
        """Remember one completed round's wall duration for the rolling p50/p90."""
        if seconds >= 0:
            self._durations.append(float(seconds))

    def status(self, *, now: float | None = None, degraded: bool = False) -> dict:
        """The in-memory snapshot behind `GET /queue` — no network, no GitHub. ETAs use p90
        when `degraded`, else p50, and are null until there is duration data."""
        now = self._clock() if now is None else now
        p50 = _percentile(list(self._durations), 50)
        p90 = _percentile(list(self._durations), 90)
        eta_p = p90 if degraded else p50
        running = []
        rem = []
        for r in sorted(self._active, key=lambda e: e.mono):
            elapsed = max(0.0, now - r.mono)
            running.append(
                {
                    "repo": r.repo,
                    "pr": r.pr,
                    "head": r.head,
                    "kind": r.kind,
                    "started_at": r.started_at,
                    "elapsed_s": round(elapsed, 3),
                    "attempt": r.attempt,
                    "phase": r.phase,
                    "model_retries": r.model_retries,
                }
            )
            if eta_p is not None:
                rem.append(max(0.0, eta_p - elapsed))
        rem_sorted = sorted(rem)
        queued = []
        for position, w in enumerate(self._pending, start=1):
            eta_start = _eta_start_for(position, rem_sorted, self.limit, eta_p)
            queued.append(
                {
                    "repo": w.repo,
                    "pr": w.pr,
                    "head": w.head,
                    "kind": w.kind,
                    "enqueued_at": w.enqueued_at,
                    "position": position,
                    "eta_start_s": None if eta_start is None else round(eta_start, 3),
                }
            )
        oldest = max((now - w.mono for w in self._pending), default=None)
        return {
            "limit": self.limit,
            "running": running,
            "queued": queued,
            "depth": len(self._pending),
            "p50_panel_s": None if p50 is None else round(p50, 3),
            "p90_panel_s": None if p90 is None else round(p90, 3),
            "oldest_queued_s": None if oldest is None else round(oldest, 3),
        }

    def has_round_for(self, repo: str, pr: int, *, exclude_kinds: tuple[str, ...] = ()) -> bool:
        """Is a slot for this PR running or waiting, other than of `exclude_kinds`? A pure
        in-memory read for the promotion gate (issue #217)."""
        return any(
            e.repo == repo and e.pr == pr and e.kind not in exclude_kinds for e in (*self._active, *self._pending)
        )

    def has_waiter(self, repo: str, pr: int, head: str, *, kinds: tuple[str, ...] = ("webhook",)) -> bool:
        """Is a slot of one of `kinds` already WAITING for exactly this head? A pure in-memory
        read for the webhook's pre-queue dedupe (#309): a second delivery for a head whose
        first is still parked adds a phantom position and nothing else."""
        return bool(head) and any(
            w.repo == repo and w.pr == pr and w.head == head and w.kind in kinds for w in self._pending
        )

    def lookup(self, repo: str, pr: int, *, now: float | None = None, degraded: bool = False) -> dict:
        """Per-PR state for `GET /queue?repo=…&pr=…`: running / queued / idle, with the
        position and the ETAs (`eta_verdict_s = eta_start_s + p50`, null without data)."""
        now = self._clock() if now is None else now
        eta_p = _percentile(list(self._durations), 90 if degraded else 50)
        for r in self._active:
            if r.repo == repo and r.pr == pr:
                elapsed = max(0.0, now - r.mono)
                remaining = None if eta_p is None else round(max(0.0, eta_p - elapsed), 3)
                return {
                    "state": "running",
                    "position": None,
                    "eta_start_s": None if eta_p is None else 0.0,
                    "eta_verdict_s": remaining,
                    "head": r.head,
                }
        rem_sorted = sorted(max(0.0, (eta_p or 0.0) - max(0.0, now - r.mono)) for r in self._active) if eta_p else []
        for position, w in enumerate(self._pending, start=1):
            if w.repo == repo and w.pr == pr:
                eta_start = _eta_start_for(position, rem_sorted, self.limit, eta_p)
                eta_verdict = None if eta_start is None else eta_start + eta_p
                return {
                    "state": "queued",
                    "position": position,
                    "eta_start_s": None if eta_start is None else round(eta_start, 3),
                    "eta_verdict_s": None if eta_verdict is None else round(eta_verdict, 3),
                    "head": w.head,
                }
        return {"state": "idle", "position": None, "eta_start_s": None, "eta_verdict_s": None, "head": None}


class _PanelSlot:
    """The `async with queue.slot(...)` context manager. Kept a class (not a
    `@contextlib.asynccontextmanager`) so the waiter/running bookkeeping survives a
    cancellation between acquire and the body, and so the current-panel contextvar is
    reset on every exit."""

    def __init__(self, queue: PanelQueue, *, repo: str, pr: int, head: str, kind: str, on_wait=None):
        self._q = queue
        self._repo, self._pr, self._head, self._kind = repo, pr, head, kind
        self._on_wait = on_wait
        self._running: _Running | None = None
        self._token = None

    async def __aenter__(self) -> _Running:
        q = self._q
        waiter = _Waiter(
            repo=self._repo,
            pr=self._pr,
            head=self._head,
            kind=self._kind,
            enqueued_at=q._wall(),
            mono=q._clock(),
        )
        will_wait = q.locked()  # racy by nature, like the telemetry it drives — harmless
        q._pending.append(waiter)
        # From the append to the acquire, ONE BaseException guard owns the waiter: the instant it
        # is in `_pending`, any exit before we park on acquire must remove it. That now includes a
        # CancelledError raised *during* the `queued`-check publish (the `on_wait` await is a
        # network call) — an escape there would otherwise leave a phantom waiter that corrupts
        # GET /queue and inflates every later ahead-count/ETA (#209). The inner `except Exception`
        # still swallows a plain publish failure so the round proceeds; only a BaseException
        # (cancellation) unwinds through here and removes the waiter.
        try:
            if will_wait:
                if q.telemetry is not None:
                    q.telemetry.emit(
                        "queued", kind=self._kind, repo=self._repo, pr=self._pr, head=self._head, limit=q.limit
                    )
                if self._on_wait is not None:
                    # Snapshot the ahead-count/ETA synchronously (no lock held), then publish the
                    # `queued` check BEFORE parking on acquire — never inside the queue's
                    # bookkeeping (#209). Best-effort: a failing publish must never block the round.
                    ahead, eta_s = q._queued_estimate(waiter)
                    try:
                        await self._on_wait(ahead, eta_s)
                    except Exception:  # noqa: BLE001 — a queued-check publish must never break dispatch
                        log.warning(
                            "[pr-reviewer] publishing the queued check failed for %s#%s",
                            self._repo,
                            self._pr,
                            exc_info=True,
                        )
            await q.acquire()
        except BaseException:  # cancelled (or failed) while publishing or waiting — the waiter disappears
            if waiter in q._pending:
                q._pending.remove(waiter)
            raise
        if waiter in q._pending:
            q._pending.remove(waiter)
        running = _Running(
            repo=self._repo,
            pr=self._pr,
            head=self._head,
            kind=self._kind,
            started_at=q._wall(),
            mono=q._clock(),
        )
        q._active.append(running)
        self._running = running
        self._token = _CURRENT_PANEL.set(running)
        return running

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        q = self._q
        if self._token is not None:
            with contextlib.suppress(ValueError):
                _CURRENT_PANEL.reset(self._token)
        running = self._running
        if running is not None:
            if running in q._active:
                q._active.remove(running)
            # Only a round that actually RAN a panel feeds the rolling p50/p90 (issue #209).
            # The webhook/summon paths hold the slot across `handle_pr_event`/`handle_summon`,
            # which return early — `drop:not-a-dispatch-action`, `drop:unlisted-repo`,
            # `drop:max-rounds-capped`, a chokepoint drop, or `_review`'s own `drop:`/
            # `reaffirmed:` short-circuits — WITHOUT running a panel. Those exit cleanly in
            # milliseconds; recording them would pull p50/p90 (and thus every ETA) toward 0,
            # contradicting the "from recent completed rounds" contract. `ran` is set by the
            # first `report_phase`, which fires only once the round reaches the runner, so an
            # early drop leaves it false and contributes nothing.
            if exc_type is None and running.ran:
                q.record_duration(q._clock() - running.mono)
            q.release()  # the slot always frees, exception or not
        return False


# ── gateway-degraded telemetry (issue #209) ──────────────────────────────────────
#
# During the #209 stall Vera's log was mostly `openai._base_client Retrying request …`
# bursts — the OpenAI SDK retrying on a per-request timeout against a saturated gateway.
# Nothing counted them, so a slow gate looked identical to a dead one in both telemetry
# and the /queue endpoint. We count those retries host-free: a logging.Handler on the SDK's
# own logger matches the retry record and attributes it to the round in flight, plus a
# process-wide rolling window that drives the rate and the degraded flag.

GATEWAY_DEGRADED_RETRIES_5M = 6  # retries in 5 min ABOVE which the gateway reads as degraded
GATEWAY_DEGRADED_ESCALATE_S = 900  # sustained-degraded seconds before ONE WARNING is logged (15 min)
_GATEWAY_WINDOW_S = 300.0  # the rolling retry window (5 min)

# The loggers the retry handler attaches to. The OpenAI SDK is the confirmed source (it logs one
# INFO record per retry via `openai._base_client`). The host's stream-reconnect warning is a
# second, best-effort source: its message markers are matched below, but a fresh worktree has no
# host checkout so its logger name is not asserted here — add it to this tuple when it is stable.
_GATEWAY_RETRY_LOGGERS = ("openai._base_client",)
# Substrings (lowercased) that mark a model/SDK retry or a stream reconnect. Matched against the
# rendered message so we never reach into SDK/host internals.
_GATEWAY_RETRY_MARKERS = ("retrying request",)
_STREAM_RECONNECT_MARKERS = ("reconnecting stream", "stream disconnected", "stream reconnect")


class _RoundRetries:
    """One round's model/SDK retry tally. Shared by reference between the round's task and any
    finder subagent tasks it spawns (asyncio copies the context, not the object), so a retry
    logged from any of them increments the same count (issue #209)."""

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0


class _GatewayRetryMonitor:
    """Process-wide model/SDK retry accounting behind the gateway_degraded signal (issue #209).

    Every counted retry joins a rolling `window_s` window (the rate and the degraded flag read
    from it) and, when a round is in flight, that round's `_RoundRetries` counter and the running
    `PanelQueue` entry — both reached via contextvars, so a finder subagent's retry lands on the
    round that spawned it and shows live on GET /queue. A retry with no round in context only
    touches the window. The clock is injectable for tests."""

    def __init__(self, *, clock=None, window_s: float = _GATEWAY_WINDOW_S) -> None:
        self._clock = clock or time.monotonic
        self._window_s = float(window_s) or _GATEWAY_WINDOW_S
        self._events: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_s
        while self._events and self._events[0] < cutoff:
            self._events.popleft()

    def note_retry(self, n: int = 1) -> None:
        n = max(1, int(n))
        now = self._clock()
        self._events.extend([now] * n)
        self._prune(now)
        counter = _CURRENT_ROUND_RETRIES.get()
        if counter is not None:
            counter.count += n
        entry = _CURRENT_PANEL.get()
        if entry is not None:
            entry.model_retries += n

    def retries_5m(self, *, now: float | None = None) -> int:
        now = self._clock() if now is None else now
        self._prune(now)
        return len(self._events)

    def rate_per_min(self, *, now: float | None = None) -> float:
        """Retries per minute averaged over the trailing window — the /queue rate."""
        minutes = self._window_s / 60.0
        return self.retries_5m(now=now) / minutes if minutes else 0.0

    def reset(self) -> None:
        self._events.clear()


# One process-wide monitor: the rolling window has to outlive any single round/dispatcher.
_GATEWAY = _GatewayRetryMonitor()


class _GatewayRetryHandler(logging.Handler):
    """Counts model/SDK retry log records against `monitor`. Installed on the SDK retry logger;
    it NEVER raises — observability must not break logging or a review."""

    def __init__(self, monitor: _GatewayRetryMonitor) -> None:
        super().__init__()
        self.monitor = monitor

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().lower()
            if any(m in msg for m in _GATEWAY_RETRY_MARKERS) or any(m in msg for m in _STREAM_RECONNECT_MARKERS):
                self.monitor.note_retry()
        except Exception:  # noqa: BLE001 — a telemetry handler must never raise into logging
            pass


def _ensure_gateway_retry_handler(monitor: _GatewayRetryMonitor = _GATEWAY) -> None:
    """Install the retry-counting handler on the SDK retry logger(s) IDEMPOTENTLY (issue #209).

    A second call re-points the existing handler at `monitor` instead of adding a duplicate, so
    re-registration (or a second dispatcher) never double-counts a single retry (r7). The SDK
    logs retries at INFO, so the logger's effective level is lowered to INFO when it is stricter
    — never raised, so an operator's DEBUG survives."""
    for name in _GATEWAY_RETRY_LOGGERS:
        logger = logging.getLogger(name)
        existing = next((h for h in logger.handlers if isinstance(h, _GatewayRetryHandler)), None)
        if existing is not None:
            existing.monitor = monitor
            continue
        logger.addHandler(_GatewayRetryHandler(monitor))
        if logger.getEffectiveLevel() > logging.INFO:
            logger.setLevel(logging.INFO)


class GatewayDegradeState:
    """The degraded state machine over the retry window (issue #209).

    `evaluate(count, now, threshold, escalate_after_s)` compares the trailing-window retry
    `count` to `threshold` and:

      - emits ONE `gateway_degraded` event on each TRANSITION (false→true, true→false), carrying
        the count — never one per retry (r3);
      - once the degraded state has been sustained `escalate_after_s`, logs ONE WARNING per
        episode, re-armed only when it drops back healthy (r4).

    The clock is passed in (never read here), so the transitions and the escalation test with an
    injected clock. Config-live: threshold/escalate are arguments, so the caller can pass this
    round's config without the state machine caching a stale knob."""

    def __init__(self, telemetry, *, logger=log) -> None:
        self._telemetry = telemetry
        self._log = logger
        self.degraded = False
        self._since: float | None = None
        self._escalated = False

    def evaluate(self, count: int, *, now: float, threshold: int, escalate_after_s: float) -> bool:
        over = count > threshold
        if over and not self.degraded:
            self.degraded = True
            self._since = now
            self._escalated = False
            self._telemetry.emit("gateway_degraded", degraded=True, retries_5m=count, threshold=threshold)
        elif not over and self.degraded:
            self.degraded = False
            self._since = None
            self._escalated = False
            self._telemetry.emit("gateway_degraded", degraded=False, retries_5m=count, threshold=threshold)
        if self.degraded and not self._escalated and self._since is not None and now - self._since >= escalate_after_s:
            self._escalated = True
            self._log.warning(
                "[pr-reviewer] gateway DEGRADED for %.0fs — %d model/SDK retries in the last 5 min "
                "(threshold %d); the model gateway is likely saturated and reviews will be slow",
                now - self._since,
                count,
                threshold,
            )
        return self.degraded


class Dispatcher:
    def __init__(
        self,
        cfg: dict,
        telemetry: Telemetry,
        *,
        run_gh_fn=None,
        workflow_run=None,
        inbox_add=None,
        cfg_provider=None,
        resolve_checkout=None,
        base_verifier=None,
    ):
        # Config is resolved LIVE, never snapshotted (issue #11). Every knob below used
        # to be read once in __init__, so an operator editing `repos` or flipping
        # `shadow_mode` through Settings saw "config saved / reloaded" and got a silent
        # no-op until the container restarted. These read as ordinary settings — the
        # core schema cannot know a plugin cached them — so the operator believes a gate
        # flip took effect when it did not. That is the dangerous direction.
        self._cfg = cfg or {}
        self._cfg_provider = cfg_provider
        self.telemetry = telemetry
        # Gateway-degraded telemetry (issue #209): count model/SDK retries process-wide and
        # drive the degraded flag. Installing the log handler is idempotent, so a second
        # dispatcher (or a re-registration) shares the one handler and never double-counts.
        self._gateway_state = GatewayDegradeState(telemetry)
        _ensure_gateway_retry_handler(_GATEWAY)
        # The correctness/removed-behavior lanes' model and its fallback breaker (#318).
        from .deep_lanes import DeepLanes

        self._deep_lanes = DeepLanes(telemetry)
        # Refuted structural claims, remembered per repo (#190) — written here when a round
        # posts, read by the structural pass; one constructor so root and TTL cannot drift.
        from .refutations import LlmRefutationStore, RefutationStore

        self.refutations = RefutationStore.from_cfg(self._cfg)  # one constructor: root and TTL cannot drift
        # …and the LLM lanes' refuted claims (#207), on the same root and TTL.
        self.llm_refutations = LlmRefutationStore.from_cfg(self._cfg)
        # Boot-time by necessity: the chokepoint owns in-flight/cooldown state, so it
        # cannot be rebuilt per read without dropping the bookkeeping it exists for.
        # On-demand summon surface (issue #28). Off disables the comment commands
        # entirely, including the pause check — a repo that never wants comment-driven
        # behaviour pays nothing for it.
        self.summon_enabled = (
            bool(self.cfg["summon"]) if "summon" in self.cfg else _env_bool("PR_REVIEWER_SUMMON", True)
        )
        # The TTL sits above the round bound so a slow-but-live round is never raced by a
        # second panel on the same PR; it only reclaims a slot whose round can't end.
        self.chokepoint = Chokepoint(
            cooldown_s=int(self._cfg.get("cooldown_s") or 30),
            in_flight_ttl_s=self.round_timeout_s + 600,
            on_reclaim=self._on_in_flight_reclaimed,
        )
        self._run_gh = run_gh_fn or run_gh
        self._workflow_run = workflow_run  # None → resolve STATE.workflow_run lazily
        # The #300 pre-existing verifier: an async `(finding, base_sources) -> "yes"|"no"|"unsure"`
        # handed the merge-base text of the cited file(s) and asked whether the defect ALREADY
        # exists there. None (unwired, a test without one, the host before it provides one) fails
        # CLOSED — every eligible finding reads `unsure`, so nothing is relieved to pre-existing.
        self._base_verifier = base_verifier
        self._inbox_add = inbox_add  # None → resolve STATE.inbox_store lazily
        self._viewer: str | None = None
        self._promote_failures: dict[str, int] = {}  # repo#pr@head -> consecutive APPROVE failures
        self._regate_failures: dict[str, int] = {}  # repo#pr@head -> consecutive REQUEST_CHANGES failures
        self._post_failures: dict[str, int] = {}  # repo#pr@head -> NON-transient verdict-post refusals
        self._viewer_checked = False  # viewer_login vs our reviews' real author, warned once
        self._round_cap: dict[str, float] = {}  # repo#pr -> monotonic timestamp when capped
        # repo#pr -> (head, exhaustions of that head, monotonic ts of the last one) (#297)
        self._exhausted: dict[str, tuple[str, int, float]] = {}
        # Backfill panels the sweep started and did not wait for (`_detach_backfill`). Held
        # here so the tasks are not garbage-collected mid-run, and counted against
        # `backfill_per_pass` so successive passes cannot pile an unbounded queue onto the
        # panel semaphore.
        self._backfills: set[asyncio.Task] = set()
        # Gate refreshes (#268), one task per repo#pr. A request for a PR whose refresh is
        # already pending marks it dirty instead of stacking a second task, so a CI suite
        # finishing ten checks at once costs at most two evaluations, and a request that
        # lands after the running evaluation read its facts is never lost.
        self._gate_refreshes: dict[str, asyncio.Task] = {}
        self._gate_dirty: set[str] = set()
        # First observed hold per repo#pr@head; bounded and retained through fallback.
        self._record_first_hold: dict[str, float] = {}
        # repo#pr@head keys whose one automatic unverified re-run (#220) this process has
        # started / whose exhaustion it has escalated — so a re-run that crashes without
        # posting cannot be re-scheduled every sweep tick, and an escalation fires once.
        self._verify_retried: dict[str, None] = {}  # insertion-ordered, so trimming drops the oldest
        self._verify_escalated: dict[str, None] = {}
        # Supersede bookkeeping (#245): repo#pr -> a newer head some event saw while a round
        # was in flight (a hint that makes every step boundary check, not only the tail), and
        # repo#pr -> the head a cancelled round was superseded by, for the slot handoff.
        self._newer_head_hint: dict[str, str] = {}
        # repo#pr -> a `closed` webhook arrived (#261): the supersede poll (#258) reads the PR
        # while this is set, so a PR merged mid-finder stops within one poll interval. A hint
        # only — the round stops on a READABLE closed state, never on the event alone.
        self._ended_hint: dict[str, None] = {}
        self._superseded_to: dict[str, str] = {}
        self._installation_repos: list[str] = []  # last good App-installation scope
        self._installation_repos_at: float = 0.0
        # The cross-PR panel cap (#96) is a WEBHOOK-LAYER concern: build_routers sizes an
        # asyncio.Semaphore from `max_concurrent_panels` and INJECTS it here, so the
        # sweep's backfill panels queue behind the same bound as webhook dispatches
        # instead of piling on top of a burst. None ⇒ unbounded (a sweep-only wiring, or
        # a test that never built the routers); the dispatcher never creates or sizes it.
        self.panel_sem: asyncio.Semaphore | None = None
        # The head checkout the absence search greps (#259): None ⇒ the structural pass's
        # checkout cache (`absence_search.default_resolver`). Tests inject a local repo.
        self._resolve_checkout = resolve_checkout

    # ── config, resolved live ────────────────────────────────────────────────
    #
    # Config-first, ENV fallback — the same posture as webhook_secret. HEADLESS
    # config-as-code seeds the config volume ONCE, so state baked only there can't be
    # updated on an image roll; the compose env (re-applied every roll) carries it,
    # keeping the config volume disposable. A config key present wins over the env; for
    # the bools that means an explicit `shadow_mode: false` is honoured, not treated as
    # unset.

    @property
    def cfg(self) -> dict:
        """The CURRENT plugin config. `cfg_provider` is the host's live view (the same
        `registry.live_config` the webhook secret already uses); without one this falls
        back to the dict handed in at construction."""
        if self._cfg_provider is not None:
            try:
                return self._cfg_provider() or {}
            except Exception:  # noqa: BLE001 — a failing provider must never break a review
                log.exception("[pr-reviewer] live config read failed; using boot config")
        return self._cfg

    @property
    def repos(self) -> list[str]:
        """Managed allowlist, or EMPTY meaning "whatever the GitHub App installation
        covers" — GitHub is the gate, not a second list maintained here.

        Empty has always meant allow-all on the webhook path (`self.repos and ...`
        below), but the sweep iterated this list literally, so an empty list silently
        turned off backfill, re-gate and promotion — the level-triggered half of the
        reviewer — while the edge-triggered half kept working. `sweep_repos()` closes
        that: it resolves the installation's own repositories when this is empty.

        Config wins only when NON-empty, so a seed shipping `repos: []` still falls
        through to the env — meaning "empty = the installation's scope" holds only when
        PR_REVIEWER_REPOS is ALSO unset. A deployment that wants installation-wide scope
        has to clear both; setting either one narrows to it.
        """
        return [str(r) for r in (self.cfg.get("repos") or []) if r] or _env_repos()

    async def sweep_repos(self) -> list[str]:
        """The repos the sweep should walk: the explicit allowlist when one is set,
        else every repo the App installation can see.

        Installing the App on a repo is already an explicit, revocable, audited grant.
        Requiring a second enumeration here meant every new repo silently got
        "webhooks delivered, nothing reviewed" until someone remembered to add it —
        four repos were sitting in exactly that state (qaEngineer#38).

        Cached: the sweep runs every ~3 min and installation membership changes rarely,
        so this is roughly one extra API call per TTL. A failed enumeration reuses the
        last good list and, failing that, returns empty — the sweep skips a pass rather
        than inventing scope.
        """
        explicit = self.repos
        if explicit:
            return explicit
        now = time.monotonic()
        # Freshness is the TIMESTAMP, not the contents. Gating the cache hit on a
        # non-empty list makes an authoritatively-empty scope re-enumerate every tick —
        # the same conflation of "empty" with "absent" as below, one line up.
        if self._installation_repos_at and now - self._installation_repos_at < INSTALLATION_REPOS_TTL_S:
            return self._installation_repos
        # NOTE: no `[...]` wrapper in the jq — with --paginate, gh applies the filter
        # per page and concatenates, so an array-wrapping filter emits `[..][..]`,
        # which is not valid JSON. Newline-separated scalars concatenate cleanly.
        rc, out, err = await self._run_gh(
            ["api", "/installation/repositories", "--paginate", "--jq", ".repositories[].full_name"]
        )
        if rc != 0:
            log.warning(
                "[pr-reviewer] could not enumerate installation repositories (%s); sweeping the last known %d repo(s)",
                err[-200:],
                len(self._installation_repos),
            )
            return self._installation_repos
        # rc == 0 is AUTHORITATIVE, including when it lists nothing: "the App is
        # installed nowhere" is a real answer, not a failure. Treating empty as a
        # failure and reusing the cache meant an uninstalled repo kept being swept
        # for as long as the process lived — the uninstall silently did nothing.
        found = [line.strip() for line in out.splitlines() if line.strip()]
        if set(found) != set(self._installation_repos):
            log.info("[pr-reviewer] installation scope: %d repo(s)", len(found))
        if not found:
            log.warning("[pr-reviewer] installation covers NO repositories — the sweep has nothing to do")
        self._installation_repos, self._installation_repos_at = found, now
        return found

    @property
    def agent_default_repo(self) -> str:
        """The repo a bare, repo-less github call resolves to — the configured `default_repo`
        the structural tool already falls back to. Read only to judge a finder lane that
        OMITTED the repo on a repo-scoped call (#279): when this is not the round's bound
        repo, such a call read the wrong tree, so the lane cannot count as a clean pass."""
        return str(self.cfg.get("default_repo") or "")

    @property
    def shadow(self) -> bool:
        cfg = self.cfg
        return bool(cfg["shadow_mode"]) if "shadow_mode" in cfg else _env_bool("PR_REVIEWER_SHADOW_MODE", True)

    @property
    def promotion_owner(self) -> bool:
        cfg = self.cfg
        return (
            bool(cfg["promotion_owner"])
            if "promotion_owner" in cfg
            else _env_bool("PR_REVIEWER_PROMOTION_OWNER", False)
        )

    @property
    def auto_merge_repos(self) -> list[str]:
        """Repos (`owner/name`) whose main-targeting PRs get native auto-merge ARMED on
        promotion. Default EMPTY: arming is opt-in, because the App installation covers
        every repo and an armed PASS merges while the author may still hold unpushed work.

        Read like `repos`: a YAML list or a comma/space/newline string, and config wins
        only when NON-empty — the manifest seeds `auto_merge_repos: []`, which must still
        fall through to PR_REVIEWER_AUTO_MERGE_REPOS. This list only ever ARMS; a FAIL
        disarms on every repo regardless (`_disarm_auto_merge`).
        """
        value = self.cfg.get("auto_merge_repos")
        parts = value if isinstance(value, (list, tuple, set)) else [value]
        listed = [t for part in parts for t in re.split(r"[,\s]+", str(part or "").strip()) if t]
        return listed or [
            r for r in re.split(r"[,\s]+", os.environ.get("PR_REVIEWER_AUTO_MERGE_REPOS", "").strip()) if r
        ]

    @property
    def auto_merge_label(self) -> str:
        """The PR label that opts ONE PR into auto-merge arming on any repo. A present
        config value wins over PR_REVIEWER_AUTO_MERGE_LABEL — including the empty string,
        which turns the label path off."""
        cfg = self.cfg
        if "auto_merge_label" in cfg:
            return str(cfg["auto_merge_label"] or "").strip()
        return os.environ.get("PR_REVIEWER_AUTO_MERGE_LABEL", "auto-merge").strip()

    def _auto_merge_opt_in(self, repo: str, facts: dict) -> str:
        """Why promotion may arm auto-merge on this PR: `repo` (listed in
        `auto_merge_repos`), `label` (the PR carries `auto_merge_label`) or `none`.
        Both matches are case-insensitive, as GitHub's repo and label names are; an
        unreadable or absent label list is no opt-in."""
        if repo.lower() in _repo_set(self.auto_merge_repos):
            return "repo"
        label = self.auto_merge_label.lower()
        labels = facts.get("labels")
        if label and isinstance(labels, (list, tuple)):
            if label in {str(name or "").strip().lower() for name in labels}:
                return "label"
        return "none"

    @property
    def qa_check(self) -> bool:
        """Publish the `QA panel` check run (checks.py) alongside the verdict review.

        On by default, and inert until a repo's ruleset lists `QA panel` as a required
        status — until then it is one more line in the PR's check list. It rides the same
        promotion-owner gate as approve-on-green, so a shadow-mode repo publishes nothing:
        a REQUIRED check that nobody drives blocks every merge in that repo forever."""
        cfg = self.cfg
        return bool(cfg["qa_check"]) if "qa_check" in cfg else _env_bool("PR_REVIEWER_QA_CHECK", True)

    @property
    def panel_retries(self) -> int:
        """D3 says an exhausted run is "retry or escalate" — we do both, in that order.
        A failed panel step is usually transient, and the alternative to retrying is a
        PR that merges UNREVIEWED."""
        cfg = self.cfg
        return int(cfg["panel_retries"]) if "panel_retries" in cfg else _env_int("PR_REVIEWER_PANEL_RETRIES", 1)

    def _clamp_timeout(self, key: str, value: float, ceiling: int) -> float:
        """Clamp a configured timeout to its hard ceiling, and say so — never silently.

        A value above the ceiling is a config overlay or env knob nobody bounded (issue
        #209); returning the ceiling with a `log.warning` naming the key, the requested
        value and the value used mirrors the existing `finder_timeout_s` clamp message so
        an operator can see WHICH knob was overridden and to what."""
        if value > ceiling:
            log.warning(
                "[pr-reviewer] %s=%g exceeds its hard ceiling %ds; using %ds",
                key,
                value,
                ceiling,
                ceiling,
            )
            return float(ceiling)
        return value

    @property
    def panel_attempt_timeout_s(self) -> float:
        """Budget for ONE panel attempt (one `runner(recipe, inputs)` call). The finders
        and — since #209 — the synthesize/verify/report steps carry their own step
        timeouts; this is the backstop for a hang anywhere else in the attempt, so it
        never holds the PR's in-flight slot past the budget. Past it the attempt is
        cancelled and counts as a crashed attempt: retried, then concluded as "QA panel
        crashed" on the PR, visibly. Default 30 min, above the finders' 15, and clamped to
        `MAX_PANEL_ATTEMPT_TIMEOUT_S` so an overlay cannot make one round outlast it."""
        cfg = self.cfg
        raw = (
            float(cfg["panel_attempt_timeout"])
            if "panel_attempt_timeout" in cfg
            else _env_int("PR_REVIEWER_PANEL_ATTEMPT_TIMEOUT", 1800)
        )
        return self._clamp_timeout("panel_attempt_timeout", raw, MAX_PANEL_ATTEMPT_TIMEOUT_S)

    @property
    def verify_reruns(self) -> int:
        """How many times a verifier that contradicted the synthesizer is re-run ALONE
        (#167) before the round posts as unverified. Seconds each, seeded with the
        finders' and synthesizer's outputs — the alternative is a fresh five-finder
        panel or a human re-summon. 0 disables; needs a host whose runner takes
        `seed_outputs` (protoAgent#3571), else the round is only counted."""
        cfg = self.cfg
        return max(0, int(cfg["verify_reruns"])) if "verify_reruns" in cfg else _env_int("PR_REVIEWER_VERIFY_RERUNS", 1)

    @property
    def prior_recheck(self) -> bool:
        """Re-verify carried and re-listed prior blocker/majors at the new head, alone, before
        they are re-asserted (#218, #220, #232 ask 5). One seeded verify step per round, only
        when a prior is undispositioned or re-listed without a verdict; needs a host whose
        runner takes `seed_outputs` (protoAgent#3571). Off ⇒ priors are carried as before."""
        cfg = self.cfg
        return bool(cfg["prior_recheck"]) if "prior_recheck" in cfg else _env_bool("PR_REVIEWER_PRIOR_RECHECK", True)

    @property
    def verify_fallback_panel(self) -> bool:
        """After a RESTATED verify re-run is still contradicted, run one fresh panel before
        posting a held PASS (#189). Every observed fresh round on this shape has verified;
        without it the PR waits for a human summon. Off ⇒ the held PASS posts as before."""
        cfg = self.cfg
        return (
            bool(cfg["verify_fallback_panel"])
            if "verify_fallback_panel" in cfg
            else _env_bool("PR_REVIEWER_VERIFY_FALLBACK_PANEL", True)
        )

    @property
    def finder_timeout_s(self) -> int:
        """Seconds each parallel finder may run, or 0 to leave the recipe's default (#93).

        The right budget depends on the model the deployment runs — a constant calibrated on
        one lane silently truncates productive finders on a slower one — so it is operator
        config, passed to the recipe as its `finder_timeout` input. Clamped a minute under
        `panel_attempt_timeout_s`: a finder budget at or above the attempt's own would let
        the attempt be cancelled first, which concludes as a crashed panel instead of a
        one-lane Gap. A value that is not a positive number reads as unset, never as "no
        timeout" — an unbounded finder is what the budget exists to prevent.
        """
        cfg = self.cfg
        raw = cfg["finder_timeout_s"] if "finder_timeout_s" in cfg else _env_int("PR_REVIEWER_FINDER_TIMEOUT", 0)
        try:
            seconds = int(float(raw or 0))
        except (TypeError, ValueError):
            seconds = 0
        if seconds <= 0:
            return 0
        # Measured against the CLAMPED attempt (panel_attempt_timeout_s clamps first): a
        # finder budget at or above the attempt's own would let the attempt be cancelled
        # first — a crashed panel instead of a one-lane Gap.
        ceiling = int(self.panel_attempt_timeout_s) - 60
        if ceiling > 0 and seconds > ceiling:
            log.warning(
                "[pr-reviewer] finder_timeout_s=%s is not below panel_attempt_timeout (%ss); using %ss",
                seconds,
                int(self.panel_attempt_timeout_s),
                ceiling,
            )
            return ceiling
        return seconds

    def _step_timeout_s(self, cfg_key: str, env_key: str) -> int:
        """A synthesize/verify step budget in seconds, or 0 to leave the recipe's default
        (issue #209). Config-first, env fallback — the same posture as `finder_timeout_s`;
        0 (or anything not a positive number) reads as unset, never "no timeout", and a
        value above `MAX_STEP_TIMEOUT_S` is clamped to it with a warning."""
        cfg = self.cfg
        raw = cfg[cfg_key] if cfg_key in cfg else _env_int(env_key, 0)
        try:
            seconds = int(float(raw or 0))
        except (TypeError, ValueError):
            seconds = 0
        if seconds <= 0:
            return 0
        return int(self._clamp_timeout(cfg_key, seconds, MAX_STEP_TIMEOUT_S))

    @property
    def synthesize_timeout_s(self) -> int:
        """Seconds the synthesize (and report) step may run, or 0 for the recipe's default
        (issue #209). Passed to the recipe as `synth_timeout`. A step the engine times out
        degrades to EMPTY output, which the dispatcher voids into a no-verdict round rather
        than let post a clean-looking PASS. Env fallback: PR_REVIEWER_SYNTHESIZE_TIMEOUT."""
        return self._step_timeout_s("synthesize_timeout_s", "PR_REVIEWER_SYNTHESIZE_TIMEOUT")

    @property
    def verify_timeout_s(self) -> int:
        """Seconds the verify step may run, or 0 for the recipe's default (issue #209).
        Passed to the recipe as `verify_timeout`. A timed-out verify degrades to empty
        output — an unverified/clean verdict — so the dispatcher voids the round instead.
        Env fallback: PR_REVIEWER_VERIFY_TIMEOUT."""
        return self._step_timeout_s("verify_timeout_s", "PR_REVIEWER_VERIFY_TIMEOUT")

    def stage_budget_s(self, stage: str) -> float:
        """Seconds the dispatcher lets panel `stage` run before it cancels the attempt (#397).

        The stage's configured step budget — `finder_timeout_s` for the finders (the
        structural seat included), `synthesize_timeout_s` for synthesize AND report (the
        recipe's `synth_timeout` covers both), `verify_timeout_s` for verify — or the
        recipe's default when that is 0, plus `STAGE_TIMEOUT_GRACE_S` so the engine's own
        cut-off (a degraded step the dispatcher already handles) lands first."""
        configured = {
            "finders": lambda: self.finder_timeout_s,
            "synthesize": lambda: self.synthesize_timeout_s,
            "report": lambda: self.synthesize_timeout_s,
            "verify": lambda: self.verify_timeout_s,
        }.get(stage, lambda: 0)()
        base = configured or _STAGE_DEFAULT_BUDGET_S.get(stage, _STAGE_BUDGET_FALLBACK_S)
        return float(base) + float(STAGE_TIMEOUT_GRACE_S)

    @property
    def round_timeout_s(self) -> float:
        """Backstop for a WHOLE round — every attempt plus the GitHub calls around them —
        for a hang outside the panel runner. Defaults to every attempt's (clamped) budget
        plus ten minutes, so it can never cut a legitimate retry short, and an explicit
        overlay/env value is clamped to `MAX_ROUND_TIMEOUT_S` with a warning (issue #209).
        The computed default is already at or below that ceiling for the shipped config;
        it is capped as a silent backstop only if an operator raised `panel_retries`."""
        cfg = self.cfg
        default = (self.panel_retries + 1) * self.panel_attempt_timeout_s + 600
        if "round_timeout" in cfg:
            return self._clamp_timeout("round_timeout", float(cfg["round_timeout"]), MAX_ROUND_TIMEOUT_S)
        if "PR_REVIEWER_ROUND_TIMEOUT" in os.environ:
            return self._clamp_timeout(
                "round_timeout", float(_env_int("PR_REVIEWER_ROUND_TIMEOUT", int(default))), MAX_ROUND_TIMEOUT_S
            )
        return min(default, float(MAX_ROUND_TIMEOUT_S))

    def _on_in_flight_reclaimed(self, repo: str, pr: int, held_s: float) -> None:
        # Past the round bound, a still-held slot means a round that stopped making
        # progress and never ended — a defect, so make it loud, not just unlocked.
        log.warning(
            "[pr-reviewer] %s#%s: reclaimed an in-flight slot held %.0fs — its round never finished",
            repo,
            pr,
            held_s,
        )
        self.telemetry.emit("in_flight_reclaimed", repo=repo, pr=pr, held_s=round(held_s))

    def rebind_config(self, cfg: dict | None, cfg_provider=None) -> None:
        """Re-point a RUNNING dispatcher at a re-registered config (issue #198).

        The in-flight/cooldown state, the backfill set and the round caps are exactly
        what must survive a config reload — but the boot-derived knobs must not go
        stale next to them: the summon switch, the refutation store (root + TTL) and
        the chokepoint's cooldown are rebuilt from the new config here (review on
        #199, round 1)."""
        from .refutations import LlmRefutationStore, RefutationStore

        self._cfg = cfg or {}
        self._cfg_provider = cfg_provider
        self.refutations = RefutationStore.from_cfg(self._cfg)
        self.llm_refutations = LlmRefutationStore.from_cfg(self._cfg)
        self.summon_enabled = (
            bool(self.cfg["summon"]) if "summon" in self.cfg else _env_bool("PR_REVIEWER_SUMMON", True)
        )
        self.chokepoint.cooldown_s = int(self._cfg.get("cooldown_s") or 30)
        self.chokepoint.in_flight_ttl_s = self.round_timeout_s + 600

    async def _bounded_review(self, repo: str, pr: int, **review_kwargs) -> str:
        """``_review`` under ``round_timeout_s``. The callers hold the chokepoint slot and
        release it in their ``finally``; bounding the round here is what guarantees they
        get there."""
        # A fresh per-round retry tally, set BEFORE the round runs so `_review`'s telemetry and
        # any finder subagent the runner spawns (asyncio copies this context) attribute their
        # model/SDK gateway retries here (issue #209). Reset in `finally`, where the round's end
        # is also the point we re-check the degraded state.
        retries = _RoundRetries()
        token = _CURRENT_ROUND_RETRIES.set(retries)
        bound = asyncio.timeout(self.round_timeout_s)
        try:
            async with bound:
                return await self._review(repo, pr, **review_kwargs)
        except TimeoutError:
            if not bound.expired():
                raise  # a TimeoutError from inside the round is not the round's own bound
            log.warning("[pr-reviewer] %s#%s: round exceeded %gs — cancelled", repo, pr, self.round_timeout_s)
            self.telemetry.emit(
                "drop",
                repo=repo,
                pr=pr,
                reason=DROP_ROUND_TIMEOUT,
                timeout_s=self.round_timeout_s,
                model_retries=retries.count,
            )
            # Tell the operator, not just the log: a round this long means something the
            # panel depends on has stopped answering, and every later round will likely
            # hang the same way. The incident this bound came from went unnoticed for
            # hours precisely because nothing said so.
            await self._escalate(
                f"pr-reviewer: a review round on {repo}#{pr} ran past {self.round_timeout_s:g}s and was "
                f"cancelled — PR is UNREVIEWED. Rounds hanging this long usually mean a dependency "
                f"of the panel (model gateway, workflow runner) has stopped answering.",
                dedup_key=f"pr-reviewer-round-timeout:{repo}#{pr}",
            )
            return f"drop:{DROP_ROUND_TIMEOUT}"
        finally:
            _CURRENT_ROUND_RETRIES.reset(token)
            # The round's end (any outcome) is when we re-check the degraded state, so a
            # transition/escalation is caught even on a round that posted nothing (issue #209).
            self._evaluate_gateway()

    @property
    def supersede_poll_s(self) -> float:
        """Seconds between in-step supersede checks (#258); 0 disables. A check reads
        GitHub only when an event has hinted at a newer head for the PR, or that it closed (#261).
        Clamped to 0..600."""
        raw = self.cfg.get("supersede_poll_s", os.environ.get("PR_REVIEWER_SUPERSEDE_POLL_S", 30))
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 30.0
        return min(600.0, max(0.0, value))

    @property
    def summon_in_flight_grace_s(self) -> float:
        """How long a summon waits for the PR's in-flight slot before dropping (issue #217).

        Covers the sub-second holds — a concurrent webhook that reaffirms or drops — not a
        running round, which takes minutes and still drops the summon. Clamped to 0..120: a
        summon waits while holding a cross-PR panel slot, so this must stay short."""
        raw = self.cfg.get("summon_in_flight_grace_s", os.environ.get("PR_REVIEWER_SUMMON_IN_FLIGHT_GRACE_S", 10))
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 10.0
        return min(120.0, max(0.0, value))

    @property
    def backfill_per_pass(self) -> int:
        """Reviews the sweep may backfill per pass, across all repos — bounds the
        first-pass stampede on a deployment adopting a repo with a PR backlog."""
        cfg = self.cfg
        return (
            int(cfg["backfill_per_pass"])
            if "backfill_per_pass" in cfg
            else _env_int("PR_REVIEWER_BACKFILL_PER_PASS", 2)
        )

    @property
    def max_concurrent_panels(self) -> int:
        """Cross-PR cap on panels running at once, sized so `× 5 finders` stays within
        one gateway lane (#96). Read here so an operator can retune it live, but the
        SEMAPHORE lives at the webhook dispatch layer — `build_routers` sizes one from
        this and injects it as `panel_sem`. Clamped to ≥1: a `Semaphore(0)` would deadlock
        every dispatch, so zero degrades to serial, never to a stall."""
        cfg = self.cfg
        n = (
            int(cfg["max_concurrent_panels"])
            if "max_concurrent_panels" in cfg
            else _env_int("PR_REVIEWER_MAX_CONCURRENT_PANELS", 3)
        )
        return max(1, n)

    @property
    def regate_enabled(self) -> bool:
        """Independent kill switch for the re-gate. Arming a block is the one thing this
        machinery does that can WEDGE someone else's merge, so it needs an off switch
        that doesn't also cost you promotion and backfill — and one that takes effect
        WITHOUT a restart, which is the whole point of #11."""
        cfg = self.cfg
        return bool(cfg["regate"]) if "regate" in cfg else _env_bool("PR_REVIEWER_REGATE", True)

    @property
    def convergence_rounds(self) -> int:
        cfg = self.cfg
        return (
            int(cfg["convergence_rounds"])
            if "convergence_rounds" in cfg
            else _env_int("PR_REVIEWER_CONVERGENCE_ROUNDS", DEFAULT_CONVERGENCE_ROUNDS)
        )

    @property
    def hold_unexplained(self) -> bool:
        cfg = self.cfg
        return (
            bool(cfg["hold_unexplained_clearance"])
            if "hold_unexplained_clearance" in cfg
            else _env_bool("PR_REVIEWER_HOLD_UNEXPLAINED_CLEARANCE", True)
        )

    @property
    def llm_refutation_memory(self) -> bool:
        """Remember LLM-lane claims the verifier refuted and pre-mark a repeat (#207). Off ⇒
        no block reaches the synthesizer, so every mark that still arrives is rejected."""
        cfg = self.cfg
        return (
            bool(cfg["llm_refutation_memory"])
            if "llm_refutation_memory" in cfg
            else _env_bool("PR_REVIEWER_LLM_REFUTATION_MEMORY", True)
        )

    @property
    def grounding_enabled(self) -> bool:
        cfg = self.cfg
        return (
            bool(cfg["evidence_grounding"])
            if "evidence_grounding" in cfg
            else _env_bool("PR_REVIEWER_EVIDENCE_GROUNDING", True)
        )

    @property
    def absence_search_enabled(self) -> bool:
        """Search the head checkout for what an absence claim says is missing (#259)."""
        cfg = self.cfg
        return bool(cfg["absence_search"]) if "absence_search" in cfg else _env_bool("PR_REVIEWER_ABSENCE_SEARCH", True)

    @property
    def evidence_guard_enabled(self) -> bool:
        """Demote a `confirmed` whose note restates the claim, or asserts a declared library's
        behaviour without quoting it (#259)."""
        cfg = self.cfg
        return bool(cfg["evidence_guard"]) if "evidence_guard" in cfg else _env_bool("PR_REVIEWER_EVIDENCE_GUARD", True)

    @property
    def finding_accounting_gate(self) -> str:
        """Which raw-finding-accounting gaps (#329) decide a round: `losses` (default), `all`, `off`.

        `all` is the #329 behaviour: any gap marks the round incomplete and unverified. On 40 live
        structural rounds (2026-11-13) 20 had gaps and none was a lost finding — rows without their
        ids, a verifier not restating synthesis' dispositions, ids copied with a typo, an honest
        structural feature-cap partial — and since `verified=false` sends a head to the unverified
        re-run, which re-runs verify only, every head of a large PR ended "Verifier failed twice"
        with its required check stuck (#354). `losses` splits the gaps (`finding_accounting`):
        integrity gaps (a provable drop, an unexplained move, a flipped or unreasoned disposition,
        stale seeded inputs, …) make the round incomplete AND unverified; a finder lane's coverage
        gap makes it incomplete only; id bookkeeping decides nothing. `off` decides nothing. In
        every mode the trail is still computed, emitted and rendered."""
        cfg = self.cfg
        raw = cfg.get("finding_accounting_gate")
        if raw is None:  # unset, or a blank YAML key: the default, never `off`
            raw = os.environ.get("PR_REVIEWER_FINDING_ACCOUNTING_GATE", "")
        mode = str(raw).strip().lower()
        if mode in ("all", "true", "1", "yes", "on"):
            return "all"
        if mode in ("off", "false", "0", "no"):
            return "off"
        return "losses"

    def _accounting_blocks(self, accounting) -> list[str]:
        """Accounting gaps that make the round incomplete (see `finding_accounting.blocking`)."""
        return _accounting.blocking(accounting, self.finding_accounting_gate)

    def _accounting_unverifies(self, accounting) -> list[str]:
        """The subset that also makes it unverified — never a finder lane's coverage gap, which a
        verify re-run cannot recover (#354)."""
        return _accounting.unverifying(accounting, self.finding_accounting_gate)

    @property
    def epic_attestation(self) -> bool:
        """Review only the residual of an `epic/*` → default-branch PR (see `epic.py`)."""
        cfg = self.cfg
        if "epic_attestation" in cfg:
            return str(cfg["epic_attestation"]).strip().lower() not in ("false", "0", "no", "off")
        return _env_bool("PR_REVIEWER_EPIC_ATTESTATION", True)

    @property
    def incremental_review(self) -> bool:
        """Re-review only what changed since the last round and carry the rest (#313). Off by
        default: off, a round is byte-for-byte today's."""
        cfg = self.cfg
        if "incremental_review" in cfg:
            return str(cfg["incremental_review"]).strip().lower() in ("true", "1", "yes", "on")
        return _env_bool("PR_REVIEWER_INCREMENTAL_REVIEW", False)

    @property
    def incremental_review_repos(self) -> set[str]:
        """The #313 A/B allowlist: the `owner/name` repos `incremental_review` applies to,
        case-folded. Empty (the default): the flag governs every repo, so existing configs
        are unchanged. Read each round, like the flag, so a change needs no restart."""
        cfg = self.cfg
        if "incremental_review_repos" in cfg:
            return _repo_set(cfg["incremental_review_repos"])
        return _repo_set(os.environ.get("PR_REVIEWER_INCREMENTAL_REVIEW_REPOS", ""))

    def incremental_review_for(self, repo: str) -> bool:
        """Whether THIS repo's re-rounds run the #313 incremental path: the flag is on AND
        the allowlist, when non-empty, names the repo. An off-list repo takes exactly the
        flag-off path — `_incremental_plan` returns None before any read."""
        if not self.incremental_review:
            return False
        allowed = self.incremental_review_repos
        return not allowed or str(repo or "").strip().lower() in allowed

    @property
    def deep_finder_model(self) -> str:
        """The model the correctness and removed-behavior lanes run on (#318), e.g.
        `anthropic-oauth:claude-sonnet-5-5`. Empty (the default): the same model as the other
        finders, so the panel is unchanged."""
        cfg = self.cfg
        if "deep_finder_model" in cfg:
            return str(cfg.get("deep_finder_model") or "").strip()
        return os.environ.get("PR_REVIEWER_DEEP_FINDER_MODEL", "").strip()

    @property
    def deep_finder_cooldown_s(self) -> int:
        """How long the deep lanes stay on the default model after failing on theirs (#318)."""
        cfg = self.cfg
        if "deep_finder_cooldown_s" in cfg:
            try:
                return max(0, int(cfg["deep_finder_cooldown_s"]))
            except (TypeError, ValueError):
                return 1800
        return max(0, _env_int("PR_REVIEWER_DEEP_FINDER_COOLDOWN_S", 1800))

    @property
    def reviewers_of_record(self) -> list:
        """PRs another reviewer owns (#318): `[{label, status, grace_s, name}]`. Empty (default):
        Vera reviews every PR herself, as before."""
        from .record import parse_rules

        cfg = self.cfg
        if "reviewers_of_record" in cfg:
            return parse_rules(cfg.get("reviewers_of_record"))
        return parse_rules(os.environ.get("PR_REVIEWER_REVIEWERS_OF_RECORD", ""))

    @property
    def diff_char_budget(self) -> int:
        """The review panel's per-review diff char budget — the size past which the workflow
        engine truncates the base↔head diff (issue #209). Read here only to detect that the
        panel's diff WAS truncated; the truncation itself lives in the engine. Operator-tunable
        so this tracks the deployment's real budget; non-positive disables the check."""
        cfg = self.cfg
        return (
            int(cfg["diff_char_budget"])
            if "diff_char_budget" in cfg
            else _env_int("PR_REVIEWER_DIFF_CHAR_BUDGET", DIFF_CHAR_BUDGET)
        )

    @property
    def max_rounds(self) -> int:
        """Maximum push-triggered panel reviews before the cap suppresses further pushes.
        Zero disables the cap."""
        cfg = self.cfg
        return int(cfg["max_rounds"]) if "max_rounds" in cfg else _env_int("PR_REVIEWER_MAX_ROUNDS", 6)

    @property
    def max_rounds_cooldown_s(self) -> int:
        """Seconds before the max-rounds cap resets without an explicit trigger."""
        cfg = self.cfg
        return (
            int(cfg["max_rounds_cooldown"])
            if "max_rounds_cooldown" in cfg
            else _env_int("PR_REVIEWER_MAX_ROUNDS_COOLDOWN", 7200)
        )

    @property
    def exhaustion_backoff_s(self) -> int:
        """Seconds the sweep waits before backfilling a head that just exhausted (#297).
        Doubles with each further exhaustion of the same head, up to
        `exhaustion_backoff_max_s`. Zero disables the backoff."""
        cfg = self.cfg
        return (
            int(cfg["exhaustion_backoff"])
            if "exhaustion_backoff" in cfg
            else _env_int("PR_REVIEWER_EXHAUSTION_BACKOFF", 900)
        )

    @property
    def exhaustion_backoff_max_s(self) -> int:
        """Ceiling on the doubling backfill backoff for a repeatedly exhausted head (#297)."""
        cfg = self.cfg
        return (
            int(cfg["exhaustion_backoff_max"])
            if "exhaustion_backoff_max" in cfg
            else _env_int("PR_REVIEWER_EXHAUSTION_BACKOFF_MAX", 14400)
        )

    def _note_exhaustion(self, repo: str, pr: int, head: str) -> None:
        """Count an exhaustion of `head`; a new head starts the count over (#297)."""
        key = f"{repo}#{pr}"
        prev = self._exhausted.get(key)
        count = prev[1] + 1 if prev and prev[0] == head else 1
        self._exhausted[key] = (head, count, time.monotonic())

    async def _conclude_panel_incomplete(
        self,
        repo: str,
        pr: int,
        head: str,
        review_check_id: int | None,
        *,
        body: str,
        escalation: str,
        undelivered: list[str],
        attempts: int,
        per_attempt: list[list[dict]],
        size: dict,
        **telemetry_extra: object,
    ) -> str:
        """The #113 incomplete-round ending, shared by every boundary that delivered no
        usable findings payload — an absent stage array, or a verify step that annotated
        none of a non-empty synthesis while the report dropped it (#306). Red check,
        operator escalation, exhaustion telemetry, backoff note: one sequence, so the
        copies cannot drift apart (the #306 copy had already lost the stage-causes tail)."""
        await self._conclude_review_check(
            repo,
            review_check_id,
            FAILURE,
            "QA panel incomplete — no verdict",
            f"{body}\n\n{format_stage_causes(per_attempt)}",
        )
        await self._escalate(
            escalation,
            dedup_key=f"pr-reviewer-incomplete:{repo}#{pr}@{head[:7]}",
            repo=repo,
            pr=pr,
            head_sha=head,
        )
        self.telemetry.emit(
            "exhaustion",
            repo=repo,
            pr=pr,
            sha=head,
            failed=[],
            undelivered=undelivered,
            attempts=attempts,
            causes=per_attempt,
            **telemetry_extra,
            **size,
        )
        self._note_exhaustion(repo, pr, head)
        return "error:panel-incomplete"

    def _exhaustion_backoff_left(self, repo: str, pr: int, head: str) -> float:
        """Seconds before the sweep may backfill `head` again — 0 when it may now (#297).

        A deterministic exhaustion (protoAgent#4505: 14 panels in 3 h, every one refused
        at synthesize) or an hours-long gateway outage (rabbit-hole.io#387: 59) otherwise
        re-panels the same head on every sweep tick. The retry itself is right — outages
        end, and most such heads did get a verdict — so this slows it, never stops it.
        Only the sweep consults it: a push or a summon still runs at once.
        """
        entry = self._exhausted.get(f"{repo}#{pr}")
        base = self.exhaustion_backoff_s
        if not entry or entry[0] != head or base <= 0:
            return 0.0
        _head, count, at = entry
        wait = min(base * 2 ** (count - 1), max(base, self.exhaustion_backoff_max_s))
        return max(0.0, wait - (time.monotonic() - at))

    @property
    def gateway_degraded_retries_5m(self) -> int:
        """Model/SDK retries in the last 5 min ABOVE which the gateway reads as degraded
        (issue #209). Config-first, env fallback, like every other knob here."""
        cfg = self.cfg
        return (
            int(cfg["gateway_degraded_retries_5m"])
            if "gateway_degraded_retries_5m" in cfg
            else _env_int("PR_REVIEWER_GATEWAY_DEGRADED_RETRIES_5M", GATEWAY_DEGRADED_RETRIES_5M)
        )

    @property
    def gateway_degraded_escalate_s(self) -> int:
        """Seconds the gateway must stay degraded before ONE WARNING is logged (issue #209).
        Default 15 min — long enough that a brief burst does not page, short enough that a
        genuine saturation is surfaced while it is still happening."""
        cfg = self.cfg
        return (
            int(cfg["gateway_degraded_escalate_s"])
            if "gateway_degraded_escalate_s" in cfg
            else _env_int("PR_REVIEWER_GATEWAY_DEGRADED_ESCALATE", GATEWAY_DEGRADED_ESCALATE_S)
        )

    def _evaluate_gateway(self) -> bool:
        """Run the degraded state machine against the live retry window: emit a transition event
        on a flip and escalate a sustained episode once (issue #209). Called at each round's end
        and on a /queue read, so a transition is caught promptly; the state machine dedups, so
        neither path spams. Fail-safe to the last known state — gateway telemetry never breaks a
        round."""
        try:
            now = _GATEWAY._clock()
            count = _GATEWAY.retries_5m(now=now)
            return self._gateway_state.evaluate(
                count,
                now=now,
                threshold=self.gateway_degraded_retries_5m,
                escalate_after_s=self.gateway_degraded_escalate_s,
            )
        except Exception:  # noqa: BLE001 — gateway telemetry must never break a round
            log.exception("[pr-reviewer] gateway-degraded evaluation failed")
            return self._gateway_state.degraded

    @property
    def gateway_degraded(self) -> bool:
        """Live gateway-degraded truth for GET /queue (issue #209) — evaluated on read so a
        transition/escalation is caught even between rounds."""
        return self._evaluate_gateway()

    @property
    def gateway_retry_rate_5m(self) -> float:
        """Model/SDK retries per minute over the trailing 5 min — the /queue rate (issue #209)."""
        return round(_GATEWAY.rate_per_min(), 3)

    @staticmethod
    def _round_retries() -> int:
        """This round's model/SDK retry count so far, for the telemetry field (issue #209).
        Zero outside a round (the contextvar is unset)."""
        counter = _CURRENT_ROUND_RETRIES.get()
        return counter.count if counter is not None else 0

    # ── plumbing ──────────────────────────────────────────────────────────────

    async def _invoke_runner(self, runner, recipe, inputs, *, seed_source=None, authored=(), **kwargs):
        """Keep legacy signatures, and bind evidence at every physical runner return.

        `authored` names seeded steps whose text the DISPATCHER wrote (`restate_findings` for the
        prior re-check and the verify re-run). No model run produced them, so the host can never
        link them to a source run and the contract always reads their origin as unknown — on
        mythxengine#953 r3 (2026-11-13) that one gap marked a round "Runner independence
        unverified". Independence is a property of the steps that RUN (the verifier here), and a
        code-built input does not compromise it; so for these steps, and only these, a
        seed-origin gap is not a gap. Any other gap on them still is."""
        if getattr(runner, "_accounting_physical_validation", False):
            return await runner(recipe, inputs, seed_source=seed_source, authored=authored, **kwargs)
        if seed_source and _accepts_keyword(runner, "seed_run_id") and seed_source.get("run_id"):
            kwargs["seed_run_id"] = seed_source["run_id"]
        result = await runner(recipe, inputs, **kwargs)
        gaps = validate_result(result, seed_outputs=kwargs.get("seed_outputs"), seed_source=seed_source)
        for sid in set(authored or ()) & set(gaps):
            if "seed origin" in str(gaps[sid]):
                del gaps[sid]
        receipts = result.get("tool_receipts")
        execution = receipts.get("execution_id") if isinstance(receipts, dict) else None
        # A tracing session is intentionally shared; a physical execution may not be.
        seen = getattr(self, "_context_executions", None)
        if seen is None:
            self._context_executions = seen = {}
        if isinstance(execution, str) and execution:
            if execution in seen:
                gaps["execution"] = "Gap: isolation — stale execution reused by another invocation"
            _remember(seen, execution)
        return {**result, "isolation_gaps": gaps}

    def _runner(self):
        if self._workflow_run is not None:
            return self._workflow_run
        try:
            from runtime.state import STATE

            return STATE.workflow_run
        except Exception:  # noqa: BLE001 — host-free
            return None

    def report_phase(self, phase: str) -> None:
        """Update the phase of the panel this task is running (what `GET /queue` shows). A
        no-op off the `PanelQueue` path — a raw semaphore or `nullcontext` slot has no
        running entry, so the contextvar is None.

        A phase report is also how the slot learns the round actually RAN a panel: the first
        one (line ~2246, unconditional once `_review` clears every drop gate and reaches the
        runner) flips `ran`, which is what lets `_PanelSlot.__aexit__` tell a completed round
        from a slot-held early drop when recording the rolling p50/p90 (issue #209)."""
        entry = _CURRENT_PANEL.get()
        if entry is not None and phase:
            entry.phase = phase
            entry.ran = True

    def _on_panel_step(self, step=None, *args, **kwargs) -> None:
        """Runner step callback → panel phase. Passed to the runner only when its signature
        accepts `on_step` (an older host, and every test fake, does not — so nothing changes
        there). Tolerant of the host's calling convention and swallowing its own errors: this
        is observability, never load-bearing, and must not turn a good panel into a retry."""
        try:
            self.report_phase(_phase_for_step(step))
        except Exception:  # noqa: BLE001 — a phase report must never fail the round
            pass

    async def _escalate(
        self,
        text: str,
        dedup_key: str,
        *,
        repo: str | None = None,
        pr: int | None = None,
        head_sha: str | None = None,
    ) -> None:
        """Operator escalation — inbox when the host offers one, always telemetry.

        When repo/pr/head_sha are given (panel-exhaustion path), also posts a visible
        comment on the PR — fail-open and deduplicated by head SHA.
        """
        self.telemetry.emit("escalation", text=text, dedup_key=dedup_key)
        add = self._inbox_add
        if add is None:
            try:
                from runtime.state import STATE

                add = STATE.inbox_store.add if STATE.inbox_store else None
            except Exception:  # noqa: BLE001
                add = None
        if add:
            try:
                add(text, priority="next", source="pr-reviewer", dedup_key=dedup_key)
            except Exception:  # noqa: BLE001
                log.exception("[pr-reviewer] inbox escalation failed")
        if repo and pr is not None and head_sha:
            await self._post_exhaustion_comment(repo, pr, head_sha)

    async def _post_exhaustion_comment(self, repo: str, pr: int, head_sha: str) -> None:
        """Post a visible exhaustion notice on the PR — fail-open, deduplicated by head SHA."""
        marker = f"<!-- {EXHAUSTION_MARKER} head={head_sha} -->"
        rc, out, _err = await self._run_gh(
            # `| tojson` because a BARE string prints raw, so a body containing
            # newlines spans several lines and stops being one-row-per-line. Objects
            # already print compact; only scalars need the encode.
            ["api", f"repos/{repo}/issues/{pr}/comments", "--paginate", "--jq", ".[] | .body | tojson"]
        )
        if rc == 0:
            bodies = gh_json_rows(out)
            if bodies is not None and any(marker in str(b or "") for b in bodies):
                return
            # unreadable → post anyway (fail-open: a duplicate notice beats silence)
        retries = self.panel_retries + 1
        body = (
            f"⚠️ **QA panel exhausted** — this PR has not been reviewed.\n"
            f"The review panel failed after {retries} attempt(s) on head `{head_sha[:12]}`. No verdict was posted.\n"
            f"A new push will re-trigger the review.\n"
            f"{marker}"
        )
        rc, _out, err = await self._run_gh(
            ["api", f"repos/{repo}/issues/{pr}/comments", "-X", "POST", "-f", f"body={body}"],
            timeout=60,
        )
        if rc != 0:
            log.warning("[pr-reviewer] exhaustion comment on %s#%s failed: %s", repo, pr, err[-300:])

    async def _post_max_rounds_comment(self, repo: str, pr: int) -> None:
        """Post a visible notice that the push-triggered review cap has been hit — fail-open."""
        cooldown_h = self.max_rounds_cooldown_s // 3600
        body = (
            f"🛑 **Review cap reached** — this PR has used its budget of {self.max_rounds} complete "
            f"automated review round(s). Further pushes will not trigger new reviews.\n\n"
            f"The cap resets when:\n"
            f"- The PR is marked **ready-for-review**\n"
            f"- An operator runs `@vera review` (manual summon)\n"
            f"- {cooldown_h} hour(s) elapse since the cap was hit\n\n"
            f"<!-- protoagent-qa-max-rounds repo={repo} pr={pr} -->"
        )
        rc, _out, err = await self._run_gh(
            ["api", f"repos/{repo}/issues/{pr}/comments", "-X", "POST", "-f", f"body={body}"],
            timeout=60,
        )
        if rc != 0:
            log.warning("[pr-reviewer] max-rounds comment on %s#%s failed: %s", repo, pr, err[-300:])

    def _check_viewer_matches(self, author: str) -> None:
        """Warn once when another App's review carries our verdict marker.

        `viewer_login` is unvalidated by construction — it is a string an operator
        typed. A typo does not error; it silently makes the self-authored comparison
        never match, which is precisely the disabled rail this config exists to
        prevent. Our own reviews then arrive under an App (`[bot]`) login that is not
        `viewer_login`, which `_our_reviews` reads as an UNREADABLE history — every
        caller holds — so this line is what tells an operator why. Only an App author is
        considered: a person cannot post as one, so a human quoting a verdict says
        nothing about our login and must not use up this one warning before a real typo.

        Warn, never correct: an operator who set this deliberately (a migration, a
        renamed app) should not have the reviewer quietly overrule them, and being
        wrong in the SAFE direction — comparing against a login that never matches —
        only ever causes held promotions and skipped reviews, not self-approval.
        """
        author = (author or "").strip().lower()
        if not author.endswith("[bot]") or self._viewer_checked or not self._viewer:
            return
        if is_own_login(author, self._viewer):
            return
        self._viewer_checked = True
        log.warning(
            "[pr-reviewer] viewer_login is %r but a marker-bearing review is authored by the app %r — "
            "review history reads as unreadable, so reviews and promotions hold until they agree. If "
            "that app is ours, fix pr_reviewer.viewer_login (the never-review-your-own-PR rail will "
            "not fire either).",
            self._viewer,
            author,
        )
        self.telemetry.emit("viewer-mismatch", configured=self._viewer, actual=author)

    async def _viewer_login(self) -> str:
        """Our own login, cached — ONLY on success.

        Caching `""` on a failed lookup and gating the retry on `is None` meant one
        transient failure permanently disabled the never-review-your-own-PR rail for
        the life of the process: `viewer` stays empty, the self-authored comparison
        never matches, and the reviewer reviews (and, as promotion owner, can
        approve-on-green) its own PRs. Same shape as issue #71 — a failed read cached
        as a definitive answer — so it fails the same way: retry, don't remember it.

        `GET /user` is the WRONG source under GitHub App auth and cannot be made to
        work: an installation token authenticates an installation, not a user, so the
        call 403s every time. A deployment on App auth therefore has no discoverable
        identity, and once the guard started failing closed on that (correctly — it
        cannot rule out self-review) it dropped a large share of its own reviews.
        `viewer_login` is the answer: the App's bot login (`<app-slug>[bot]`) is a
        deployment fact the operator already knows, so it is configured, not probed.
        """
        if not self._viewer:
            # Configured identity first — reliable, and the only option on App auth.
            configured = str(self.cfg.get("viewer_login") or os.environ.get("PR_REVIEWER_VIEWER_LOGIN") or "").strip()
            if configured:
                self._viewer = configured.lower()
                return self._viewer
            rc, out, _err = await self._run_gh(["api", "user", "--jq", ".login"])
            if rc == 0 and out.strip():
                self._viewer = out.strip().lower()
            else:
                return ""  # unknown this pass; the self-authored guard fails CLOSED below
        return self._viewer

    # ── facts (all server-side) ───────────────────────────────────────────────

    async def _pr_facts(self, repo: str, pr: int) -> dict | None:
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}",
                "--jq",
                "{head: .head.sha, base_ref: .base.ref, state: .state, merged: .merged, draft: .draft, locked: .locked, "
                "changed_files: .changed_files, additions: .additions, deletions: .deletions, title: .title, body: .body, "
                "author: .user.login, head_ref: .head.ref, head_repo: .head.repo.full_name, "
                "base_sha: .base.sha, default_branch: .base.repo.default_branch, archived: .base.repo.archived, "
                "labels: [.labels[].name], auto_merge: (.auto_merge != null)}",
            ],
        )
        if rc != 0:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return None

    async def _changed_files(self, repo: str, pr: int) -> list[ChangedFile] | None:
        """Read all paginated paths and selection metadata together; None means no restriction."""
        try:
            rc, out, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/pulls/{pr}/files",
                    "--paginate",
                    "--jq",
                    '.[] | {filename, status, patch_size: ((.patch // "") | length)} | @json',
                ]
            )
            if rc:
                return None
            rows = [json.loads(line) for line in out.splitlines() if line.strip()]
            if any(
                not isinstance(row, dict)
                or not isinstance(row.get("filename"), str)
                or not row["filename"].strip()
                or not isinstance(row.get("status"), str)
                for row in rows
            ):
                return None
            return [ChangedFile(row["filename"], row["status"], int(row["patch_size"])) for row in rows]
        except Exception:
            return None

    async def _changed_paths(self, repo: str, pr: int) -> list[str]:
        return [f.path for f in await self._changed_files(repo, pr) or ()]

    async def _selection_attributes(self, repo: str, head: str) -> str:
        import base64

        try:
            rc, out, _err = await self._run_gh(
                ["api", f"repos/{repo}/contents/.gitattributes?ref={quote(head, safe='')}", "--jq", ".content"]
            )
            return base64.b64decode("".join(out.split()), validate=True).decode("utf-8") if rc == 0 else ""
        except Exception:
            return ""

    @property
    def exclude_paths(self) -> list[str]:
        cfg = self.cfg
        raw = cfg.get("exclude_paths", [])
        return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []

    @property
    def max_patch_chars(self) -> int:
        cfg = self.cfg
        raw = (
            cfg["max_patch_chars"]
            if "max_patch_chars" in cfg
            else _env_int("PR_REVIEWER_MAX_PATCH_CHARS", DEFAULT_MAX_PATCH_CHARS)
        )
        try:
            value = int(raw)
            return value if value > 0 else DEFAULT_MAX_PATCH_CHARS
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_MAX_PATCH_CHARS

    async def _commit_tree(self, repo: str, ref: str) -> str | None:
        """The Git tree SHA of `ref`'s commit — one Merkle root over the WHOLE tree, or None.

        Read PINNED to the SHA the caller passes (`gh` resolves it; the model never supplies
        a ref, ADR 0078). Being a single hash over the entire tree, it is immune to the
        3,000-file `/pulls/{n}/files` truncation the changed-file diff suffers — a change in
        a file past that cap still moves the tree root. Fails CLOSED: non-zero rc or an empty
        read ⇒ None.
        """
        rc, out, _err = await self._run_gh(["api", f"repos/{repo}/commits/{ref}", "--jq", ".commit.tree.sha"])
        tree = out.strip() if rc == 0 else ""
        return tree or None

    async def _merge_base_tree(self, repo: str, base: str, head: str) -> str | None:
        """The tree SHA of the base↔head merge base — the left endpoint of the three-dot
        diff, or None. Derived server-side from the PINNED head SHA, so a push landing after
        the head was resolved cannot move it. Fails CLOSED like `_commit_tree`.
        """
        if not base or not head:
            return None
        rc, out, _err = await self._run_gh(
            ["api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".merge_base_commit.commit.tree.sha"]
        )
        tree = out.strip() if rc == 0 else ""
        return tree or None

    async def _pr_diff_id(self, repo: str, base: str, head: str) -> str | None:
        """Identity of the PR's current review-relevant base↔head diff, or None (issue #91).

        Both endpoints of the three-dot diff are read as Git tree SHAs, PINNED to the
        resolved head — the head tree by its SHA, the merge-base tree derived from that same
        SHA — and folded by `diff_identity`. The identity is stable across a rebase, a
        reworded commit, or a moved-but-identical base (the head SHA changes, the reviewed
        content does not), and it moves the instant any reviewed byte does — INCLUDING a
        dependency the rebase pulled in through the base, which a changed-file-only hash
        could not see (the correctness gap the earlier attempt shipped).

        Fails CLOSED: either tree unreadable ⇒ None (via the helpers and `diff_identity`),
        so the reaffirm short-circuit declines and the normal review runs. It posts nothing
        and never relaxes the SHA-keyed stale-head protections — it only decides whether a
        redundant panel can be skipped.
        """
        head_tree = await self._commit_tree(repo, head)
        if head_tree is None:
            return None
        merge_base_tree = await self._merge_base_tree(repo, base, head)
        return diff_identity(merge_base_tree, head_tree)

    async def _epic_scope(self, repo: str, pr: int, facts: dict, head: str) -> _epic.EpicScope | None:
        """Attribute an `epic/*` → default-branch PR's commits (see `epic.py`), or None.

        None means "review the whole PR as usual" — the feature is off, this is not an epic
        PR, or ANY fact could not be read: a checkout that would not resolve, a git command
        that failed, a `commits/{sha}/pulls` read or a slice's review history that came back
        unreadable. Every one of those fails CLOSED to a full review, never to an attested
        PASS. A slice's verdict is read exactly as the `QA panel` gate reads one: our own
        marker-bearing reviews (`_our_reviews`), folded by `strictest_head_round`.
        """
        if not self.epic_attestation or not _epic.is_epic_pr(facts, repo):
            return None
        epic_ref = str(facts.get("head_ref") or "")

        async def pulls_for(sha: str) -> list[dict]:
            rc, out, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/commits/{sha}/pulls",
                    "--paginate",
                    "--jq",
                    ".[] | {number: .number, merged_at: .merged_at, merge_commit_sha: .merge_commit_sha, "
                    "base: .base.ref, head: .head.sha}",
                ]
            )
            rows = gh_json_rows(out) if rc == 0 else None
            if rows is None:
                raise _epic.AttestationUnavailable(f"commits/{sha[:12]}/pulls unreadable (rc {rc})")
            return [r for r in rows if isinstance(r, dict)]

        async def slice_round(number: int, slice_head: str) -> dict | None:
            reviews = await self._our_reviews(repo, number)
            if reviews is None:
                raise _epic.AttestationUnavailable(f"reviews of slice #{number} unreadable")
            return strictest_head_round(reviews, slice_head)

        try:
            resolve = self._resolve_checkout or _absence.default_resolver({**self.cfg, "absence_search_clone": True})
            checkout = await resolve(repo, head)
            if checkout is None:
                raise _epic.AttestationUnavailable("no checkout of the head")
            from .checkout_cache import _default_run_git

            scope = await _epic.build_scope(
                _default_run_git,
                Path(checkout),
                epic_ref=epic_ref,
                base_ref=str(facts.get("base_ref") or ""),
                base_sha=str(facts.get("base_sha") or ""),
                head=head,
                pulls_for=pulls_for,
                slice_round=slice_round,
                diff_budget=self.diff_char_budget,
            )
        except Exception as exc:  # noqa: BLE001 — any failure ⇒ a full review (fail closed)
            why = str(exc) if isinstance(exc, _epic.AttestationUnavailable) else f"{type(exc).__name__}: {exc}"
            log.warning("[pr-reviewer] epic attestation unavailable on %s#%s (%s); full review", repo, pr, why)
            self.telemetry.emit("epic_attestation", repo=repo, pr=pr, sha=head, outcome="unavailable", why=why[:300])
            return None
        self.telemetry.emit(
            "epic_attestation",
            repo=repo,
            pr=pr,
            sha=head,
            outcome="all-attested" if scope.all_attested else "scoped",
            commits=len(scope.commits),
            attested=len(scope.attested),
            residual=[a.sha[:12] for a in scope.residual] or None,
            diff_truncated=scope.diff_truncated or None,
        )
        return scope

    async def _record_outcome(self, repo: str, pr: int, facts: dict, head: str, *, publish_hold: bool = True):
        """(decision, rule, status description) for a PR a reviewer of record owns (#318), or
        None when no configured rule's label is on the PR. Reads only for a labelled PR."""
        from .record import decide, match

        rules = self.reviewers_of_record
        rule = match(rules, facts.get("labels")) if rules else None
        if rule is None:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/commits/{head}/statuses",
                "--jq",
                f"[.[] | select(.context == {json.dumps(rule.status)})][0] // {{}} | {{state, description, updated_at}}",
            ]
        )
        try:
            row = json.loads(out) if rc == 0 and out.strip() else {}
        except json.JSONDecodeError:
            row = {}
        row = row if isinstance(row, dict) else {}
        state = row.get("state")
        age = None
        if not state and rc == 0:
            rc2, out2, _ = await self._run_gh(["api", f"repos/{repo}/commits/{head}", "--jq", ".commit.committer.date"])
            age = _age_s(out2) if rc2 == 0 else None
        status_age = _age_s(row.get("updated_at"))
        key = f"{repo}#{pr}@{head}"
        now = time.time()
        first_hold = self._record_first_hold.get(key, now)
        # A failed commit-date read must not restart the grace on every sweep.
        effective_age = age if age is not None else max(0, now - first_hold)
        decision = (
            "hold-pending"
            if rc != 0
            else decide(
                state,
                effective_age,
                rule.grace_s,
                status_age_s=status_age,
                pending_grace_s=rule.pending_grace_s,
            )
        )
        if decision.startswith("hold-"):
            self._record_first_hold.setdefault(key, now)
            if len(self._record_first_hold) > 1024:
                for old in list(self._record_first_hold)[:-512]:
                    del self._record_first_hold[old]
            if decision == "hold-failed":
                summary = f"{rule.who} reported failure; its fix round owns this PR"
            elif decision == "hold-pending" and (rc != 0 or status_age is None):
                # Preserve the fail-closed status-read guard; no known expiry to promise.
                summary = f"Waiting for {rule.who} — status age unreadable; checking again next sweep"
            else:
                from datetime import datetime, timezone

                remaining = (
                    rule.pending_grace_s - status_age if decision == "hold-pending" else rule.grace_s - effective_age
                )
                deadline = datetime.fromtimestamp(now + max(0, remaining), timezone.utc).strftime("%H:%M UTC")
                summary = f"Waiting for {rule.who} — falls back to Vera’s panel at {deadline}"
            if publish_hold and not self.shadow:
                await self._publish_qa_check(repo, head, CheckRun(COMPLETED, NEUTRAL, summary, summary))
        # Keep the first observation after fallback too: backfill checks again in _review.
        self.telemetry.emit(
            "reviewer_of_record",
            repo=repo,
            pr=pr,
            sha=head,
            decision=decision,
            record=rule.who,
            status=rule.status,
            head_age_s=age,
            status_age_s=status_age,
        )
        return decision, rule, "status unreadable" if rc != 0 else str(row.get("description") or "")

    async def _post_attested(
        self, repo: str, pr: int, head: str, scope: _epic.EpicScope, history: list[dict], diff_id: str | None
    ) -> str:
        """Post the all-attested PASS through the normal verdict path, so the head carries a
        real marker that every downstream gate reads. Nothing new was judged on this PR, so a
        standing block from an earlier FAIL round here is NOT dismissed (`hold_blocks`)."""
        posted = await self._post_verdict(
            repo,
            pr,
            head,
            PASS,
            [],
            "epic-attestation",
            brief=_epic.render_attested_brief(scope),
            notes=_epic.render_attestation_notes(scope),
            hold_blocks=any(r.get("verdict") == FAIL for r in history),
            diff_id=diff_id,
        )
        return f"attested:{PASS}" if posted else f"error:post-failed:{PASS}"

    def _reaffirm_by_diff(self, repo: str, pr: int, head: str, prior: dict, current_id: str | None) -> str | None:
        """Reuse `prior`'s verdict when the PR's current diff (`current_id`) is byte-identical
        to what that round reviewed, even though the head SHA changed — a rebase, a reworded
        commit, or a moved-but-identical base (issue #91). Returns ``reaffirmed:<verdict>`` or
        None to fall through to a fresh panel.

        A PURE decision over ids the caller already read — it issues no GitHub call. Fails
        CLOSED in every uncertain direction, each telemetered so a reuse that stops is never
        silent: the current diff was unreadable, the prior round stored no identity (an older
        body), or the two differ ⇒ None and the normal review runs. The decision itself posts
        nothing; the caller records a reaffirmed PASS/WARN at the new head
        (`_record_reaffirmed`, issue #135) so the SHA-keyed gate can find it. Only a
        proven-identical diff suppresses the redundant panel.
        """
        if current_id is None:
            self.telemetry.emit(REAFFIRM_MISS, repo=repo, pr=pr, sha=head, reason="diff-unreadable")
            return None
        prior_id = prior.get("diff_id")
        if not prior_id:
            self.telemetry.emit(REAFFIRM_MISS, repo=repo, pr=pr, sha=head, reason="prior-has-no-diff-id")
            return None
        if current_id != prior_id:
            self.telemetry.emit(REAFFIRM_MISS, repo=repo, pr=pr, sha=head, reason="diff-changed")
            return None
        # An INCOMPLETE or UNVERIFIED round is not a verdict worth carrying (#179): a lane was
        # down (or the verifier flaked), the body says "coverage incomplete — the next push
        # re-runs the full panel", and reaffirming it made that promise false — the only way
        # left to earn a complete pass was to change the content hash on purpose. An
        # identical diff earns the identical verdict only when that verdict was earned.
        # Nor is one still carrying a prior blocker/major (#220): a fresh round re-verifies that
        # debt at the new head, and an identical diff would only re-post it unexamined.
        if not prior.get("complete", True) or not prior.get("verified", True) or carried_debt(prior):
            reason = (
                "prior-incomplete"
                if not prior.get("complete", True)
                else "prior-unverified"
                if not prior.get("verified", True)
                else "prior-carried-debt"
            )
            self.telemetry.emit(REAFFIRM_MISS, repo=repo, pr=pr, sha=head, reason=reason)
            return None
        self.telemetry.emit(
            REAFFIRM_DIFF, repo=repo, pr=pr, sha=head, prior_head=prior.get("head"), verdict=prior.get("verdict")
        )
        return f"reaffirmed:{prior['verdict']}"

    async def _record_reaffirmed(self, repo: str, pr: int, head: str, prior: dict, diff_id: str | None) -> None:
        """Record the reaffirmed verdict AT the new head, so the gate can find it (issue #135).

        `_reaffirm_by_diff` rightly refuses to re-spend the panel on a byte-identical diff,
        but it used to leave the new head with NO verdict: the panel would not review it
        (identical diff → reaffirm, every time) and the SHA-keyed gate would not accept the
        old head's — `hold:stale-head` until a push that CHANGED the diff, which a finished
        PR has no honest reason to make. 12 of 23 reaffirmed heads were held that way
        (p50 68 min, max 5.5 h).

        Sound because `diff_identity` folds BOTH tree roots — the merge-base tree and the
        head tree — so an equal identity means the whole reviewed content is byte-identical
        and only commit metadata moved; the verdict asserts nothing the panel did not check.

        Deliberately narrow. Only a PASS/WARN is carried: a reaffirmed FAIL stays as it was
        (no verdict at the new head ⇒ the gate fails closed). An incomplete or unverified
        round never reaches here — `_reaffirm_by_diff` declines it and the panel runs (#179)
        — so a carried verdict is always complete and verified; the flags ride along as a
        record, not a hold. `hold_blocks=True`: nothing new was judged, so this post never dismisses a
        standing block. The marker's `reaffirmed=` keeps it out of the round count.
        """
        verdict = str(prior.get("verdict") or "")
        if verdict not in (PASS, WARN):
            return
        origin = str(prior.get("head") or "")
        brief = (
            f"Reaffirmed from `{origin[:12]}` — this head's base↔head content is byte-identical to what "
            f"that round reviewed (same merge-base tree, same head tree; only commit metadata moved), so "
            f"its **{verdict}** applies unchanged. No panel was spent on this head."
        )
        posted = await self._post_verdict(
            repo,
            pr,
            head,
            verdict,
            [f for f in (prior.get("findings") or []) if isinstance(f, dict)],
            "reaffirmed",
            brief=brief,
            hold_blocks=True,
            complete=bool(prior.get("complete", True)),
            verified=bool(prior.get("verified", True)),
            diff_id=diff_id,
            reaffirmed_from=origin,
        )
        self.telemetry.emit(
            REAFFIRM_RECORDED, repo=repo, pr=pr, sha=head, prior_head=origin, verdict=verdict, posted=posted
        )

    async def _our_reviews(self, repo: str, pr: int) -> list[dict] | None:
        """Our posted reviews (marker-bearing, authored by our own login), oldest→newest:
        [{head, verdict, promoted, state, body, id}].

        **None means the read FAILED — it is not the same as `[]` (this PR has no
        reviews), and callers must not collapse the two** (issue #71). Returning `[]`
        on an unreadable read is a fail-OPEN: `needs_backfill` reads it as "no verdict
        exists" and re-reviews a PR that is already reviewed, which cost two PRs ten
        full panels each on a static head during a GitHub degradation. Every caller
        here decides explicitly, and every one of them fails CLOSED.

        Panel rounds are read ONLY from the reviewer's own reviews. The verdict marker is
        plain text, so a review by another account can carry one too — a human quoting or
        pasting a verdict, say — and such a review is not a panel round and must not count
        as one: not for promotion, re-gating, coverage recovery, or the "already reviewed
        this head" check, all of which read this list. Ours means `is_own_login`: exactly
        our login, never a plain account that shares an App's name. Telling the two apart
        needs our login, so an UNKNOWN login makes the history unreadable (None), the same
        fail-closed answer as a failed reviews read.

        A marker-bearing review by another App (`[bot]`) is different from a person's: a
        person cannot post as an App, so it is almost always OUR reviews under a login
        that is not `viewer_login` (a typo, a renamed app). Skipping those would make every
        head look unreviewed and re-spend the panel on every PR each tick (issue #71's
        failure mode), so that also returns None and warns once. A person's review that
        carries the marker is simply skipped.
        """
        viewer = await self._viewer_login()
        if not viewer:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/reviews",
                "--paginate",
                "--jq",
                # One object per line, NOT `[.[] | …]`: with --paginate the wrapper
                # emits `[…][…]` past 30 reviews and this read — the one everything
                # about review history depends on — went permanently unreadable (#75).
                ".[] | {id: .id, state: .state, body: .body, author: .user.login, submitted_at: .submitted_at}",
            ],
        )
        if rc != 0:
            return None
        rows = gh_json_rows(out)
        if rows is None:
            return None
        ours = []
        not_ours = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            marker = parse_verdict_marker(row.get("body") or "")
            if not marker:
                continue
            author = str(row.get("author") or "").strip().lower()
            if not is_own_login(author, viewer):
                if author.endswith("[bot]"):
                    # Another App carries our marker: most likely our own reviews under a
                    # login that is not `viewer_login`. Unreadable, so every caller holds.
                    self._check_viewer_matches(author)
                    self.telemetry.emit(
                        "reviews-unreadable", repo=repo, pr=pr, why="marker-by-another-app", author=author
                    )
                    return None
                not_ours += 1  # carries the marker, but a person's account wrote it
                continue
            ours.append(
                {
                    **marker,
                    "state": row.get("state", ""),
                    "body": row.get("body") or "",
                    "id": row.get("id"),
                    # When the review posted — the cutoff for counter-evidence intake (#234).
                    "submitted_at": str(row.get("submitted_at") or ""),
                }
            )
        if not_ours:
            self.telemetry.emit("marker_not_ours", repo=repo, pr=pr, skipped=not_ours)
        return ours

    async def _pr_comments(self, repo: str, pr: int) -> list[str]:
        """This PR's issue-comment bodies, oldest→newest — where pause markers live.

        The ONE read here that deliberately fails OPEN, so it is worth being exact
        about what that means rather than leaving it looking like the oversight the
        rest of this file just finished fixing: unreadable ⇒ `[]` ⇒ `is_paused()` is
        False ⇒ we review. During a comments-read failure we can therefore review a PR
        an operator asked quiet for (#28).

        That is the better of two bad options. The alternative — refusing to review
        whenever this read fails — turns any GitHub degradation into a full review
        outage, while the cost here is one unwanted review on one PR: annoying,
        visible, and immediately recoverable by re-pausing. Truncation is handled
        separately: a PARTIAL list could silently drop a late `@vera pause`, so
        `gh_json_rows` returns None on a bad line and that lands here as empty too.
        """
        rc, out, _err = await self._run_gh(
            ["api", f"repos/{repo}/issues/{pr}/comments", "--paginate", "--jq", ".[] | .body | tojson"]
        )
        if rc != 0:
            return []
        rows = gh_json_rows(out)
        return [str(b or "") for b in rows] if rows is not None else []

    async def _finding_sources(
        self, repo: str, pr: int, head: str, findings: list[dict], *, patches_out: dict | None = None
    ) -> dict[str, tuple[str, str | object | None]]:
        """{file: (blob, combined)} for the files the findings cite.

        ``blob`` is the raw file at the reviewed head — used for line-number correction.
        ``combined`` is ``blob + patch`` when the head read SUCCEEDS — used for grounding
        existence checks (a removed-behaviour finding legitimately quotes code the head no
        longer has). When the head file cannot be read, ``combined`` is the ``UNREADABLE``
        sentinel — NOT a patch-only haystack: absence cannot be established against a source
        that was never read, and grounding must treat that as could-not-verify (issue #109),
        never as fabricated evidence that lifts the gate.

        SUCCESS is keyed off ``rc == 0``, not off non-empty output: a zero-byte file at the
        head reads back as empty ``.content`` (``out.strip() == ""``) yet is a genuine,
        successful read of an empty file — its (empty) blob still grounds a fabricated quote
        as absent and downgrades it, so it must NOT be mistaken for an unreadable source.

        The read is PINNED to the immutable head SHA (``ref=<head>``, resolved server-side —
        never a model ref, ADR 0078) against the correct repository over the authenticated
        ``gh`` client. A force-push mid-review can only 404 the orphaned SHA (⇒ UNREADABLE),
        never silently resolve a DIFFERENT head, because we never fall back to the movable
        branch tip (a bare ``contents/{file}``) — a read of another head is not evidence
        about this one (acceptance r1/r6). Path and ref are URL-encoded so a filename with a
        space or a ref with a slash cannot 404 by malformed request.
        """
        import base64

        patches: dict[str, str] = {}
        rc, out, _err = await self._run_gh(
            ["api", f"repos/{repo}/pulls/{pr}/files", "--paginate", "--jq", ".[] | {f: .filename, p: .patch}"]
        )
        if rc == 0:
            # A PR touching 30+ files paginates, and this feeds grounding: a missing
            # patch makes a removed-behaviour finding look unquotable and get
            # downgraded. Fail open (empty patches) exactly as before, never partial.
            for row in gh_json_rows(out) or []:
                if isinstance(row, dict) and row.get("f"):
                    patches[str(row["f"])] = str(row.get("p") or "")
        if patches_out is not None:
            patches_out.update(patches)  # the whole patch, for grounding's related text (#261)
        sources: dict[str, tuple[str, str | object | None]] = {}
        for file in {str(f.get("file") or "") for f in findings if f.get("file")}:
            ref = quote(head, safe="")
            rc, out, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/contents/{quote(file, safe='/')}?ref={ref}",
                    "--jq",
                    '(.encoding // "") + "\\u0000" + (.content // "")',
                ]
            )
            blob = ""
            read_ok = False
            # ``rc == 0`` is a SUCCESSFUL read — INCLUDING a zero-byte file, whose ``.content``
            # is the empty string. Gating ``read_ok`` on non-empty output would misclassify
            # that empty-but-real file as UNREADABLE and PRESERVE an ungrounded blocker/major
            # instead of downgrading a quote genuinely absent from a file we DID read (the
            # issue #109 regression this guard exists for).
            #
            # But an empty ``.content`` is NOT always an empty file. GitHub's Contents API
            # returns ``content: ""`` with ``encoding: "none"`` for a file between 1 and
            # 100 MB — the content is OMITTED, not absent. Reading that as a zero-byte file
            # marked it read_ok and let a real finding in an oversized file be downgraded for
            # "missing" evidence that was never fetched — the exact failure #109 is about,
            # wearing a different hat.
            #
            # ``encoding`` is what separates them: ``base64`` is a real read (including a
            # genuinely empty file), anything else — ``none`` for oversized, or an absent
            # object for a directory / submodule / 404 — is UNREADABLE, so the finding's
            # severity is preserved and the report says the source was unavailable.
            encoding, _, payload = out.partition("\x00")
            if rc == 0 and encoding.strip() == "base64":
                try:
                    blob = base64.b64decode(payload.strip()).decode("utf-8", errors="replace")
                    read_ok = True
                except Exception:  # noqa: BLE001 — an undecodable blob is a failed read
                    blob = ""
            # A successful read grounds against blob + patch; a failed read is UNREADABLE,
            # so a finding quoting real head code is preserved, not downgraded, and the
            # report says the source was unavailable rather than claiming absence.
            combined: str | object = f"{blob}\n{patches.get(file, '')}" if read_ok else UNREADABLE
            sources[file] = (blob, combined)
        return sources

    async def _related_sources(
        self, repo: str, head: str, findings: list[dict], known: dict, tree: set[str] | None = None
    ) -> dict[str, str]:
        """{cited path: text at head} for the files the findings NAME in their own evidence
        (#261) — `tests/conftest.py defines …` — so a quote attributed there is looked for there
        before it is called missing. Each cited name is RESOLVED against the head `tree` first, so
        a bare name (`checks.yml`) is read from where it actually lives
        (`.github/workflows/checks.yml`) and a real quote is not called missing just because the
        evidence omitted the directory (protoAgent#4723). The text is keyed by the cited name so
        `related_text` finds it; a cited name with no file in the tree is dropped, keeping the
        reads inside the repo at the reviewed head (acceptance r4). Pinned to the head like every
        read here; `tree` None falls back to the cited name verbatim. At most `MAX_RELATED_READS`
        distinct files are read a round."""
        import base64

        wanted: dict[str, str] = {}  # cited name → the tree path to READ for it
        for f in findings:
            for cited, path in resolve_cited_paths(f, tree).items():
                if cited not in known:
                    wanted.setdefault(cited, path)
        out: dict[str, str] = {}
        reads: dict[str, str] = {}  # tree path → text, so two names on one file cost one read
        for cited, path in wanted.items():
            if path not in reads:
                if len(reads) >= MAX_RELATED_READS:
                    continue
                rc, raw, _err = await self._run_gh(
                    [
                        "api",
                        f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(head, safe='')}",
                        "--jq",
                        '(.encoding // "") + "\\u0000" + (.content // "")',
                    ]
                )
                encoding, _, payload = raw.partition("\x00")
                if rc != 0 or encoding.strip() != "base64":
                    continue
                try:
                    reads[path] = base64.b64decode(payload.strip()).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001 — an undecodable file grounds nothing
                    continue
            out[cited] = reads[path]
        return out

    async def _head_tree(self, repo: str, head: str) -> set[str] | None:
        """The blob paths in the head commit's tree, or None (unreadable). Read PINNED to the
        resolved head SHA (never a model ref, ADR 0078) via its tree SHA, in ONE recursive
        read — immune to the `/pulls/{n}/files` 3,000-file truncation. Grounds an absence claim
        against what actually exists at head (issue #209).

        Fails OPEN to None: a tree we could not read grounds NO absence claim, so a genuine
        finding is never silently demoted for a read we couldn't make."""
        tree_sha = await self._commit_tree(repo, head)
        if tree_sha is None:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/git/trees/{quote(tree_sha, safe='')}?recursive=1",
                "--jq",
                '.tree[]? | select(.type == "blob") | .path',
            ]
        )
        if rc != 0:
            return None
        paths = {line.strip() for line in out.splitlines() if line.strip()}
        return paths or None

    async def _head_dependencies(self, repo: str, head: str) -> set[str] | None:
        """The dependency names the repo's root manifests declare at the reviewed head (#259),
        or None when none could be read. Pinned to the head SHA like every other read here; a
        manifest that does not exist is simply skipped."""
        import base64

        manifests: dict[str, str] = {}
        for path in MANIFESTS:
            rc, out, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(head, safe='')}",
                    "--jq",
                    '(.encoding // "") + "\\u0000" + (.content // "")',
                ]
            )
            encoding, _, payload = out.partition("\x00")
            if rc != 0 or encoding.strip() != "base64":
                continue
            try:
                manifests[path] = base64.b64decode(payload.strip()).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 — an undecodable manifest declares nothing
                continue
        return parse_dependencies(manifests) if manifests else None

    async def _diff_truncation(self, repo: str, pr: int) -> tuple[bool, list[str]]:
        """Did the reviewed diff exceed the panel's char budget, and which paths did that drop?

        The truncation itself lives in the protoAgent workflow engine (the recipe fetches
        base↔head and trims it to `diff_char_budget`); this replicates the same path-ordered
        budget against the PR's own per-file patch sizes so a round KNOWS what the panel could
        not see. Alphabetically-late files (notably `tests/`) fall off a large diff first
        (issue #209). Fails OPEN to (False, []): an unreadable file list claims no truncation,
        so an absence claim is judged on the tree alone rather than demoted on a guess."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/files",
                "--paginate",
                "--jq",
                '.[] | {f: .filename, n: ((.patch // "") | length)}',
            ]
        )
        if rc != 0:
            return False, []
        sizes = [
            (str(row["f"]), int(row.get("n") or 0))
            for row in (gh_json_rows(out) or [])
            if isinstance(row, dict) and row.get("f")
        ]
        return diff_truncation(sizes, self.diff_char_budget)

    async def _clear_by_evidence(
        self,
        repo: str,
        pr: int,
        head: str,
        priors: list[dict],
        *,
        ranges: dict | None,
        since_ranges: dict[str, dict | None] | None,
    ) -> tuple[list[dict], list[dict]]:
        """(still unaccounted, cleared as fixed-by-evidence) — issue #196.

        A prior is cleared only when ALL of these hold, each fail-closed on its own:
        the delta since the head it was raised at (`since_ranges[since]`, else `ranges`)
        is readable AND touches the flagged line; the cited file was READ at `head`
        (`UNREADABLE` keeps the carry, issue #109); the prior quotes checkable code; and
        every quote is absent from the file at head PLUS the PR's patch for it. A
        removed-behaviour prior stays grounded through the patch's `-` lines and carries.
        """
        candidates: list[int] = []
        for i, prior in enumerate(priors):
            proof = (since_ranges or {}).get(str(prior.get("since") or ""))
            if proof is None:
                proof = ranges
            if proof is None:
                continue
            if in_delta({"file": prior.get("file"), "line": prior.get("line")}, proof):
                candidates.append(i)
        if not candidates:
            return list(priors), []
        raw = await self._finding_sources(repo, pr, head, [priors[i] for i in candidates])
        kept: list[dict] = []
        cleared: list[dict] = []
        for i, prior in enumerate(priors):
            if i not in candidates:
                kept.append(prior)
                continue
            combined = raw.get(str(prior.get("file") or ""), ("", None))[1]
            if combined is None or combined is UNREADABLE or not isinstance(combined, str):
                kept.append(prior)
                continue
            grounded, _missing = ground_finding(prior, combined)
            (kept if grounded else cleared).append(prior)
        return kept, cleared

    async def _since_ranges(self, repo: str, history: list[dict], head: str) -> dict[str, dict | None]:
        """`{raised-at head: delta from it to `head`}` for the carried findings of the last
        substantive round (issue #131), so a `fixed` on a finding carried across rounds is
        checked against everything pushed since it was RAISED. Only heads older than the
        prior round's are fetched — that one is `ranges` already — and at most
        `SINCE_RANGES_LIMIT` compares are spent; an unread head falls back to `ranges`."""
        carried = next((r for r in reversed(history) if r.get("findings")), None)
        if carried is None:
            return {}
        # A finding with no `since` was raised by this round itself (`unaccounted_priors`
        # stamps it the same way) — which is older than the prior round when the rounds
        # after it raised nothing.
        raised_at = (
            str(f.get("since") or carried.get("head") or "") for f in carried["findings"] if isinstance(f, dict)
        )
        heads = [h for h in dict.fromkeys(raised_at) if h and h != history[-1].get("head")]
        return {h: await self._delta_ranges(repo, h, head) for h in heads[:SINCE_RANGES_LIMIT]}

    async def _pr_hunk_ranges(self, repo: str, pr: int) -> dict | None:
        """The PR's own base→head changed lines per file (head-side, context-padded), or None.

        What structural scoping (#232) reads: the same `/files` patches the panel's diff is cut
        from, through the same `delta_ranges` the convergence and fixed-proof rules use. None on
        any unreadable page — scoping then stands down and every finding keeps gating."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/files",
                "--paginate",
                "--jq",
                ".[] | {filename: .filename, patch: .patch}",
            ]
        )
        if rc != 0:
            return None
        rows = gh_json_rows(out)
        if not rows:
            return None
        return delta_ranges([r for r in rows if isinstance(r, dict)])

    async def _delta_ranges(self, repo: str, base: str, head: str) -> dict | None:
        """Line ranges that moved between two reviewed heads, or None (unreadable).

        None is load-bearing: `converge` grants no relief without a readable delta, so
        a failed compare costs a round of churn, never a laundered verdict.
        """
        if not base or not head or base == head:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{base}...{head}",
                "--jq",
                "[.files[]? | {filename: .filename, patch: .patch}]",
            ],
        )
        if rc != 0:
            return None
        try:
            files = json.loads(out)
        except json.JSONDecodeError:
            return None
        return delta_ranges(files) if isinstance(files, list) else None

    # ── LLM-lane refutation memory (#207) ───────────────────────────────────────

    async def _refuted_before_input(
        self, repo: str, head: str, facts: dict, paths
    ) -> tuple[str, dict[str, list[tuple[int, int]]] | None]:
        """(the `<refuted_before>` block, the PR's changed ranges) — ("", None) when the memory
        is off, holds nothing for the files this PR changes, or the diff is unreadable. The
        compare is only spent when there is something to show; never raises."""
        try:
            if not self.llm_refutation_memory:
                return "", None
            changed = list(paths or [])
            changed_files = {_norm_ref_path(p) for p in changed}
            if not any(_norm_ref_path(e.get("file")) in changed_files for e in self.llm_refutations.entries(repo)):
                return "", None
            ranges = await self._delta_ranges(repo, str(facts.get("base_ref") or ""), head)
            return render_refuted_before(remembered_for(self.llm_refutations, repo, changed, ranges)), ranges
        except Exception:  # noqa: BLE001 — a memory read must never fail the round
            log.exception("[pr-reviewer] %s refuted-before input failed", repo)
            return "", None

    def _settle_refuted_before(
        self, repo: str, pr: int, head: str, round_number: int, steps: dict, reported: list[dict], ranges
    ) -> tuple[list[dict], list[dict]]:
        """Grant or refuse every `refuted-before` mark the panel made (#207) → (reported,
        relieved). A refused mark leaves its finding live and unverified. Telemetered either
        way, per lane, so the eval can count the verify rounds the memory saved."""
        marks = refuted_before_marks(
            str(steps.get("synthesize") or ""), str(steps.get("verify") or ""), str(steps.get("report") or "")
        )
        verified = self._parse_findings(str(steps.get("verify") or "")) if marks else []
        kept, relieved, rejected = settle_refuted_before(
            reported, marks, self.llm_refutations, repo, ranges, verified=verified
        )
        if relieved or rejected:
            lanes: dict[str, int] = {}
            for r in relieved:
                lanes[r["lane"]] = lanes.get(r["lane"], 0) + 1
            self.telemetry.emit(
                "refuted_before",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                count=len(relieved),
                lanes=lanes,
                rejected=[
                    {"file": str(f.get("file") or ""), "line": f.get("line"), "why": f.get("why")} for f in rejected
                ],
                findings=[{k: r[k] for k in ("file", "line", "lane", "refuted_before")} for r in relieved],
            )
        return kept, relieved

    def _verified_rows(self, steps: dict, reported: list[dict]) -> list[dict]:
        """The rows a refutation memory learns from: the verify step's annotated array — the
        only place a `refuted` row survives, because the report is told to drop them (#238) —
        plus the report's own rows. Fails closed: a verify step that did not parse adds
        nothing, so a parse miss can only make the memory forget less, never invent."""
        return [*self._parse_findings(str((steps or {}).get("verify") or "")), *(reported or [])]

    async def _structural_refutations(self, repo: str, pr: int, steps: dict, reported: list[dict]) -> list[dict]:
        """The refuted `source: protopatch` rows the structural store may learn from (#238):
        read from the verify step, minus anything scoped `nearby` (#232) or not provably on a
        line this PR changed. Fails closed — an unreadable diff, or any error, records nothing."""
        try:
            rows = [
                f
                for f in self._verified_rows(steps, reported)
                if str(f.get("source") or "").strip().lower() == "protopatch"
                and str(f.get("verdict") or "").strip().lower() == "refuted"
            ]
            if not rows:
                return []
            return structural_refutations_in_change(rows, await self._pr_hunk_ranges(repo, pr))
        except Exception:  # noqa: BLE001 — memory is best-effort; a miss records nothing
            log.exception("[pr-reviewer] %s#%s structural refutation read failed", repo, pr)
            return []

    async def _remember_llm_refutations(
        self, repo: str, pr: int, head: str, steps: dict, reported: list[dict], ours: list[dict] | None
    ) -> None:
        """After a round posts: remember the LLM-lane claims its verifier refuted, forget the
        ones it confirmed, and harvest any of our reviews an operator dismissed (#207). The
        verify step's array is the source — the report is told to drop refuted rows. Never
        raises: losing memory must not lose the review."""
        if not self.llm_refutation_memory:
            return
        try:
            verified = self._verified_rows(steps, reported)
            remembered, forgotten = self.llm_refutations.observe(repo, verified, pr=pr, head=head)
            dismissed = await self._harvest_dismissals(repo, pr, ours)
            if remembered or forgotten or dismissed:
                self.telemetry.emit(
                    "llm_refutations",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    remembered=remembered,
                    forgotten=forgotten,
                    dismissed=dismissed,
                )
        except Exception:  # noqa: BLE001 — memory is best-effort
            log.exception("[pr-reviewer] %s#%s LLM refutation memory update failed", repo, pr)

    async def _harvest_dismissals(self, repo: str, pr: int, ours: list[dict] | None) -> int:
        """Our reviews an OPERATOR dismissed → their LLM findings remembered as refuted. Our
        own `_dismiss_stale_blocks` dismisses reviews too, so the dismisser is read from the
        timeline and must not be us; an unreadable timeline harvests nothing this round."""
        pending = [
            r
            for r in ours or []
            if str(r.get("state") or "").upper() == "DISMISSED"
            and r.get("id") is not None
            and not self.llm_refutations.harvested(repo, r["id"])
        ]
        if not pending:
            return 0
        viewer = await self._viewer_login()
        if not viewer:
            return 0
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/issues/{pr}/timeline",
                "--paginate",
                "--jq",
                '.[] | select(.event == "review_dismissed") | {actor: .actor.login, review_id: .dismissed_review.review_id}',
            ],
        )
        rows = gh_json_rows(out) if rc == 0 else None
        if rows is None:
            return 0
        by_review = {str(r.get("review_id")): str(r.get("actor") or "") for r in rows if isinstance(r, dict)}
        added = 0
        for review in pending:
            actor = by_review.get(str(review["id"]))
            if actor is None:
                continue  # not on the timeline yet — try again next round
            findings: list[dict] = []
            if actor and not is_own_login(actor.lower(), viewer):
                from .verdicts import read_findings_record

                findings, _recorded = read_findings_record(str(review.get("body") or ""))
            dismissed_head = str(review.get("head") or "")
            added += self.llm_refutations.record_dismissal(repo, review["id"], findings, pr=pr, head=dismissed_head)
            # Structural (`source: protopatch`) findings go to the structural store the
            # structural pass pre-marks from — the LLM store only remembers LLM-lane findings,
            # so a dismissed structural finding used to return regardless (protoAgent#4581 sat
            # blocked on `config.py:418` through an operator's out-of-scope call, #300). The LLM
            # store's harvested-reviews ledger (checked above) gates both, so each review is
            # recorded once across the two stores.
            added += self.refutations.record_dismissal(repo, findings, pr=pr, head=dismissed_head)
        return added

    async def _checks_state(self, repo: str, sha: str) -> str | None:
        """'green' | 'pending' | 'failed' | None(unreadable). NO check runs at all →
        'no-checks' (terminal by definition, but NEVER green — Quinn's allChecksGreen
        fails closed on empty; a checkless repo never auto-promotes)."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/commits/{sha}/check-runs",
                "--paginate",
                "--jq",
                # Not `[…]`: a commit with 30+ check runs paginates, and a truncated
                # read here decides PROMOTION — dropping the one pending or failed run
                # on page 2 reads as all-green (#75).
                ".check_runs[] | {status: .status, conclusion: .conclusion, name: .name}",
            ],
        )
        if rc != 0:
            return None
        runs = gh_json_rows(out)
        if runs is None:
            return None  # unreadable ⇒ checks-unknown, which holds promotion
        # Our OWN check runs are not among the checks we are waiting on. Both the
        # promotion gate's `QA panel` and the dispatch lifecycle's `protoReview` (#95) sit
        # `in_progress` until we conclude them, so counting either makes this read
        # "pending" forever: the panel would hold on checks-pending, never clear, and
        # never conclude its own check (and a FAIL would post as a comment, not a block).
        # A gate deadlocked on itself.
        runs = [r for r in runs if r.get("name") not in OUR_CHECK_NAMES]
        if not runs:
            return "no-checks"
        if any(r.get("status") in _NON_TERMINAL for r in runs):
            return "pending"
        if all((r.get("conclusion") or "") in _GREEN for r in runs):
            return "green"
        return "failed"

    async def _unresolved_threads(self, repo: str, pr: int) -> int | None:
        """Unresolved-thread count for the promotion gate — paginated in threads.py.

        This is the query the gate reads. `fetch_threads` (the panel's context block)
        is a DIFFERENT query that was truncated the same way; paginating that one alone
        looks like a fix and leaves the gate still counting only the first hundred.
        """
        from .threads import count_unresolved_threads

        return await count_unresolved_threads(self._run_gh, repo, pr)

    async def _panel_owned_unresolved(self, repo: str, pr: int) -> int | None:
        """How many UNRESOLVED review threads the PANEL itself raised, or None when the
        threads (or our own identity) cannot be read.

        Server-authoritative and author-based: a thread is the panel's iff its ROOT comment
        was written by our own bot login. Threads other reviewers opened are external —
        they hold PROMOTION (fail-closed, via the total count) but are not the panel's
        findings, so they must not fail or misattribute the `QA panel` check (issue #105).

        None is load-bearing: it means "ownership unknown", which the check maps to a HOLD,
        never a failure. We never claim a thread as ours on an unreadable identity or an
        unreadable thread list — the safe direction is to say nothing, not to fail.
        """
        viewer = await self._viewer_login()
        if not viewer:
            return None  # we don't know who we are ⇒ cannot claim any thread as the panel's
        from .threads import fetch_threads

        try:
            nodes = await fetch_threads(self._run_gh, repo, pr)
        except Exception:  # noqa: BLE001 — an unreadable thread list is "unknown", never a failure
            log.exception("[pr-reviewer] thread-ownership fetch failed on %s#%s", repo, pr)
            return None
        if nodes is None:
            return None
        owned = 0
        for t in nodes:
            if not isinstance(t, dict) or t.get("isResolved"):
                continue
            comments = (t.get("comments") or {}).get("nodes") or []
            root = next((c for c in comments if isinstance(c, dict)), None)
            author = str(((root or {}).get("author") or {}).get("login") or "").strip().lower()
            if is_own_login(author, viewer):
                owned += 1
        return owned

    async def _counter_evidence_block(self, repo: str, pr: int, head: str, facts: dict, ours: list[dict]) -> str:
        """The `<author_counter_evidence>` block for a re-review of an already-reviewed head,
        or "" (issue #234). Telemetered as `counter_evidence` (count, chars) either way.

        Top-level PR comments never reached the panel, so a dispute posted as one (the SDK's
        reachability audits on mythxengine-sdk#409) was invisible to the very re-review it was
        summoned for. Taken: comments posted after the newest panel round on this head, by the
        PR author or by a user GitHub says has write/maintain/admin — never ours, never a bare
        summon. An enhancement, never a gate: any unreadable read ⇒ "" and the round runs.
        """
        from . import counter_evidence as ce

        rounds_here = [r for r in ours if not r.get("promoted") and r.get("head") == head]
        since = str(rounds_here[-1].get("submitted_at") or "") if rounds_here else ""
        stats: dict = {"count": 0, "chars": 0}
        block = ""
        try:
            viewer = await self._viewer_login()
            rc, out, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/issues/{pr}/comments",
                    "--paginate",
                    "--jq",
                    ".[] | {id: .id, url: .html_url, author: .user.login, created_at: .created_at, body: .body}",
                ]
            )
            rows = gh_json_rows(out) if rc == 0 else None
            pool = (
                ce.candidates(
                    rows,
                    since=since,
                    bot_login=viewer or "",
                    handles=[
                        str(self.cfg.get("summon_handle") or "vera"),
                        viewer or "",
                        (viewer or "").removesuffix("[bot]"),
                    ],
                    is_own_login=is_own_login,
                )
                if rows is not None and viewer
                else None
            )
            if pool is None:
                stats["reason"] = "unreadable" if rows is None or not viewer else "no-cutoff"
            else:
                pr_author = str(facts.get("author") or "")
                trusted: set[str] = set()
                others = list(dict.fromkeys(str(c.get("author") or "") for c in pool))
                # Only well-formed logins reach the permission URL; anything else is untrusted.
                others = [a for a in others if a.lower() != pr_author.lower() and ce.valid_login(a)]
                others = others[: ce.MAX_PERMISSION_LOOKUPS]
                for login in others:
                    rc, out, _err = await self._run_gh(
                        ["api", f"repos/{repo}/collaborators/{login}/permission", "--jq", ".permission"], timeout=20
                    )
                    if rc == 0 and out.strip().lower() in ce.TRUSTED_PERMISSIONS:
                        trusted.add(login)
                chosen = ce.select(pool, pr_author=pr_author, trusted=trusted)
                block, count = ce.render(chosen, pr_author=pr_author)
                stats.update(count=count, chars=len(block), considered=len(pool))
        except Exception:  # noqa: BLE001 — counter-evidence never blocks a review
            log.exception("[pr-reviewer] counter-evidence read failed on %s#%s", repo, pr)
            block, stats = "", {"count": 0, "chars": 0, "reason": "error"}
        self.telemetry.emit("counter_evidence", repo=repo, pr=pr, sha=head, **stats)
        return block

    async def _existing_threads_block(self, repo: str, pr: int) -> str:
        """The rendered <pr_review_threads> block, or "" (unreadable/none — the
        recipe default "(none)" applies; thread awareness never blocks a review)."""
        from .threads import fetch_threads, render_threads_block

        try:
            nodes = await fetch_threads(self._run_gh, repo, pr)
        except Exception:  # noqa: BLE001
            log.exception("[pr-reviewer] existing-threads fetch failed on %s#%s", repo, pr)
            return ""
        return render_threads_block(nodes) if nodes else ""

    # ── the review path ───────────────────────────────────────────────────────

    def _hint_ended(self, repo: str, pr: int) -> None:
        """Note that a `closed` event arrived for this PR while a round may be running (#261)."""
        self._ended_hint[f"{repo}#{pr}"] = None
        if len(self._ended_hint) > 1024:
            self._ended_hint = dict.fromkeys(list(self._ended_hint)[-512:])

    def _hint_newer_head(self, repo: str, pr: int, head: str) -> None:
        """Note that an event named `head` for this PR while a round may be running (#245).
        Only a hint: the round confirms against GitHub before it stops anything."""
        self._newer_head_hint[f"{repo}#{pr}"] = head
        if len(self._newer_head_hint) > 1024:
            self._newer_head_hint = dict(list(self._newer_head_hint.items())[-512:])

    async def _review_in_slot(self, repo: str, pr: int, sha: str, **review_kwargs) -> str:
        """`_bounded_review` for a caller holding the chokepoint slot at `sha`, plus the
        superseded-round handoff (issue #245).

        A round cancelled because the PR moved past its head returns `drop:superseded`. The
        new head's own event was dropped `in-flight` while that round ran, so nothing else
        would review it until the sweep's backfill. The slot passes straight to it instead:
        the new head is ADMITTED before the old head's slot is released, so the PR is never
        without a live slot between the two rounds. That gap would be a promotion window
        (`_round_in_flight`, #217) and a backfill race. The new round reuses the caller's
        panel-queue slot rather than queueing again behind other PRs: it is the review the
        cancelled round was holding the slot for.

        If another round already holds the new head (a backfill admitted past us, #209), the
        handoff stops and that round reviews it. The caller still releases `sha`; this
        releases any head it handed off to.
        """
        key = f"{repo}#{pr}"
        held = sha
        try:
            outcome = await self._bounded_review(repo, pr, **review_kwargs)
            for _ in range(MAX_SUPERSEDE_HANDOFFS):
                new = self._superseded_to.pop(key, None)
                if outcome != f"drop:{DROP_SUPERSEDED}" or not new:
                    break
                if new != held:
                    decision = self.chokepoint.admit(repo, pr, new, bypass_cooldown=True, supersede_stale=True)
                    if decision != "accept":
                        self.telemetry.emit(
                            "drop", repo=repo, pr=pr, sha=new, reason=decision, action="superseded-handoff"
                        )
                        break
                    if held != sha:
                        self.chokepoint.done(repo, pr, held)  # the new head's slot is already held
                    held = new
                self.telemetry.emit("superseded_handoff", repo=repo, pr=pr, sha=new)
                outcome = await self._bounded_review(repo, pr, **review_kwargs)
            return outcome
        finally:
            self._superseded_to.pop(key, None)
            if held != sha:
                self.chokepoint.done(repo, pr, held)

    def _watch_step(self, watch: _RoundWatch, step=None, *args, **kwargs) -> None:
        """The `on_step` callback for a watched round: report the phase as before, then, at a
        boundary worth it, schedule the supersede check (#245). Synchronous like the host's
        callback; the head read runs as its own task. Never raises into the host.

        A host event dict is read by its `step_id` (its `str()` carries the step's whole
        output on an `end` event, which must not decide the phase), and a finder lane's
        start/end is recorded on the watch so a cut finders stage knows which lanes answered
        (#400)."""
        try:
            sid, event, output = _step_event(step, kwargs)
        except Exception:  # noqa: BLE001 — a malformed event must never fail the round
            sid, event, output = "", "", None
        if isinstance(step, dict):
            step = sid
        self._on_panel_step(step, *args, **kwargs)
        try:
            if sid.startswith(FINDER_STEP_PREFIX):
                if output is not None:
                    watch.finished[sid] = output
                elif event != "end":
                    watch.started.add(sid)
            phase = _phase_for_step(step)
            watch.phase = phase
            self._arm_stage_watchdog(watch, _stage_for_phase(phase))
            hinted = self._newer_head_hint.get(f"{watch.repo}#{watch.pr}") not in (None, watch.head)
            if (
                watch.checking
                or watch.superseded_by
                or watch.closed
                or (phase not in _SUPERSEDE_CHECK_PHASES and not hinted)
            ):
                return
            watch.checking = True
            watch.check = asyncio.get_running_loop().create_task(self._check_superseded(watch))
        except Exception:  # noqa: BLE001 — a supersede check must never fail the round
            watch.checking = False

    async def _on_stage_timeout(
        self,
        repo: str,
        pr: int,
        head: str,
        watch: _RoundWatch,
        attempt: int,
        last: bool,
        review_check_id: int | None,
    ) -> str | None:
        """An attempt the stage watchdog cancelled (#397). Not the last attempt ⇒ a
        `panel_retry` naming the stage, and None so the loop retries. The last ⇒ the review
        check concludes FAILURE titled with the stage, the operator is told which stage hung
        and that the PR is UNREVIEWED, and NO verdict is posted (a timed-out critical stage
        never yields one — #209); returns `error:stage-timeout`."""
        timeout = watch.stage_timeout
        stage, seconds = (timeout.stage, timeout.seconds) if timeout else (watch.stage or "unknown", 0.0)
        log.warning(
            "[pr-reviewer] %s#%s: panel stage %s ran past %gs (attempt %s) — attempt cancelled",
            repo,
            pr,
            stage,
            seconds,
            attempt,
        )
        if not last:
            self.telemetry.emit(
                "panel_retry",
                repo=repo,
                pr=pr,
                sha=head,
                attempt=attempt,
                crashed=f"stage-timeout:{stage}",
                stage=stage,
                timeout_s=seconds,
                model_retries=self._round_retries(),
            )
            return None
        self.telemetry.emit(
            "stage_timeout",
            repo=repo,
            pr=pr,
            sha=head,
            attempt=attempt,
            stage=stage,
            timeout_s=seconds,
            model_retries=self._round_retries(),
        )
        await self._conclude_review_check(
            repo,
            review_check_id,
            FAILURE,
            f"QA panel stage `{stage}` timed out — no verdict",
            f"The review panel's `{stage}` stage on head `{head[:12]}` ran past {seconds:g}s without "
            f"answering and was cancelled after {attempt} attempt(s). No verdict was posted; a stage "
            f"hanging like this usually means a panel dependency (model gateway, workflow runner) has "
            f"stopped answering. Fix it, then push or comment `@vera review` to re-trigger the review.",
        )
        await self._escalate(
            f"pr-reviewer: panel stage `{stage}` hung on {repo}#{pr} — ran past {seconds:g}s on "
            f"{attempt} attempt(s) and was cancelled; no verdict posted, PR is UNREVIEWED. A stage "
            f"hanging this long usually means a dependency of the panel (model gateway, workflow "
            f"runner) has stopped answering.",
            dedup_key=f"pr-reviewer-stage-timeout:{repo}#{pr}@{head[:7]}",
            repo=repo,
            pr=pr,
            head_sha=head,
        )
        return "error:stage-timeout"

    async def _continue_past_hung_finders(
        self,
        runner,
        recipe: str,
        inputs: dict,
        watch: _RoundWatch,
        step_kwargs: dict,
        deadline: float | None,
        *,
        repo: str,
        pr: int,
        head: str,
        attempt: int,
    ) -> dict | None:
        """A finders stage the watchdog cut while some lanes had answered (#400): finish the
        round on those lanes instead of discarding them.

        The cancelled run's own result never comes back, so the lanes' outputs are the ones the
        host reported on their `end` events. They are seeded into a re-run (`seed_outputs`,
        protoAgent#3571) together with a Gap for every lane that never answered, so the runner
        only dispatches synthesize → verify → report. That continuation runs as the attempt's
        task — the stage watchdog and the supersede poll watch it — and inside what is left
        of the attempt's `panel_attempt_timeout_s` (the round bound wraps it too). The hung
        lanes come back `degraded`, with `stage_timeout_gaps` naming the stage, the budget and
        the suspected dependency for the review's coverage gaps.

        None — the caller takes the #397 path (retry, or no verdict) — when the stage was not
        `finders`, no finder lane finished, every lane finished (the hang was not a lane's),
        the runner cannot take `seed_outputs`, or the continuation itself failed, crashed or
        timed out. A continuation the watchdog cut leaves ITS stage on `watch.stage_timeout`,
        so a hung synthesize/verify/report is named as such and still never yields a verdict
        (#209); any other failure restores the finders timeout."""
        timeout = watch.stage_timeout
        if timeout is None or timeout.stage != "finders":
            return None
        finished = {s: out for s, out in watch.finished.items() if s.startswith(FINDER_STEP_PREFIX)}
        started = set(watch.started)
        lanes = {*started, *finished}
        if recipe == "code-review-structural":
            lanes.update(_accounting.LANES)
        hung = sorted(s for s in lanes if s not in finished)
        if not finished or not hung or not _accepts_keyword(runner, "seed_outputs"):
            return None
        why = {s: _hung_lane_why(timeout.stage, timeout.seconds, s in started) for s in hung}
        seeds = {
            **finished,
            **{
                s: f"Gap: step {s} exceeded its {timeout.seconds:g}s time budget — {why[s]}.\n\n```json\n[]\n```"
                for s in hung
            },
        }
        extra = {"fresh_inventory": hung} if getattr(runner, "_accounting_physical_validation", False) else {}
        log.warning(
            "[pr-reviewer] %s#%s: finders stage ran past %gs with %s unanswered — continuing on %s",
            repo,
            pr,
            timeout.seconds,
            ", ".join(hung),
            ", ".join(sorted(finished)),
        )
        watch.reset_stage()
        try:
            async with asyncio.timeout_at(deadline):
                watch.task = asyncio.ensure_future(
                    self._invoke_runner(
                        runner, recipe, inputs, seed_outputs=seeds, authored=set(hung), **extra, **step_kwargs
                    )
                )
                self._arm_supersede_poll(watch, self.supersede_poll_s)
                # Seeded finders are never dispatched, so the next stage is synthesize; its
                # clock starts now in case the host stalls before reporting it.
                self._arm_stage_watchdog(watch, "synthesize")
                try:
                    again = await watch.task
                finally:
                    if watch.poll is not None:
                        watch.poll.cancel()
                        watch.poll = None
                    if watch.stage_timer is not None:
                        watch.stage_timer.cancel()
                        watch.stage_timer = None
                    await _settle_attempt(watch.task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if (watch.superseded_by is None and watch.closed is None and watch.stage_timeout is None) or (
                current is not None and current.cancelling()
            ):
                raise  # the round itself is being cancelled (round timeout, shutdown)
            again = None
        except Exception as exc:  # noqa: BLE001 — the attempt deadline's TimeoutError included
            log.warning("[pr-reviewer] %s#%s: finders continuation failed (%s: %s)", repo, pr, type(exc).__name__, exc)
            again = None
        if watch.check is not None and not watch.check.done():
            await asyncio.wait({watch.check})
        if again is not None and watch.stage_timeout is None and not again.get("failed"):
            self.telemetry.emit(
                "stage_timeout_degraded",
                repo=repo,
                pr=pr,
                sha=head,
                stage=timeout.stage,
                lanes=hung,
                timeout_s=timeout.seconds,
                attempt=attempt,
                finished=sorted(finished),
            )
            steps = again.get("steps") if isinstance(again.get("steps"), dict) else {}
            return {
                **again,
                "steps": {**seeds, **steps},
                "degraded": [
                    *(again.get("degraded") or []),
                    *(s for s in hung if s not in (again.get("degraded") or [])),
                ],
                "stage_timeout_gaps": why,
            }
        if watch.stage_timeout is None:
            watch.stage_timeout = timeout
        return None

    def _arm_stage_watchdog(self, watch: _RoundWatch, stage: str) -> None:
        """Time the stage the host just reported (#397). A NEW stage records its start and
        re-arms the timer at that stage's budget (`stage_budget_s`); another step of the
        same stage (the parallel finders) leaves the running clock alone. When the timer
        fires on a still-running attempt it cancels the attempt — `watch.task`, as the
        supersede check does, never the round — and records which stage hung, so the
        attempt loop retries or concludes it as a named stage timeout. Never raises."""
        try:
            if watch.stage_timeout is not None or stage == watch.stage:
                return
            loop = asyncio.get_running_loop()
            if watch.stage_timer is not None:
                watch.stage_timer.cancel()
            budget = self.stage_budget_s(stage)
            watch.stage, watch.stage_started = stage, loop.time()

            def fire() -> None:
                watch.stage_timer = None
                task = watch.task
                if watch.stage != stage or task is None or task.done():
                    return
                if watch.superseded_by is not None or watch.closed:
                    return  # already being cancelled for a reason of its own
                watch.stage_timeout = StageTimeout(stage, budget)
                task.cancel()

            watch.stage_timer = loop.call_later(budget, fire)
        except Exception:  # noqa: BLE001 — the watchdog must never fail the round
            log.warning("[pr-reviewer] stage watchdog not armed on %s#%s", watch.repo, watch.pr, exc_info=True)

    def _arm_supersede_poll(self, watch: _RoundWatch, interval_s: float) -> None:
        """Check for a superseded head INSIDE a long step, not only at its boundary (#258).

        A step boundary can be 20+ minutes away when a finder is slow: on data-plugin#1 the
        old round stopped at 07:57 although its head was superseded at 07:45. Every
        `interval_s`, IF an event has hinted that a different head exists for this PR, this
        runs the same fail-closed check the boundary runs. Without a hint it reads nothing,
        so a PR nobody pushed to costs no GitHub calls. It also covers a host that never
        calls `on_step`.

        A loop timer (`call_later`), not a sleeping task. There is nothing to cancel and
        await, and nothing can spin if `asyncio.sleep` misbehaves. `_review` cancels the
        handle when the attempt ends. The check runs as `watch.check`, so a runner that
        finishes while the read is out still sees the answer (`_review` waits for it).
        """
        if interval_s <= 0:
            return
        key = f"{watch.repo}#{watch.pr}"
        loop = asyncio.get_running_loop()

        def tick() -> None:
            watch.poll = loop.call_later(interval_s, tick)  # re-arm first: a failure below never stops it
            try:
                hint = self._newer_head_hint.get(key)
                newer = bool(hint) and hint != watch.head
                ended = key in self._ended_hint  # a `closed` event: did it merge mid-step? (#261)
                if not (newer or ended) or watch.checking or watch.superseded_by is not None or watch.closed:
                    return
                if watch.task is None or watch.task.done():
                    return
                watch.checking = True
                watch.check = loop.create_task(self._check_superseded(watch))
            except Exception:  # noqa: BLE001 — a supersede poll must never fail the round
                watch.checking = False

        watch.poll = loop.call_later(interval_s, tick)

    async def _check_superseded(self, watch: _RoundWatch) -> None:
        """Cancel the round's running attempt if the PR's head has moved past it (#245).

        Fail-closed in the sense that matters for a cancel: an unreadable head, or a closed /
        draft PR, cancels NOTHING, and the round carries on exactly as before (#211 still
        keeps a superseded verdict off the new head at post time). Only a readable head that
        differs from the round's head stops it."""
        try:
            facts = await self._pr_facts(watch.repo, watch.pr)
            if ended := pr_ended(facts):
                # Merged or closed before the expensive tail (#261): nothing this round can
                # post is wanted. A READABLE closed state only; an unreadable PR stops nothing.
                watch.closed = ended
                task = watch.task
                if task is not None and not task.done():
                    task.cancel()
                return
            current = str((facts or {}).get("head") or "")
            if not current or current == watch.head or ineligible_reason(facts):
                return
            # Record the supersede even if the attempt finished while we were reading: its
            # result is still a superseded head's. The round waits for this check before
            # using a result (`_review`), so it sees the mark, posts nothing and hands off.
            # Returning early here used to let it post on the old head (as #211's
            # non-blocking comment) and leave the new head to the sweep's backfill.
            watch.superseded_by = current
            task = watch.task
            if task is not None and not task.done():
                task.cancel()
        except Exception:  # noqa: BLE001
            log.warning("[pr-reviewer] supersede check failed on %s#%s", watch.repo, watch.pr, exc_info=True)
        finally:
            watch.checking = False

    async def handle_pr_event(self, repo: str, pr: int, head_sha: str, action: str) -> str:
        """Webhook/manual entry. Returns 'reviewed:<verdict>' or a typed drop/outcome."""
        # A draft→ready conversion resets the max-rounds cap before any other gate so
        # the fresh-open review proceeds even if the PR was flood-capped while in draft.
        if action == "ready_for_review":
            self._round_cap.pop(f"{repo}#{pr}", None)
        if action not in DISPATCH_ACTIONS:
            # A close is not a dispatch, but it is the last event this head will ever get:
            # give a still-waiting `QA panel` run its terminal state now (#153). Behind the
            # same allowlist gate as everything else — no GitHub call for an unmanaged repo.
            if action == "closed" and not (bad_repo(repo) or (self.repos and repo not in self.repos)):
                self._hint_ended(repo, pr)
                if head_sha:
                    await self._publish_qa_check(repo, head_sha, closed_run(), only_if_open=True)
            self.telemetry.emit("drop", repo=repo, pr=pr, reason="not-a-dispatch-action", action=action)
            return "drop:not-a-dispatch-action"
        if bad_repo(repo) or (self.repos and repo not in self.repos):
            # The allowlist gate runs BEFORE any GitHub call — an unmanaged repo must
            # not trigger PR lookups on our credentials (Quinn's gate ordering).
            self.telemetry.emit("drop", repo=repo, pr=pr, reason="unlisted-repo")
            return "drop:unlisted-repo"
        # Max-rounds cap: suppress push-triggered reviews after the limit, before the
        # chokepoint so the in-flight slot is never consumed for a capped drop.
        cap_key = f"{repo}#{pr}"
        if cap_key in self._round_cap:
            cap_age = time.monotonic() - self._round_cap[cap_key]
            if cap_age < self.max_rounds_cooldown_s:
                self.telemetry.emit("drop", repo=repo, pr=pr, sha=head_sha, reason="max-rounds-capped")
                return "drop:max-rounds-capped"
            del self._round_cap[cap_key]  # cooldown elapsed — let the next push through
        decision = self.chokepoint.admit(repo, pr, head_sha)
        if decision != "accept":
            if decision == DROP_IN_FLIGHT and head_sha:
                # A push for this PR while a round runs (#245): the running round checks the
                # PR's head at its next step boundary and, if it was superseded, hands its
                # slot to this head instead of finishing a verdict nobody can use.
                self._hint_newer_head(repo, pr, head_sha)
            self.telemetry.emit("drop", repo=repo, pr=pr, sha=head_sha, reason=decision)
            return f"drop:{decision}"
        try:
            outcome = await self._review_in_slot(repo, pr, head_sha, push_triggered=True)
        finally:
            self.chokepoint.done(repo, pr, head_sha)
        self._refresh_after_round(repo, pr, outcome)
        return outcome

    async def handle_summon(self, repo: str, pr: int, actor: str) -> str:
        """An operator asked for a review (issue #28). Same panel, two differences.

        A summon bypasses the COOLDOWN (that exists to eat webhook bursts; a human who
        typed a command is not a burst) and the REAFFIRM short-circuit (an unchanged head
        with a posted verdict normally reaffirms without re-spending the panel — but
        `@vera review` on an unchanged head is precisely the "I think you got this wrong"
        case, and reaffirming it would answer the question with the answer under dispute).

        Everything else is unchanged: allowlist, eligibility, self-authored, in-flight,
        confinement, grounding, fail-closed exhaustion.
        """
        if bad_repo(repo) or (self.repos and repo not in self.repos):
            self.telemetry.emit("drop", repo=repo, pr=pr, reason="unlisted-repo", summon=actor)
            return "drop:unlisted-repo"
        # Key the in-flight slot by the head the summon actually reviews, resolved
        # server-side (ADR 0078 — never a model ref). The slot map is keyed by commit now
        # (#209): a placeholder like `summon-{pr}` matches no real head, so a `supersede_stale`
        # backfill would read the summon's head as SUPERSEDED and run a second panel on it —
        # which the in-flight guard exists to forbid. `_review` re-resolves the head for the
        # panel; the same webhook-vs-resolved skew already lives in `handle_pr_event`. Falls
        # back to the sentinel only when the head is unreadable, in which case `_review` drops
        # on eligibility and no real panel runs against a resolvable head anyway.
        facts = await self._pr_facts(repo, pr)
        slot_sha = (str(facts.get("head") or "") if facts else "") or f"summon-{pr}"
        decision = self.chokepoint.admit(repo, pr, slot_sha, bypass_cooldown=True)
        # A short grace on `in-flight` (issue #217). The slot is taken by every path that
        # passes the chokepoint, including the ones that hold it for under a second and
        # never run a panel: a `ready_for_review` / `synchronize` that reaffirms or drops.
        # Marking a PR ready and then typing `@vera review` delivers both events together,
        # and on mythxengine-sdk#409 the webhook's reaffirm held the slot for the 0.3s the
        # summon needed — the summon dropped as `in-flight` with no round running, nine
        # minutes after the last one finished. A slot that frees within the grace was one
        # of those; a real round still holds it after, and the summon drops as before.
        deadline = time.monotonic() + self.summon_in_flight_grace_s
        while decision == DROP_IN_FLIGHT and time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            decision = self.chokepoint.admit(repo, pr, slot_sha, bypass_cooldown=True)
        if decision != "accept":
            self.telemetry.emit("drop", repo=repo, pr=pr, reason=decision, summon=actor)
            return f"drop:{decision}"
        self.telemetry.emit("summon", repo=repo, pr=pr, actor=actor)
        # A manual summon resets the max-rounds cap — "I think you got this wrong" must
        # override the flood guard, and the operator has implicitly acknowledged the cost.
        self._round_cap.pop(f"{repo}#{pr}", None)
        try:
            outcome = await self._review_in_slot(repo, pr, slot_sha, force=True)
        finally:
            self.chokepoint.done(repo, pr, slot_sha)
        self._refresh_after_round(repo, pr, outcome)
        return outcome

    async def _review(self, repo: str, pr: int, *, force: bool = False, push_triggered: bool = False) -> str:
        started = time.monotonic()
        facts = await self._pr_facts(repo, pr)
        # `locked` matters as much as closed/draft: GitHub refuses a review on a locked
        # conversation with `422 lock prevents review`, so the panel would run in full
        # and the verdict be discarded at the post. Two dependabot PRs auto-locked this
        # way burned a panel every ~7 minutes indefinitely (issue #78) — the sweep saw
        # no verdict, backfilled, and posted into the same lock forever. Cheapest fix is
        # not to start: never review what cannot receive a review.
        why = ineligible_reason(facts)
        if why:
            # `why` alongside the reason: four different conditions used to arrive here
            # as one opaque `pr-not-eligible`, so a PR being skipped told you nothing
            # about whether that was correct.
            self.telemetry.emit(
                "drop", repo=repo, pr=pr, reason=DROP_PR_NOT_ELIGIBLE, why=why, model_retries=self._round_retries()
            )
            return f"drop:{DROP_PR_NOT_ELIGIBLE}"
        viewer = await self._viewer_login()
        author = str(facts.get("author") or "").lower()
        allow_self = bool(self.cfg.get("allow_self_review", False))
        if not viewer and not allow_self:
            # We do not know who we are, so we cannot rule out that this PR is ours.
            # Reviewing it risks self-review — and, as promotion owner, self-approval.
            # Skipping costs one pass, which the sweep retries with a fresh lookup.
            # LOUD, because on App auth this is not transient: `gh api user` can never
            # succeed, so every eligible PR drops here until `viewer_login` is set.
            log.warning(
                "[pr-reviewer] identity unknown — dropping %s#%s rather than risk self-review. "
                "On GitHub App auth set pr_reviewer.viewer_login (or PR_REVIEWER_VIEWER_LOGIN) "
                "to the app's bot login, e.g. 'myapp[bot]'.",
                repo,
                pr,
            )
            self.telemetry.emit(
                "drop", repo=repo, pr=pr, reason=DROP_VIEWER_UNKNOWN, model_retries=self._round_retries()
            )
            return f"drop:{DROP_VIEWER_UNKNOWN}"
        if (
            viewer
            and not allow_self
            # Deliberately broader than `is_own_login`: this rail errs toward NOT reviewing.
            # Matching a plain account that shares our App's name only skips that PR; a
            # narrower match could let a misconfigured login review its own PR.
            and (author == viewer or author.removesuffix("[bot]") == viewer.removesuffix("[bot]"))
        ):
            self.telemetry.emit(
                "drop", repo=repo, pr=pr, reason=DROP_SELF_AUTHORED, author=author, model_retries=self._round_retries()
            )
            return f"drop:{DROP_SELF_AUTHORED}"

        head = str(facts["head"])
        # GitHub has already refused this exact verdict post more than once for a reason
        # that will not change on its own (issue #78). Running the panel again produces a
        # verdict with nowhere to go. `force` (an operator summon) overrides — asking
        # explicitly is a reason to try once more.
        if not force and self._post_failures.get(f"{repo}#{pr}@{head}", 0) >= POST_MAX_FAILURES:
            self.telemetry.emit(
                "drop", repo=repo, pr=pr, sha=head, reason=DROP_POST_REFUSED, model_retries=self._round_retries()
            )
            return f"drop:{DROP_POST_REFUSED}"
        if not force and self.summon_enabled:
            # An operator asked for quiet (issue #28). Push-triggered review stops; an
            # explicit `@vera review` still runs, because "stop reviewing every push" and
            # "never look at this again" are different requests.
            from .summon import is_paused

            if is_paused(await self._pr_comments(repo, pr)):
                self.telemetry.emit(
                    "drop", repo=repo, pr=pr, sha=head, reason=DROP_PAUSED, model_retries=self._round_retries()
                )
                return f"drop:{DROP_PAUSED}"
        changed_files = await self._changed_files(repo, pr)
        paths = [f.path for f in changed_files or ()]
        # The PR's size rides on the dispatch / reviewed / exhaustion rows: a PR too large for
        # the lanes' budgets exhausts on every head (issue #116), and a "too large" threshold
        # can only be measured, not guessed — nothing recorded size against outcome before.
        size = {
            "changed_files": int(facts.get("changed_files") or len(paths)),
            "lines_changed": int(facts.get("additions") or 0) + int(facts.get("deletions") or 0),
        }
        fires, reasons = structural_trigger(**size, changed_paths=paths)
        recipe = "code-review-structural" if fires else "code-review"
        # What in-diff confinement holds findings to — the PR's changed paths, or for an epic
        # reviewed by its residual only, the residual commits' paths.
        confine_paths = paths

        ours = await self._our_reviews(repo, pr)
        if ours is None:
            # Blind on our own history, and EVERY downstream decision here reads it:
            # the reaffirm short-circuit below sees no verdict at this head and spends
            # the panel again, and `round_number` resets to 1 so the max-rounds cap and
            # the convergence rule both disarm. That combination is what posted ten
            # CHANGES_REQUESTED on one static head (issue #71). Drop instead — the
            # sweep's backfill re-reaches this PR once the read recovers.
            self.telemetry.emit(
                "drop", repo=repo, pr=pr, sha=head, reason=DROP_REVIEWS_UNREADABLE, model_retries=self._round_retries()
            )
            return f"drop:{DROP_REVIEWS_UNREADABLE}"
        # ROUNDS, not reviews (issue #23): promotion bodies carry our marker and no
        # findings, so `ours[-1]` after an approve-on-green was an empty recall — the
        # delta re-review silently degraded to a cold one, which is what kept #88
        # rediscovering the same surface. `panel_rounds` also folds a re-gate's
        # verbatim re-post back into the head it belongs to.
        verdicts = panel_rounds(ours)
        # A verdict carried to this head by an earlier reaffirm (#135) counts here — that is
        # what stops it being re-posted on every later event — but not as a round below.
        current = next((r for r in reversed(verdicts) if r["head"] == head), None)
        if current and not force:  # `force` = an operator summon disputing this verdict
            # Unchanged head with a posted verdict — reaffirm, don't re-spend the panel.
            self.telemetry.emit(REAFFIRM_HEAD, repo=repo, pr=pr, sha=head, verdict=current["verdict"])
            return f"reaffirmed:{current['verdict']}"
        history = spent_rounds(verdicts)
        # The identity of the base↔head content this event would have the panel review —
        # read ONCE, pinned to the resolved head SHA (issue #91). It serves two ends: the
        # byte-identical-diff reaffirm just below, and the marker stamp further down, so a
        # LATER rebase can reaffirm against THIS round. A summon still computes it for the
        # stamp but never reuses a verdict from it — `force` means the operator is disputing.
        diff_id = await self._pr_diff_id(repo, str(facts.get("base_ref") or ""), head)
        if not force:
            # A PR another reviewer owns (#318): mirror its verdict, hold for it, or review
            # it ourselves once it has plainly not reviewed this head. A summon always runs.
            record = await self._record_outcome(repo, pr, facts, head)
            if record is not None:
                decision, rule, desc = record
                if decision == "pass":
                    from .record import attested_brief

                    posted = await self._post_verdict(
                        repo,
                        pr,
                        head,
                        PASS,
                        [],
                        "reviewer-of-record",
                        brief=attested_brief(rule, head, desc),
                        hold_blocks=any(r.get("verdict") == FAIL for r in history),
                        diff_id=diff_id,
                    )
                    return f"attested:{PASS}" if posted else f"error:post-failed:{PASS}"
                if decision != "review-fallback":
                    return f"hold:reviewer-of-record-{decision.removeprefix('hold-')}"
        if history and not force:
            # A new head SHA whose base↔head diff is byte-identical to the most recent round
            # reaffirms that verdict without re-spending the panel — a rebase, a reworded
            # commit, or a moved-but-identical base. Fails closed to a fresh review when the
            # identity is unreadable, absent on the prior round, or different.
            reaffirmed = self._reaffirm_by_diff(repo, pr, head, history[-1], diff_id)
            if reaffirmed is not None:
                await self._record_reaffirmed(repo, pr, head, history[-1], diff_id)
                return reaffirmed
        # Epic attestation: an `epic/*` → default-branch PR whose every commit was already
        # reviewed in a slice PR (or is a clean base sync) gets a PASS without a panel; one
        # with residual commits gets the panel over the residual diff only. `force` (an
        # operator disputing the verdict) always reviews the whole PR.
        epic_scope = None if force else await self._epic_scope(repo, pr, facts, head)
        if epic_scope is not None and epic_scope.all_attested:
            return await self._post_attested(repo, pr, head, epic_scope, history, diff_id)
        if epic_scope is not None:
            # Only the structural recipe declares `review_scope` (the core four-finder one lives
            # in protoAgent), so a scoped epic review always runs it.
            recipe = "code-review-structural"
            reasons = [*reasons, f"epic residual: {len(epic_scope.residual)} commit(s)"]
            confine_paths = epic_scope.residual_paths
        prior = history[-1] if history else None
        round_number = len(history) + 1
        # Max-rounds cap: arm on the first push-triggered review that exceeds the limit so
        # the panel is never spent — post the notice once, then drop all subsequent pushes.
        # Backfill and summon calls pass push_triggered=False and are always exempt.
        # The budget counts complete rounds (#130): see `round_cap_reached`.
        if push_triggered and round_cap_reached(history, self.max_rounds):
            cap_key = f"{repo}#{pr}"
            self._round_cap[cap_key] = time.monotonic()
            if len(self._round_cap) > 1024:
                self._round_cap = dict(list(self._round_cap.items())[-512:])
            await self._post_max_rounds_comment(repo, pr)
            self.telemetry.emit(
                "drop",
                repo=repo,
                pr=pr,
                sha=head,
                reason="max-rounds-capped",
                round=round_number,
                model_retries=self._round_retries(),
            )
            return "drop:max-rounds-capped"
        prior_findings = json.dumps(prior["findings"]) if prior and prior["findings"] else ""
        prior_requests = render_prior_requests(history)
        # Incremental re-review (#313). None when the flag is off, and every line below then
        # runs exactly as before. A SCOPED plan narrows the panel to the files that changed
        # since the last round (plus their dependents) and carries that round's findings on
        # the rest. A full plan only adds telemetry.
        inc = await self._incremental_plan(
            repo, pr, facts, head, history, ours, recipe, epic=epic_scope is not None, force=force
        )
        inc_scoped = inc is not None and inc.scoped
        if inc is not None:
            self.telemetry.emit(
                "incremental_scope",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                mode=inc.label(),
                prior_head=inc.prior_head or None,
                in_scope=dict(list(inc.in_scope.items())[:50]) or None,
                files_carried=len(inc.carried_files) if inc_scoped else None,
                carried=len(inc.carried) if inc_scoped else None,
                carried_dropped=len(inc.carried_dropped) if inc_scoped else None,
            )
        if inc_scoped:
            # The panel dispositions only the priors on files it reviews. Priors on carried files
            # are carried by the dispatcher below, verbatim. An empty list is still passed ("[]"),
            # so a re-round never reads the recipe's "first review of this PR" default.
            prior_findings = json.dumps(inc.scoped_priors)

        runner = self._runner()
        if runner is None:
            self.telemetry.emit("drop", repo=repo, pr=pr, reason=DROP_NO_RUNNER, model_retries=self._round_retries())
            return f"drop:{DROP_NO_RUNNER}"
        runner = _in_review_session(runner, repo, pr, head)
        if recipe == "code-review-structural" and _accepts_keyword(runner, "seed_outputs"):
            runner = _accounting_runner(runner, invoke=self._invoke_runner)
        self.telemetry.emit(
            "dispatch",
            repo=repo,
            pr=pr,
            sha=head,
            recipe=recipe,
            trigger_reasons=reasons,
            delta=bool(prior_findings),
            round=round_number,
            **size,
        )
        # Open the `protoReview` check the moment we commit to a panel — every drop/skip
        # gate is already behind us (r5), so this fires for exactly the reviews that run
        # (r1). The id threads through to `_post_verdict` / the exhaustion path, whichever
        # concludes it. Keyed on the SERVER-resolved head, never the webhook's `head_sha`.
        review_check_id = await self._start_review_check(repo, head)
        # The gate says "reviewing" from the same moment (#268), so a required `QA panel`
        # is visibly pending rather than absent. Promotion-owner only, like every other
        # `QA panel` write: a shadow repo must never get a gate nobody concludes.
        if self.promotion_owner and not self.shadow:
            await self._publish_qa_check(repo, head, reviewing_run(), never_reopen=True)
        # Server-resolved refs ride along: finders pin code reads to the head SHA
        # and policy-doc reads to the base ref (a PR must not rewrite the rules it
        # is judged by). A host recipe without these declared just ignores them.
        inputs = {
            "pr": str(pr),
            "repo": repo,
            "head_sha": head,
            "base_ref": str(facts.get("base_ref") or ""),
        }
        rules_paths = [p for p in confine_paths if not inc_scoped or p in inc.in_scope]
        rules_block = await self._review_rules_block(repo, pr, inputs["base_ref"], rules_paths)
        if rules_block:
            inputs["review_rules"] = rules_block
        if epic_scope is not None:
            inputs["review_scope"] = _epic.render_scope_block(epic_scope)
        # The structural pass is reached through a tool the model calls with (pr, repo) only, so its
        # half of the residual scope goes server-side, keyed by this head (#273). Set or CLEARED on
        # every round: a forced or non-epic round at the same head must plan the whole diff.
        set_structural_scope(repo, pr, head, epic_scope.residual_paths if epic_scope is not None else None)
        # Bind this PR to the round's repo (#279) so the structural tool, if the model omits
        # `repo`, resolves to it and never to a stray default_repo pointing at another repo.
        set_bound_repo(repo, pr)
        # The lanes' repo search (#311) reads THIS head, and its checkout starts building now.
        _repo_search.bind_review(repo, pr, head, self.cfg)
        if inc_scoped:
            # The scope rides the recipe's existing `review_scope` input, which every finder and
            # the synthesizer read. The structural pass plans only the in-scope files.
            residual = await self._residual_patches(repo, inc.prior_head, head)
            inputs["review_scope"] = _inc.render_scope_block(inc, round_number, residual, self.diff_char_budget)
            set_structural_scope(repo, pr, head, sorted(inc.in_scope))
        # One result per round feeds the recipe and the published exclusion record.
        # Keep paths/confine_paths intact: exclusion is neither a lane gap nor confinement.
        file_selection = select_files(
            changed_files or (),
            extra_exclude_globs=self.exclude_paths,
            max_patch_chars=self.max_patch_chars,
            gitattributes=await self._selection_attributes(repo, head) if changed_files else "",
        )
        selected = selected_paths(file_selection)
        if changed_files is not None:
            inputs["selected_paths"] = json.dumps(selected)
            structural_paths = set(selected)
            if epic_scope is not None:
                structural_paths.intersection_update(epic_scope.residual_paths)
            if inc_scoped:
                structural_paths.intersection_update(inc.in_scope)
            if selection_record(file_selection):
                set_structural_scope(repo, pr, head, sorted(structural_paths))
        if self.finder_timeout_s:
            inputs["finder_timeout"] = self.finder_timeout_s  # else the recipe's default (#93)
        if self.synthesize_timeout_s:
            inputs["synth_timeout"] = self.synthesize_timeout_s  # else the recipe's default (#209)
        if self.verify_timeout_s:
            inputs["verify_timeout"] = self.verify_timeout_s  # else the recipe's default (#209)
        if prior_findings:
            inputs["prior_findings"] = prior_findings
        if prior_requests:
            # The panel's own request history — a change it demanded is verified as
            # implemented, not re-litigated as a novel unrequested delta (issue #23).
            inputs["prior_requests"] = prior_requests
            inputs["review_round"] = str(round_number)
        threads_block = await self._existing_threads_block(repo, pr)
        if threads_block:
            inputs["existing_threads"] = threads_block
        if current is not None:
            # A re-review of a head that already has a round (#234): what the author or a
            # maintainer posted since, as untrusted claims for the panel to check.
            counter_block = await self._counter_evidence_block(repo, pr, head, facts, ours)
            if counter_block:
                inputs["author_counter_evidence"] = counter_block
        # The PR's text as it reads now (#291): a finding about the title or description is
        # checked against it, so a corrected description can clear a `fixed-unproven` prior.
        description_block = render_pr_description(facts.get("title"), facts.get("body"))
        if description_block:
            inputs["pr_description"] = description_block
        # Claims this repo already refuted (#207), for the synthesizer to mark rather than
        # the verifier to re-check. `pr_ranges` is what decides, after the run, whether a
        # mark holds; None (no memory, or an unreadable diff) ⇒ no mark can hold.
        refuted_block, pr_ranges = await self._refuted_before_input(repo, head, facts, paths)
        if refuted_block:
            inputs["refuted_before"] = refuted_block
        # D3 spells the caller's options as "retry or escalate to the operator" — a
        # partial panel still never synthesizes a verdict, we just don't give up on
        # the FIRST failure. Retries re-run the whole recipe (the runner's unit of
        # work); the panel is deterministic in its inputs, so a rerun is a fresh
        # draw against whatever starved the failed step.
        result: dict = {}
        failed: list = []
        # The opening phase the /queue endpoint shows for this panel; a cooperating host
        # then narrows it per step via `on_step`, an older host stays on this.
        self.report_phase("structural" if recipe == "code-review-structural" else "finders")
        # Fine-grained phase reporting rides the runner ONLY when it declares `on_step`
        # (protoAgent's engine does; a test fake / older host does not, so this stays {}).
        if self._newer_head_hint.get(f"{repo}#{pr}") == head:
            self._newer_head_hint.pop(f"{repo}#{pr}", None)  # this round IS the newer head
        # The round opened on an OPEN PR, so a `closed` hint from before it (a close, then a
        # reopen) is stale. One that arrives from here on is this round's to act on (#261).
        self._ended_hint.pop(f"{repo}#{pr}", None)
        watch = _RoundWatch(repo, pr, head)
        step_kwargs = (
            {"on_step": functools.partial(self._watch_step, watch)} if _accepts_keyword(runner, "on_step") else {}
        )
        # Stage boundaries whose findings payload never arrived (#113). An ABSENT array is
        # not an empty one, and parsing it as `[]` is what posted a clean PASS beneath a
        # verify note saying the findings may have been lost. It is handled like a failed
        # step: this loop is the natural retry point (a rerun is a fresh draw against
        # whatever starved the stage), and a round that still delivers nothing ends with
        # NO verdict below — never one that reads as clean.
        undelivered: list[str] = []
        per_attempt: list[list[dict]] = []
        for attempt in range(1, self.panel_retries + 2):
            last = attempt == self.panel_retries + 1
            per_attempt.append([])  # Preserve attempt numbers when a runner crashes before returning.
            # Per attempt, so a breaker the last attempt tripped moves this one to the default
            # model, and a config change takes effect on the next round with no restart (#318).
            deep_model = self._deep_lanes.apply(self.deep_finder_model)
            # Bounded: a hung attempt must end as a failed attempt (retried, then reported
            # on the PR), not hold the round — and with it the PR's slot — forever.
            attempt_bound = asyncio.timeout(self.panel_attempt_timeout_s)
            watch.reset_stage()  # each attempt times its own stages (#397)
            try:
                async with attempt_bound:
                    # A task, so a supersede check can cancel THIS attempt without
                    # cancelling the round around it (#245).
                    watch.task = asyncio.ensure_future(self._invoke_runner(runner, recipe, inputs, **step_kwargs))
                    self._arm_supersede_poll(watch, self.supersede_poll_s)
                    try:
                        result = await watch.task
                    finally:
                        if watch.poll is not None:
                            watch.poll.cancel()
                            watch.poll = None
                        if watch.stage_timer is not None:
                            watch.stage_timer.cancel()
                            watch.stage_timer = None
                        await _settle_attempt(watch.task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if (watch.superseded_by is None and watch.closed is None and watch.stage_timeout is None) or (
                    current is not None and current.cancelling()
                ):
                    raise  # the round itself is being cancelled (round timeout, shutdown)
                if watch.superseded_by is None and watch.closed is None:
                    # The stage watchdog cancelled this attempt (#397). A finders stage some
                    # lanes answered in is finished on those lanes (#400); otherwise — or if
                    # that continuation fails — retry, or end named.
                    continued = await self._continue_past_hung_finders(
                        runner,
                        recipe,
                        inputs,
                        watch,
                        step_kwargs,
                        attempt_bound.when(),
                        repo=repo,
                        pr=pr,
                        head=head,
                        attempt=attempt,
                    )
                    if continued is not None:
                        result = continued
                    elif watch.closed:
                        return await self._abandon_ended(repo, pr, head, watch.closed, watch.phase, review_check_id)
                    elif watch.superseded_by is not None:
                        return await self._abandon_superseded(repo, pr, head, watch, review_check_id)
                    else:
                        ended = await self._on_stage_timeout(repo, pr, head, watch, attempt, last, review_check_id)
                        if ended is None:
                            continue
                        return ended
                elif watch.closed:
                    return await self._abandon_ended(repo, pr, head, watch.closed, watch.phase, review_check_id)
                else:
                    return await self._abandon_superseded(repo, pr, head, watch, review_check_id)
            except Exception as exc:  # noqa: BLE001 — the attempt's own TimeoutError included
                timed_out = isinstance(exc, TimeoutError) and attempt_bound.expired()
                why = f"timed out after {self.panel_attempt_timeout_s:g}s" if timed_out else type(exc).__name__
                if not last:
                    self.telemetry.emit(
                        "panel_retry",
                        repo=repo,
                        pr=pr,
                        sha=head,
                        attempt=attempt,
                        crashed="timeout" if timed_out else type(exc).__name__,
                        model_retries=self._round_retries(),
                    )
                    continue
                await self._conclude_review_check(
                    repo,
                    review_check_id,
                    FAILURE,
                    "QA panel timed out — no verdict" if timed_out else "QA panel crashed — no verdict",
                    f"The review run {'timed out' if timed_out else 'crashed'} on head `{head[:12]}` ({why}). "
                    f"No verdict was posted; push a fix or comment `@vera review` to re-trigger the review.",
                )
                await self._escalate(
                    f"pr-reviewer: review run {'timed out' if timed_out else 'crashed'} on {repo}#{pr} "
                    f"({why}: {exc}) — PR is UNREVIEWED.",
                    dedup_key=f"pr-reviewer-crash:{repo}#{pr}@{head[:7]}",
                )
                return "error:run-timed-out" if timed_out else "error:run-crashed"
            if watch.check is not None and not watch.check.done():
                # A head read started at a step boundary is still out. The attempt finished
                # before it could answer, so wait for the answer before using the result:
                # the read may say this head was superseded (#246 review). It is one bounded
                # `gh` call, and it never cancels the round.
                await asyncio.wait({watch.check})
            if watch.closed:
                # The PR merged/closed while the panel ran (#261): the result is discarded.
                return await self._abandon_ended(repo, pr, head, watch.closed, watch.phase, review_check_id)
            if watch.superseded_by is not None:
                # Superseded: the host swallowed the cancel and returned anyway, or the attempt
                # finished while the head read was out. Either way the result is a superseded
                # head's, and is discarded (#245).
                return await self._abandon_superseded(repo, pr, head, watch, review_check_id)
            if watch.stage_timeout is not None:
                # The watchdog cancelled the attempt but the host swallowed the cancel and
                # returned anyway: a result from a timed-out stage is never a verdict (#397).
                # Only the lanes the host reported finishing are carried on (#400).
                continued = await self._continue_past_hung_finders(
                    runner,
                    recipe,
                    inputs,
                    watch,
                    step_kwargs,
                    attempt_bound.when(),
                    repo=repo,
                    pr=pr,
                    head=head,
                    attempt=attempt,
                )
                if watch.closed:
                    return await self._abandon_ended(repo, pr, head, watch.closed, watch.phase, review_check_id)
                if watch.superseded_by is not None:
                    return await self._abandon_superseded(repo, pr, head, watch, review_check_id)
                if continued is None:
                    ended = await self._on_stage_timeout(repo, pr, head, watch, attempt, last, review_check_id)
                    if ended is None:
                        continue
                    return ended
                result = continued
            failed = list(result.get("failed") or [])
            steps_now = result.get("steps") if isinstance(result.get("steps"), dict) else {}
            result = {**result, "deep_model": deep_model}
            # A deep lane that failed on its own model sends the retry to the default one (#318),
            # rather than failing the same way twice and exhausting the round.
            self._deep_lanes.trip(steps_now, failed, self.deep_finder_cooldown_s)
            # A finder that overran the model's context window (#176) is a coverage gap
            # the round carries — like a lane the engine timed out — not a failed round.
            # The other lanes delivered; retrying all five re-rolls the same dice (7 of 8
            # panels on one PR). The lane is moved to `degraded` with its error as the
            # output, so everything downstream reads it exactly as a timed-out lane.
            overran = overrun_lanes(failed, steps_now)
            if overran:
                failed = [s for s in failed if s not in overran]
                result = {
                    **result,
                    "failed": failed,
                    "degraded": [*(result.get("degraded") or []), *overran],
                    "overran": overran,
                }
                self.telemetry.emit("finder_overran", repo=repo, pr=pr, sha=head, lanes=overran, attempt=attempt)
            # A finder may degrade to a Gap; synthesize/verify/report may NOT (#209). If the
            # engine timed one of them out and degraded it to empty output, that empty
            # synthesize/report would post a clean-looking PASS and an empty verify an
            # unverified verdict — the silent outcomes the step timeouts exist to prevent.
            # Promote such a degradation to a FAILED step so this attempt retries and, if it
            # recurs, the round ends with NO verdict (D3), the same visible end as a timeout.
            step_timed_out = [s for s in (result.get("degraded") or []) if s in CRITICAL_PANEL_STEPS]
            if step_timed_out:
                failed = [*failed, *(s for s in step_timed_out if s not in failed)]
                result = {
                    **result,
                    "failed": failed,
                    "degraded": [s for s in (result.get("degraded") or []) if s not in step_timed_out],
                }
                self.telemetry.emit(
                    "panel_step_timeout", repo=repo, pr=pr, sha=head, steps=step_timed_out, attempt=attempt
                )
            # A finder lane that still FAILED after the retry is spent (#357) — not a
            # context overrun (handled above), just a lane that errored while the others
            # delivered. On the LAST attempt ONLY, when every failed step is a finder lane
            # AND at least one finder lane did deliver, move the failed lanes to `degraded`:
            # the round carries them as a coverage Gap — the same posture as an overran lane
            # — and continues to the verdict path. Retrying was already tried; re-rolling all
            # five finders once more re-draws the same dice (10+ times in one day a single
            # lane failed while the rest delivered). A critical step (synthesize/verify/
            # report), any non-finder step, or EVERY finder failing is still D3 exhaustion
            # below — a partial panel with no delivering finder never synthesizes a verdict.
            if (
                last
                and failed
                and all(str(s).startswith(FINDER_STEP_PREFIX) for s in failed)
                and any(str(s).startswith(FINDER_STEP_PREFIX) and s not in failed for s in steps_now)
            ):
                finder_failed = list(failed)
                failed = []
                result = {
                    **result,
                    "failed": failed,
                    "degraded": [*(result.get("degraded") or []), *finder_failed],
                    "finder_failed": finder_failed,
                }
                self.telemetry.emit("finder_failed", repo=repo, pr=pr, sha=head, lanes=finder_failed, attempt=attempt)
            undelivered = (
                []
                if failed
                else undelivered_stages(
                    str(result.get("output") or ""), steps_now, result.get("degraded"), STRUCTURAL_GAP_MARKERS
                )
            )
            if not failed and not undelivered:
                break
            per_attempt[-1] = stage_causes(
                steps_now,
                str(result.get("output") or ""),
                failed,
                result.get("degraded"),
                result.get("timings"),
                unavailable_prefix=STRUCTURAL_GAP_MARKERS,
            )
            if not last:
                retry_why = {"failed": failed} if failed else {"undelivered": undelivered}
                self.telemetry.emit(
                    "panel_retry",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    attempt=attempt,
                    model_retries=self._round_retries(),
                    **retry_why,
                )
        if failed:
            # Retries spent: D3's other branch. No verdict, operator escalation — and
            # the sweep's backfill will try again on a later pass (issue #17), so an
            # exhausted PR is no longer abandoned for good.
            # THE key closure (#95): this is the state that used to leave NO signal at
            # all — a red X here is the difference between "exhausted" and "approved".
            await self._conclude_review_check(
                repo,
                review_check_id,
                FAILURE,
                "QA panel exhausted — no verdict",
                f"The review panel failed on head `{head[:12]}` after {self.panel_retries + 1} "
                f"attempt(s) (step(s) {', '.join(str(s) for s in failed)}). No verdict was posted; "
                f"push a fix to re-trigger the review.\n\n{format_stage_causes(per_attempt)}",
            )
            await self._escalate(
                f"pr-reviewer: panel step(s) {failed} failed on {repo}#{pr} "
                f"after {self.panel_retries + 1} attempt(s) — no verdict posted; PR is UNREVIEWED.",
                dedup_key=f"pr-reviewer-exhaustion:{repo}#{pr}@{head[:7]}",
                repo=repo,
                pr=pr,
                head_sha=head,
            )
            self.telemetry.emit(
                "exhaustion",
                repo=repo,
                pr=pr,
                sha=head,
                failed=failed,
                attempts=self.panel_retries + 1,
                causes=per_attempt,
                **size,
            )
            self._note_exhaustion(repo, pr, head)
            return "error:panel-exhausted"
        if undelivered:
            # Absent ≠ empty (#113): the panel ran, but a stage boundary delivered NO findings
            # array on every attempt. That is the exhaustion outcome, not a verdict: nothing is
            # posted, the protoReview check goes red, the operator is told, and the sweep's
            # backfill retries the head later (it has no verdict). Telemetered as an
            # exhaustion so the eval's unreviewed-PR count sees it; `undelivered` says why.
            stages = ", ".join(undelivered)
            return await self._conclude_panel_incomplete(
                repo,
                pr,
                head,
                review_check_id,
                body=(
                    f"The review panel ran on head `{head[:12]}` but delivered no findings payload at "
                    f"stage(s) {stages} after {attempt} attempt(s). An absent payload is not a clean "
                    f"result, so no verdict was posted; push a fix or comment `@vera review` to re-trigger the review."
                ),
                escalation=(
                    f"pr-reviewer: panel delivered no findings payload ({stages}) on {repo}#{pr} "
                    f"after {attempt} attempt(s) — no verdict posted; PR is UNREVIEWED."
                ),
                undelivered=undelivered,
                attempts=attempt,
                per_attempt=per_attempt,
                size=size,
            )

        result = await self._rerun_contradicted_verify(runner, recipe, inputs, result, repo=repo, pr=pr, head=head)

        # Per-step timings (protoAgent's engine, additive — {} on an older host). The
        # panel's cost is nine LLM steps and a single `latency_s` cannot say which one to
        # attack; this is what turns "the panel is slow" into a step name.
        timings = result.get("timings") if isinstance(result.get("timings"), dict) else {}
        # Steps the engine cut off at their opt-in `timeout` and degraded to an empty Gap
        # (a slow finder, not a crash — see the recipe's finder `timeout`). Additive: an
        # engine without the feature omits the key, so this is [] on an older host. A
        # degraded finder means the panel reviewed with one fewer angle this round; that
        # is surfaced (telemetry + body note) so it is never a silent gap in coverage.
        degraded = [str(s) for s in (result.get("degraded") or [])]
        # Panel completeness (#49): did every finder meant to run actually run? The
        # structural finder degrades to a `PROTOPATCH UNAVAILABLE` Gap on a gateway/clone
        # failure WITHOUT failing the step, so it's invisible to `failed`/`degraded` — read
        # the raw step output for the token. A degraded (timed-out) finder also leaves a
        # coverage hole. An incomplete panel still POSTS its verdict, but the marker records
        # `complete=false` so the promotion gate refuses to auto-approve a clean-looking
        # verdict that was produced over code a finder never examined.
        steps_out = result.get("steps") if isinstance(result.get("steps"), dict) else {}
        structural_out = str(steps_out.get("find_structural") or "")
        # Judge only the lanes this recipe actually ran, against the contract it actually
        # gave them. The small-diff `code-review` recipe has no structural seat and never
        # asks its finders for a FINDER_STATUS line, so reading those absences as gaps
        # marked EVERY small-diff review incomplete — all four finders "did not complete",
        # structural "unavailable" — which held its promotion and would cap it at WARN
        # below. A result with no `steps` at all (an older host) says nothing either way.
        structural_gap = "find_structural" in steps_out and (
            # Either marker: a relay that OBEYS the tool writes the Gap line and an empty
            # array, not the tool's own prefix — which read as a clean structural pass, so
            # 33 rounds with protoPatch down were recorded complete and 22 auto-approved.
            mentions_any(structural_out, STRUCTURAL_GAP_MARKERS)
            or ("find_structural" not in degraded and not structural_relay_ok(structural_out, STRUCTURAL_GAP_MARKERS))
        )
        # The four LLM finders' own completeness (#117): a finder that ran to a
        # normal-looking finish on garbage input (every file read 404ing, a crash mid-
        # response, a turn-limit exit) is invisible to `degraded`/`failed` exactly like
        # the structural relay case above — it never told the engine anything went
        # wrong. `finder_completed` reads each finder's required status marker instead
        # of trusting an empty findings array at face value. Steps the engine already
        # cut off at their timeout are skipped here — they're already coverage gaps.
        incomplete_finders = [
            s
            for s in LLM_FINDER_STEPS
            if recipe in STATUS_LINE_RECIPES
            and s in steps_out
            and s not in degraded
            and not finder_completed(str(steps_out.get(s) or ""))
        ]
        # Lane repo binding (#279): a finder that read a repo OTHER than the one this round is
        # bound to — or omitted the repo on a repo-scoped call while the agent default is not
        # the bound repo, so the call silently resolved elsewhere — reviewed the WRONG codebase.
        # protoContent#596 reported zero findings while every `find_conventions` tool call hit
        # protoAgent's tree, and counted as coverage: a clean PASS on the wrong repo. Only the
        # lane's recorded tool calls tell that from an honest clean pass (its reply looks the
        # same), so this reads them like `finder_completed` reads the status line. A violating
        # lane joins `incomplete_finders` (so it caps the PASS and records complete=false) with
        # a Gap naming the wrong repo. Degraded/absent calls (an older host records none) are a
        # no-op. NOT gated on STATUS_LINE_RECIPES: reading the wrong repo voids any recipe's lane.
        lane_calls = result.get("tool_calls") if isinstance(result.get("tool_calls"), dict) else {}
        lane_repo_gaps: dict[str, str] = {}
        for s in LLM_FINDER_STEPS:
            if s not in steps_out or s in degraded:
                continue
            # Under github-plugin's round scope (#367) a repo-less call resolved to THIS repo, so an
            # omission is judged against it; a call that NAMES another repo is still a violation.
            default = repo if _github_round_scoped(repo, pr, head) else self.agent_default_repo
            why = lane_repo_violation(lane_calls.get(s) or [], repo, default)
            if why:
                lane_repo_gaps[s] = why
        if lane_repo_gaps:
            already = set(incomplete_finders)
            incomplete_finders = [s for s in LLM_FINDER_STEPS if s in already or s in lane_repo_gaps]
            self.telemetry.emit(
                "lane_repo_unbound",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                bound_repo=repo,
                lanes=[s for s in LLM_FINDER_STEPS if s in lane_repo_gaps],
            )
        # A gap is one of two things, and they must not share a name (#274): a pass that was cut
        # short (feature cap or budget) still ran and its finished features' findings are IN the
        # round, while an unavailable lane delivered nothing. Labelling both "unavailable" made a
        # feature-cap partial read as a protoPatch outage in the banner and in telemetry.
        structural_partial = structural_gap and is_partial_output(structural_out)
        # Every gap gets a class (never None): see `structural_outage`.
        structural_class, structural_detail = structural_outage(structural_out) if structural_gap else ("", "")
        structural_unavailable = structural_gap and not structural_partial
        uncovered_files, file_coverage_known = unreviewed_selected(
            selected,
            [parse_reviewed_files(str(steps_out.get(s) or "")) for s in LLM_FINDER_STEPS],
        )
        # A failed file-list read cannot establish per-file coverage.
        file_coverage_known = file_coverage_known and changed_files is not None
        complete = not structural_gap and not degraded and not incomplete_finders and not uncovered_files
        lanes = len({str(s) for s in (*steps_out, *degraded) if str(s).startswith(FINDER_STEP_PREFIX)})
        output = str(result.get("output") or "")
        # The raw output is read for BLOCKS and never published as text (protoAgent#2439
        # — see verdicts.py). `reported` is what the panel said this round and what the
        # body records; `findings` is the confined subset the verdict is computed from.
        reported = self._parse_findings(output)
        # The round's findings as the SYNTHESIZER handed them to the verifier (#306) — the
        # yardstick verification is judged against, not only what the report kept. Parsed
        # once; the verify-boundary check and the report-loss rule below both read it.
        synthesized_rows = self._parse_findings(str(steps_out.get("synthesize") or ""))
        verify_out = str(steps_out.get("verify") or "")
        # The verify boundary over a non-empty synthesis (#306): the verifier annotated
        # NOTHING — no `VERIFY_STATUS: annotated`, no verdict-bearing row — and the report
        # dropped every finding, so nothing downstream could tell this round from a clean
        # one (`verification_ran` returns True for an empty findings list before it reads
        # the verify output). careercoach-archetype#2@2470a74: 7 findings synthesized, the
        # verifier said its input never arrived, the report emitted `[]`, and the round
        # posted PASS and was promoted. The seeded verify re-run (#167/#182, broadened to
        # this shape) has already had its chance by now; a round still in this state is
        # incomplete — the #113 outcome, no verdict — never one that reads as clean. A
        # report that KEPT the findings posts held (`verified=false`) exactly as before:
        # the record still carries them, so nothing is lost.
        if (
            synthesized_rows
            and not reported
            and "verify" in steps_out
            and "verify" not in degraded
            and verifier_ignored_synthesis(verify_out, synthesized_rows)
        ):
            # `attempt` survives the panel loop as the number of attempts actually RUN —
            # this branch is reached after the loop broke on its delivering attempt, so
            # `panel_retries + 1` over-counted whenever that break came before the last.
            return await self._conclude_panel_incomplete(
                repo,
                pr,
                head,
                review_check_id,
                body=(
                    f"The review panel ran on head `{head[:12]}`: its synthesis carried "
                    f"{len(synthesized_rows)} finding(s), but the verify step annotated none of them and "
                    "the report delivered an empty findings array, so every finding was lost between "
                    "synthesis and the deliverable. An unverified empty report is not a clean result, so "
                    "no verdict was posted; push a fix or comment `@vera review` to re-trigger the review."
                ),
                escalation=(
                    f"pr-reviewer: the verify step annotated none of {len(synthesized_rows)} synthesized "
                    f"finding(s) on {repo}#{pr} and the report dropped them all — no verdict posted; "
                    f"PR is UNREVIEWED."
                ),
                undelivered=["verify"],
                attempts=attempt,
                per_attempt=per_attempt,
                size=size,
                synthesized=len(synthesized_rows),
            )
        # Report-loss rule (#306), every recipe — the #328 accounting covers only the
        # structural recipe: the synthesizer carried findings, the report delivered an
        # EMPTY array, and the verifier did not explicitly refute them all. Dropping a
        # refuted row is the report's contract; dropping a confirmed or never-annotated
        # one loses the round's findings. The un-refuted rows become a coverage gap below
        # (capping PASS at WARN, complete=false) and join the record after the verdict as
        # `raised_unverified` debt. Fail-closed matching: a verify row that cannot be
        # aligned to its synthesized finding (`align_recheck`) is "not refuted".
        report_lost: list[dict] = []
        if synthesized_rows and not reported:
            rulings = align_recheck(synthesized_rows, self._parse_findings(verify_out))
            report_lost = [
                f for f, ruling in zip(synthesized_rows, rulings) if not (ruling and ruling["verdict"] == "refuted")
            ]
        reported, refuted_before = self._settle_refuted_before(
            repo, pr, head, round_number, steps_out, reported, pr_ranges
        )
        # A re-listing of a prior minor/nit with no verdict and no fresh quote is the panel's
        # memory leaking into its findings, not a finding (issue #204): it is normalized to a
        # carried, `uncertain` row BEFORE grounding and the verified check see it, so the
        # original quote is what gets grounded and a verdict-less echo does not read as a
        # verifier gap. Applied to `reported` so the recorded body carries the same shape.
        reported, relisted = normalize_relisted_priors(reported, history)
        if relisted:
            self.telemetry.emit(
                "relisted_prior",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                findings=[
                    {"file": str(f.get("file") or ""), "line": f.get("line"), "severity": str(f.get("severity") or "")}
                    for f in relisted
                ],
            )
        # A verify step that handed nothing back on a CLEAN round (#151). With findings,
        # `verification_ran` already catches it; with none it cannot, and the round posted
        # "came back clean" above a report saying the verifier never ran. A gap, not a
        # voided round: nothing went unverified, so re-running five finders buys nothing —
        # but the body must say so and the dead step must be countable.
        verify_undelivered = (
            not reported
            and "verify" in steps_out
            and "verify" not in degraded
            and not verify_delivered(str(steps_out.get("verify") or ""))
        )
        # The same signals as one record, for the coverage cap and note below (#117).
        overran = [str(s) for s in (result.get("overran") or [])]
        # Finder lanes that still failed after the retry (#357) — carried as a Gap, like an
        # overran lane, so a PASS is capped to WARN and promotion is held (no new cap).
        finder_failed = [str(s) for s in (result.get("finder_failed") or [])]
        gaps = coverage_gaps(
            degraded,
            incomplete_finders,
            structural_gap,
            outage_reason(structural_out),
            verify_undelivered,
            overran=overran,
            structural_partial=structural_partial,
            lane_reasons=lane_repo_gaps,
            failed_lanes=finder_failed,
            uncovered_files=uncovered_files,
            stage_timeouts=result.get("stage_timeout_gaps")
            if isinstance(result.get("stage_timeout_gaps"), dict)
            else None,
        )
        accounting = _accounting.coverage(result, recipe, history=history)
        if report_lost and accounting["supported"] and accounting["complete"]:
            # The #328 identity accounting reconciled COMPLETE: every raw finding the
            # report dropped is covered by a reasoned, code-validated disposition — the
            # stronger contract, and this drop is accounted, not lost. The heuristic
            # stands everywhere the accounting cannot speak: the core recipe
            # (unsupported) and any structural round whose reconciliation has gaps.
            report_lost = []
        if report_lost:
            # The report-loss gap (#306): registered before the coverage cap and the
            # completeness stamp, so a PASS is capped at WARN (`coverage_verdict`) and the
            # marker records complete=false — approve-on-green never promotes this round.
            gaps["report_lost_findings"] = (
                f"{len(synthesized_rows)} synthesized, 0 reported, {len(report_lost)} not refuted"
            )
            complete = False
            self.telemetry.emit(
                "report_lost_findings",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                synthesized=len(synthesized_rows),
                not_refuted=len(report_lost),
            )
        for row in refuted_before:
            _accounting.dispose(
                accounting, row, "refuted", "validated prior refutation on unchanged code", row.get("refuted_before")
            )
        if blocks := self._accounting_blocks(accounting):
            gaps["finding_accounting"] = "; ".join(blocks)
            complete = False
        isolation_gaps = dict(result.get("isolation_gaps") or {})
        gaps.update({f"context:{sid}": why for sid, why in isolation_gaps.items()})
        complete = complete and not isolation_gaps
        brief, brief_found = extract_brief(output)
        # A report that dropped its brief (#168: 5 of 150 posted reviews, every one a clean
        # round) leaves the author a PASS with no word on what was looked at. The
        # synthesizer's brief is the same round's, already delimited — but it is written
        # BEFORE verification, so it is only borrowed when it cannot disagree with the
        # verdict: the synthesizer carried no findings and neither does the report.
        brief_source = "report" if brief_found else ""
        if not brief_found and not reported:
            synthesized = str(steps_out.get("synthesize") or "")
            if not self._parse_findings(synthesized):
                brief, brief_found = extract_brief(synthesized)
                brief_source = "synthesize" if brief_found else ""
        truncated = report_hard_stopped(output)
        # Re-classify the PRIOR round's blocking findings against THIS head/merge-base (#300),
        # before the ledger reads them: a carried prior now shown pre-existing CLEARS — the one
        # documented exception to #38. The prior's line is first re-anchored to THIS head (its
        # line was from its own head); a prior that cannot be re-anchored, or whose line the push
        # since touched, stays blocking. Runs every round; fail-closed, so a prior whose merge-base
        # cannot be read stays blocking exactly as before. #38 is unchanged for in-diff/PR-caused.
        prior_round = last_substantive_round(history)
        if prior_round is not None and prior_round.get("findings"):
            try:
                await self._classify_prior_scopes(repo, pr, head, facts, history, prior_round["findings"])
            except Exception:  # noqa: BLE001 — a classification failure keeps every prior gating
                log.exception("[pr-reviewer] prior-scope classification failed on %s#%s", repo, pr)
        # What became of the PRIOR round's blocker/majors (#26) — and, since #218/#220/#232,
        # a re-verification of the ones still in question. Computed BEFORE the verdict now:
        # a verdict-less re-listing of a prior is the panel re-asserting a claim no verifier
        # saw this round, and whether it may block depends on that re-check.
        reported, relistings = relisted_blocking_priors(reported, history)
        # #26 in its general form: a prior blocker/major must be DISPOSITIONED
        # (fixed / open / refuted), whatever this round's verdict is. `unexplained_clearance`
        # could only guard a clean PASS, because silence there is unambiguous; with an
        # explicit dispositions block the same debt is visible at any verdict. A recipe
        # that emits no block falls back to the narrower rule rather than losing the guard.
        dispositions = parse_dispositions(output) if self.hold_unexplained else []
        # A `fixed` disposition initially clears only if the flagged line actually moved
        # (issue: protoAgent#2208 shipped a major to main on a hallucinated "fixed" that
        # left the line byte-identical). We need the delta prior-head→head to verify that.
        # Otherwise it stays debt unless the targeted verifier re-check below refutes it.
        ranges = None
        since_ranges = None
        if (dispositions or relistings) and prior:
            ranges = await self._delta_ranges(repo, prior["head"], head)
            since_ranges = await self._since_ranges(repo, history, head)
        # One entry per prior DEFECT, matched on file + claim within a line window (#260), with
        # what the dispositions did to it. `unaccounted` is its debt view — the same set
        # `unaccounted_priors` returns — and the ledger is what the table, the Findings carry
        # and the footer all render from, so a prior has exactly one state in the body.
        ledger = (
            prior_ledger(
                history,
                dispositions,
                ranges=ranges,
                since_ranges=since_ranges,
                # A scoped round's ledger covers the priors the panel saw; the rest are carried.
                paths=sorted(inc.in_scope) if inc_scoped else paths,
            )
            if dispositions
            else []
        )
        unaccounted = ledger_debt(ledger)
        # A re-review of the SAME head (#234): a prior the report refuted WITH EVIDENCE is
        # disputed, and gets a verifier re-check whose refutation may clear it even though it
        # was confirmed and the code has not moved (#38's one exception, `recheck_clears`).
        # Only on an unchanged head, where no fix can exist and the dispute is the question.
        dispositioned = last_substantive_round(history)
        disputed = (
            disputed_anchors(dispositions)
            if dispositioned is not None and str(dispositioned.get("head") or "") == head
            else set()
        )
        # A carried prior whose quoted evidence is GONE at head, on a line the delta since
        # it was raised actually touched, was fixed — that is the same read `ground_finding`
        # applies to a fresh finding, and it is stronger than a model's `fixed` claim. Without
        # it a fixed major carries round after round with "no evidence of fix", because the
        # fresh diff gives the panel nothing to disposition (issue #196, plugin#193 r4–r5).
        evidence_gone: list[dict] = []
        if unaccounted and self.grounding_enabled:
            unaccounted, evidence_gone = await self._clear_by_evidence(
                repo, pr, head, unaccounted, ranges=ranges, since_ranges=since_ranges
            )
            if evidence_gone:
                self.telemetry.emit(
                    "carried_prior_cleared",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    round=round_number,
                    reason="evidence-gone",
                    findings=[
                        {
                            "file": str(m.get("file") or ""),
                            "line": m.get("line"),
                            "severity": str(m.get("severity") or ""),
                        }
                        for m in evidence_gone
                    ],
                )
        reported, unaccounted, rechecked_cleared, deferred = await self._recheck_priors(
            runner,
            recipe,
            inputs,
            steps_out,
            output,
            reported,
            relistings,
            unaccounted,
            ranges=ranges,
            since_ranges=since_ranges,
            repo=repo,
            pr=pr,
            head=head,
            round_number=round_number,
            disputed=disputed,
            accounting=accounting,
            isolation_gaps=isolation_gaps,
            seed_source=result,
        )
        gaps.update({f"context:{sid}": why for sid, why in isolation_gaps.items()})
        complete = complete and not isolation_gaps
        ledger = settle_fixed_priors(ledger, rechecked_cleared, list(unaccounted) + list(deferred))
        # Prior minors the panel stopped raising on code the PR changed since — credited, not
        # silently dropped (#260). Needs the delta; read it only when such a minor exists.
        if (
            prior
            and ranges is None
            and any(str(f.get("severity") or "").lower() in ("minor", "nit") for f in (prior.get("findings") or []))
        ):
            ranges = await self._delta_ranges(repo, prior["head"], head)
            since_ranges = since_ranges or await self._since_ranges(repo, history, head)
        credited = credited_minors(history, reported, ranges=ranges, since_ranges=since_ranges)
        # What became of the dispositioned round's blocking findings, for the marker (#234):
        # the record `rounds.supersedes` reads on both checks. Written from the CODE's outcome
        # (still carried or cleared), never from the model's say-so alone.
        disposed = disposition_record(dispositioned, dispositions, still_open=list(unaccounted) + list(deferred))
        # A scoped round (#313): the panel's fresh minor/nit (or duplicate) findings on carried
        # files are set aside, and the carried rows join the record BEFORE confinement, grounding
        # and every demotion below, so each of those re-checks them at this head.
        out_of_scope: list[dict] = []
        if inc_scoped:
            reported, out_of_scope = _inc.split_panel_findings(reported, inc)
            for row in out_of_scope:
                _accounting.dispose(
                    accounting,
                    row,
                    "out-of-scope",
                    "outside current incremental scope",
                    {"file": row.get("file"), "line": row.get("line"), "evidence": row.get("evidence")},
                )
            reported = _inc.merge_carries(reported, inc)
        findings, confined = confine_findings(reported, confine_paths)
        if confined:
            # Server-side in-diff enforcement — prompt discipline made a promise,
            # this keeps it. The drops are telemetered (eval evidence) and footnoted
            # in the posted body so the verdict never silently disagrees with the report.
            self.telemetry.emit(
                "confined",
                repo=repo,
                pr=pr,
                sha=head,
                dropped=[
                    {"file": str(f.get("file") or ""), "severity": str(f.get("severity") or "")} for f in confined
                ],
            )
        # Evidence grounding (issue #25) runs BEFORE the mapping, unlike convergence:
        # it doesn't reconsider a verdict, it corrects the findings the verdict is
        # computed from. A finding quoting code that isn't at the reviewed head is
        # annotated `uncertain`, which verdict_for already refuses to turn into a FAIL.
        grounded_findings, ungrounded, unreadable = [], [], []
        grounding_checked = 0
        # The recorded objects behind `findings`, in order — grounding returns new dicts, and a
        # nearby finding (#232) must be flagged in the RECORD too, which later rounds read.
        recorded_kept = list(findings)
        raw: dict = {}
        # The head tree, fetched at most once and shared with the absence pass below. Only read
        # when a finding CITES another file (so the related reads can be resolved against it) —
        # an ordinary review names no other file and pays nothing.
        head_tree: set[str] | None = None
        head_tree_fetched = False
        if self.grounding_enabled and findings:
            pr_patches: dict[str, str] = {}
            raw = await self._finding_sources(repo, pr, head, findings, patches_out=pr_patches)
            blobs = {f: v[0] for f, v in raw.items()}
            grounding_sources = {f: v[1] for f, v in raw.items()}
            # Before a quote is called missing it is looked for in every file the finding names
            # and in the rest of the PR's patch (#261) — a real quote attributed to another file
            # is not a fabrication. The cited files are resolved against the head tree, so a bare
            # name (`checks.yml`) reads from `.github/workflows/checks.yml` and a finding anchored
            # elsewhere stays grounded (protoAgent#4723). Related reads never replace a finding's
            # own source.
            if any(mentioned_paths(f) for f in findings):
                head_tree = await self._head_tree(repo, head)
                head_tree_fetched = True
            related = await self._related_sources(repo, head, findings, grounding_sources, head_tree)
            grounded_findings, ungrounded, unreadable = apply_grounding(
                findings, {**related, **grounding_sources}, patches="\n".join(pr_patches.values())
            )
            grounding_checked = len(findings)
            # Grounding annotates COPIES; the record must carry the same annotation. Before
            # this, the posted findings array kept a fabricated blocker as `confirmed` with no
            # `ungrounded` flag, so the next round's ledger (which skips `ungrounded` priors)
            # carried it as debt. `apply_grounding` is positional and never adds or drops one,
            # so each annotated copy replaces its recorded original by identity.
            regraded = {
                id(before): after
                for before, after in zip(findings, grounded_findings)
                if after is not before and (after.get("ungrounded") or after.get("source_unavailable"))
            }
            if regraded:
                reported = [regraded.get(id(f), f) for f in reported]
            findings = grounded_findings
            findings = correct_line_numbers(findings, blobs)
        # Structural scoping (#232): a protoPatch finding in code this PR did not change is a
        # nearby note, not a verdict input. Runs on the grounded, line-corrected findings —
        # the line decides it — and fails closed at every unknown (see `nearby_structural`).
        try:
            findings, reported, nearby = await self._scope_structural(
                repo, pr, head, findings, recorded_kept, reported, raw
            )
        except Exception:  # noqa: BLE001 — scoping only ever relieves; failing it keeps every finding gating
            log.exception("[pr-reviewer] structural scoping failed on %s#%s; all findings keep gating", repo, pr)
            nearby = []
        if nearby:
            self.telemetry.emit(
                "nearby",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                findings=[
                    {"file": str(f.get("file") or ""), "line": f.get("line"), "severity": str(f.get("severity") or "")}
                    for f in nearby
                ],
            )
        if ungrounded:
            self.telemetry.emit("ungrounded", repo=repo, pr=pr, sha=head, round=round_number, downgraded=ungrounded)
        if unreadable:
            # A failed head read is a DEGRADATION, not a downgrade — surfaced so a
            # could-not-verify pass is never mistaken for a clean one (issue #109).
            self.telemetry.emit(
                "source_unavailable", repo=repo, pr=pr, sha=head, round=round_number, findings=unreadable
            )
        # Absence grounding (issue #209): a blocking "no test file" / "missing docs" /
        # "exercises none of it" is checked against the head TREE and against what the panel's
        # (possibly truncated) diff dropped. A test/coverage absence is refuted by a plausible
        # test in the tree, or left unestablished when truncation dropped a test file; a
        # code-shape absence ("without validation", "not handled") is demoted only when its own
        # file was among the dropped paths — a flaw the panel quoted from a file it fully saw
        # keeps gating even on a truncated diff. A genuine, established absence still stands. Only
        # fetched when a GATING absence claim survived grounding, so the tree/size reads cost
        # nothing on an ordinary review.
        absence_demoted: list[dict] = []
        diff_truncated: bool | None = None
        if self.grounding_enabled and any(
            is_absence_claim(f) and str(f.get("severity") or "").lower() in ("blocker", "major") for f in findings
        ):
            tree = head_tree if head_tree_fetched else await self._head_tree(repo, head)
            diff_truncated, dropped_paths = await self._diff_truncation(repo, pr)
            findings, absence_demoted = ground_absence_claims(
                findings, tree, truncated=diff_truncated, dropped_paths=dropped_paths
            )
            if absence_demoted:
                self.telemetry.emit(
                    "absence_grounded",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    round=round_number,
                    diff_truncated=diff_truncated or None,
                    dropped_paths=dropped_paths[:20] or None,
                    demoted=absence_demoted,
                )
        # Absence claims, searched (#259): a "no test" / "dead" / "never called" / "no such file"
        # finding is a claim about the whole repo, so it is checked by a search of the head
        # checkout. A reference found refutes it; a search that could not run leaves it
        # `uncertain`, never `confirmed`. Then a `confirmed` whose note only restates the claim,
        # or asserts a declared library's behaviour without quoting it, loses its gating power.
        # Both demote and footnote — neither drops a finding.
        absence_refuted: list[dict] = []
        absence_unsearched: list[dict] = []
        evidence_demoted: list[dict] = []
        if self.grounding_enabled and self.absence_search_enabled and findings:
            try:
                searcher = AbsenceSearcher(
                    self.cfg, resolve_checkout=self._resolve_checkout or _absence.default_resolver(self.cfg)
                )
                findings, absence_refuted, absence_unsearched = await searcher.check(repo, head, findings)
            except Exception:  # noqa: BLE001 — a checker bug must never void the round (ADR 0078 D3)
                log.exception("[pr-reviewer] absence search failed on %s#%s; findings left as verified", repo, pr)
            if absence_refuted or absence_unsearched:
                self.telemetry.emit(
                    "absence_searched",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    round=round_number,
                    refuted=absence_refuted or None,
                    unsearched=absence_unsearched or None,
                )
        if self.grounding_enabled and self.evidence_guard_enabled and findings:
            try:
                deps = await self._head_dependencies(repo, head) if needs_dependencies(findings) else None
                findings, evidence_demoted = apply_evidence_guard(findings, deps)
            except Exception:  # noqa: BLE001 — a checker bug must never void the round (ADR 0078 D3)
                log.exception("[pr-reviewer] evidence guard failed on %s#%s; findings left as verified", repo, pr)
            if evidence_demoted:
                self.telemetry.emit(
                    "evidence_guarded", repo=repo, pr=pr, sha=head, round=round_number, demoted=evidence_demoted
                )
        # Every demotion above is carried into the RECORD (the posted findings array), not only
        # the verdict input: the next round reads its priors from the record, and a row the
        # verdict treated as uncertain must not be recalled as a confirmed major (#259).
        reported = regrade_record(reported, findings)
        # Scope classification (#300): every blocking finding, any lane, new or carried, is
        # in-diff or pre-existing. A pre-existing finding — positively shown to reproduce at the
        # merge-base — leaves the verdict and is rendered apart; every unknown fails closed and
        # keeps gating. Additive: a failure here leaves `findings`/`reported` exactly as they were.
        pre_existing: list[dict] = []
        try:
            findings, reported, pre_existing = await self._scope_pre_existing(
                repo, pr, head, facts, findings, reported, raw
            )
        except Exception:  # noqa: BLE001 — scoping only ever relieves; failing it keeps every finding gating
            log.exception("[pr-reviewer] pre-existing scoping failed on %s#%s; all findings keep gating", repo, pr)
            pre_existing = []
        if pre_existing:
            self.telemetry.emit(
                "pre_existing",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                findings=[
                    {
                        "file": str(f.get("file") or ""),
                        "line": f.get("line"),
                        "severity": str(f.get("severity") or ""),
                        "dedup_key": pre_existing_dedup_key(f),
                    }
                    for f in pre_existing
                ],
            )
        verdict = verdict_for(findings)
        # Convergence (issue #23) sits AFTER the pure mapping, never inside it: ADR
        # 0078 C's rule is that findings decide the verdict, and that still holds —
        # this only asks whether a non-blocking verdict is still worth another round.
        if (
            ranges is None
            and prior
            and self.convergence_rounds
            and verdict == WARN
            and round_number >= self.convergence_rounds
        ):
            ranges = await self._delta_ranges(repo, prior["head"], head)
        verdict, notes, reason = converge(
            verdict, findings, round_number=round_number, ranges=ranges, threshold=self.convergence_rounds
        )
        if notes or reason.startswith("converged"):
            self.telemetry.emit(
                "converged", repo=repo, pr=pr, sha=head, round=round_number, reason=reason, notes=len(notes)
            )
        # An unexplained clearance (issue #26): this clean PASS would dismiss our own
        # standing block, but a prior round of this same panel confirmed a blocker/major
        # that this round neither reports nor explains. Hold the block; the verdict still
        # posts, and a second consecutive clean PASS lifts it. (The dispositions contract
        # that generalizes it is computed above, before the verdict.)
        # The two guards are a fallback chain, not a belt-and-braces pair. When the panel
        # HAS dispositioned its priors, that statement is the authority — re-applying the
        # clean-PASS heuristic on top would hold a block the panel just explained, making
        # the explicit contract worthless exactly where it matters most.
        dropped_finding = (
            unexplained_clearance(history, verdict, findings) if (self.hold_unexplained and not dispositions) else None
        )
        # The coverage cap (#117) comes AFTER every findings and history rule, so none of
        # them sees it: convergence would otherwise relieve the WARN straight back to PASS,
        # and the clearance guard above judges the finding-based verdict, so a capped
        # zero-finding round holds a standing block exactly as a clean one would. A gap
        # never softens a FAIL and never withholds the verdict — it caps PASS at WARN.
        _accounting.finalize(accounting, output, reported)
        if blocks := self._accounting_blocks(accounting):
            gaps["finding_accounting"] = "; ".join(blocks)
            complete = False
        finding_verdict = verdict
        verdict = coverage_verdict(verdict, gaps)
        # The owed priors face the same #259 evidence guard as this round's own findings: a
        # carried "confirmed" major whose only support is an unquoted claim about a library's
        # behaviour (data-plugin#1's DuckDB DESCRIBE/SUMMARIZE majors, confirmed on a rounds-old
        # record and re-confirmed by the re-check) is `uncertain`, not gating debt. Demoted,
        # never dropped: it is still carried, as uncertain, and still has to be accounted for.
        guarded_priors: list[dict] = []
        if self.grounding_enabled and self.evidence_guard_enabled and unaccounted:
            try:
                deps = await self._head_dependencies(repo, head) if needs_dependencies(unaccounted) else None
                unaccounted, guarded_priors = apply_evidence_guard(unaccounted, deps)
            except Exception:  # noqa: BLE001 — a checker bug must never void the round (ADR 0078 D3)
                log.exception("[pr-reviewer] evidence guard failed on carried priors of %s#%s", repo, pr)
            if guarded_priors:
                self.telemetry.emit(
                    "evidence_guarded",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    round=round_number,
                    demoted=guarded_priors,
                    carried=True,
                )
        # Carried debt and the verdict must agree (#260). A carry of a prior a verifier
        # CONFIRMED — still confirmed after every #259 demotion — says it "keeps gating", and
        # it does, so the round is a FAIL whatever its own findings would have been.
        # data-plugin#1@eb377e62 posted WARN beneath two such carries. An uncertain or
        # never-verified carry, and a deferred re-listing (#232 ask 5), hold promotion
        # (`carried_debt`) without deciding the verdict.
        debt_verdict = verdict
        verdict = verdict_with_debt(verdict, unaccounted)
        trailer = (
            render_notes_section(notes)
            + render_grounding_footnote(ungrounded)
            + render_unreadable_footnote(unreadable)
            + render_absence_footnote(absence_demoted)
            + render_absence_search_footnote(absence_refuted, absence_unsearched)
            + render_evidence_footnote(evidence_demoted)
            + render_nearby_footnote(nearby)
            + render_pre_existing_section(pre_existing)
            + render_refuted_before_note(refuted_before)
        )
        trailer += "\n\n" + context_note(isolation_gaps)
        if epic_scope is not None:
            trailer += _epic.render_attestation_notes(epic_scope)
        if inc_scoped:
            trailer += _inc.render_incremental_note(inc, out_of_scope)
        if degraded:
            trailer += render_degraded_note(degraded)
        if incomplete_finders:
            trailer += render_incomplete_note(incomplete_finders)
        if evidence_gone:
            trailer += render_evidence_gone_note(evidence_gone)
        if rechecked_cleared:
            trailer += render_recheck_cleared_note(rechecked_cleared)
        if credited:
            trailer += render_credited_minors(credited)
        if guarded_priors:
            trailer += render_evidence_footnote(guarded_priors)
        if verdict != debt_verdict:
            trailer += render_debt_verdict_note(debt_verdict, unaccounted)
        if deferred:
            trailer += render_deferred_note(deferred)
            # Recorded as carried debt, like an unaccounted prior: not blocking THIS verdict
            # (nobody verified it against this head), not cleared either (#232).
            reported = merge_carried_findings(reported, deferred, deferred=True)
        if unaccounted:
            # The footer names only priors this round said NOTHING about; one it dispositioned
            # (open, an unproven fix, a refutation #38 did not honour) is explained in the
            # Prior requests table instead — one state per prior (#260).
            trailer += render_unaccounted_note(undispositioned(ledger, unaccounted))
            # Write the recovered majors into the recorded findings, not just the prose
            # trailer — else `panel_rounds` rebuilds this round from the (de-escalated) array
            # and the next round launders the debt away (protoAgent#2283 r3). The carry
            # propagates until a verified `fixed`/`refuted` clears it from `unaccounted`.
            # It lands in `reported` (what the body records), NOT in `findings`: this
            # round's verdict is already computed, and the carry gates via the NEXT round's
            # recall — injecting it here would silently re-decide the verdict.
            reported = merge_carried_findings(reported, unaccounted)
            self.telemetry.emit(
                "unaccounted_priors",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                findings=[
                    {"file": str(m.get("file") or ""), "severity": str(m.get("severity") or "")} for m in unaccounted
                ],
            )
        if report_lost:
            # The lost findings join the RECORD as `raised_unverified` debt (#306) — after
            # the verdict (already capped via the gap above, like the unaccounted carry)
            # and after the prior carries, so a lost row that re-lists a carried prior
            # dedups against it instead of sitting beside it.
            reported = merge_lost_findings(reported, report_lost)
        if dropped_finding:
            trailer += render_held_note(dropped_finding)
            self.telemetry.emit(
                "clearance_held",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                severity=str(dropped_finding.get("severity") or ""),
                file=str(dropped_finding.get("file") or ""),
            )
        elapsed = time.monotonic() - started
        self.report_phase("posting")  # runner done; posting the verdict is the dispatcher's step
        # The last moment a merge can be caught (#261): data-plugin#1 r2 posted 9 minutes after
        # the PR merged, protoAgent#4025 3 minutes after. A merged or closed PR gets no review;
        # an unreadable PR posts as before (a lost verdict is worse than a late one).
        if ended := pr_ended(await self._pr_facts(repo, pr)):
            return await self._abandon_ended(repo, pr, head, ended, "posting", review_check_id)
        round_verified = (
            not isolation_gaps
            and not self._accounting_unverifies(accounting)
            and verification_ran(str(steps_out.get("verify") or ""), reported)
        )
        posted = await self._post_verdict(
            repo,
            pr,
            head,
            verdict,
            reported,
            recipe,
            brief=brief,
            brief_found=brief_found,
            # What the gate did with each prior, not only what the report said (#260).
            dispositions=disposition_display(
                ledger, dispositions, still_owed=list(unaccounted) + list(deferred), cleared=rechecked_cleared
            )
            if ledger
            else dispositions,
            truncated=truncated,
            confined=confined,
            notes=trailer,
            # The carried-findings lead (#325): the brief sees only this round's in-scope
            # findings, so a scoped round with surviving carries says so ABOVE it, next to
            # the coverage line. "" when the flag is off or nothing survived the carry.
            carried_lead=_inc.render_carried_lead(inc) if inc_scoped else "",
            # `report_lost` holds too (#306): a round whose report dropped un-refuted
            # findings has not earned lifting an earlier block any more than one that
            # silently dropped a prior.
            hold_blocks=bool(dropped_finding) or bool(unaccounted) or bool(deferred) or bool(report_lost),
            complete=complete,
            coverage_gaps=gaps,
            file_selection=file_selection,
            lanes=lanes,
            review_check_id=review_check_id,
            # Did anything actually CHECK these findings? Empty over a clean panel is
            # normal; empty over real findings means the verdict is ungrounded, and the
            # promotion gate must not auto-approve it (mirrors `complete` one step up).
            verified=round_verified,
            accounting=accounting,
            # Stamp the reviewed base↔head diff identity into the marker (issue #91) so a
            # later rebased/reworded head with a byte-identical diff reaffirms this verdict.
            diff_id=diff_id,
            disposition_token=encode_disposition_record(disposed),
        )
        if posted and dispositioned is not None and disposed is not None:
            # Did this round just replace a FAIL on its head (#234)? The same pure rule the
            # gate applies, over the round as posted; it is newer than every review we read.
            this_round = {
                "head": head,
                "verdict": verdict,
                "findings": reported,
                "complete": complete,
                "verified": round_verified,
                "findings_recorded": True,
                "reaffirmed": "",
                "id": max(int(r.get("id") or 0) for r in history) + 1,
                "disposed": disposed,
            }
            if supersedes(dispositioned, this_round):
                self.telemetry.emit(
                    "fail_superseded",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    superseded={
                        "review_id": dispositioned.get("id"),
                        "round": next((i + 1 for i, r in enumerate(history) if r is dispositioned), None),
                        "findings": len(disposed["rows"]),
                    },
                    superseding={"round": round_number, "verdict": verdict},
                )
        if posted:
            # Structural claims the verifier refuted this round: remembered for the repo, so
            # the next PR touching the file does not spend a verify round on them (#190).
            # Read from the VERIFY step (#238): the report is told to drop refuted rows, so
            # reading `reported` alone remembered nothing, ever.
            # Only a claim IN the change (#232): a refuted nearby note is usually "not this PR's",
            # not "false", and must not be pre-marked away on a later PR that does change it.
            remembered = self.refutations.record(
                repo, await self._structural_refutations(repo, pr, steps_out, reported), pr=pr, head=head
            )
            if remembered:
                log.info("[pr-reviewer] %s#%s remembered %d refuted structural claim(s)", repo, pr, remembered)
            await self._remember_llm_refutations(repo, pr, head, steps_out, reported, ours)
        self.telemetry.emit(
            "reviewed",
            repo=repo,
            pr=pr,
            sha=head,
            recipe=recipe,
            verdict=verdict,
            round=round_number,
            **size,
            excluded_files=selection_record(file_selection),
            findings=len(findings),
            notes=len(notes),
            held=bool(dropped_finding) or bool(unaccounted) or bool(deferred) or bool(report_lost),
            confined=len(confined),
            nearby=len(nearby),
            # Every guard reports what it DECIDED, not only when it acted. A rule that
            # is silent unless it fires cannot be distinguished from a rule that never
            # ran — twice tonight "grounding checked N and downgraded 0" had to be
            # reconstructed by hand-fetching blobs. Absence of an event is not evidence.
            converge_reason=reason,
            # Did the report step delimit a brief? False means the body shipped with an
            # explicit "brief could not be read" instead — the review still lands, but a
            # rising count here is the panel drifting off its output contract (#2439).
            brief_found=brief_found,
            # The report dropped its brief and the synthesizer's stood in (#168) — still the
            # report step off its contract, so it stays countable.
            brief_borrowed=(brief_source == "synthesize") or None,
            report_truncated=truncated or None,
            overran=overran or None,
            # Finder lanes that failed after the retry and were carried as a Gap (#357), like
            # `overran` — None when every lane that ran delivered, so an A/B reads off this.
            finder_failed=finder_failed or None,
            # The model the correctness/removed-behavior lanes ran on this round (#318); None
            # when they ran on the default model, so an A/B reads straight off this field.
            deep_model=str(result.get("deep_model") or "") or None,
            grounding_checked=grounding_checked,
            grounding_downgraded=len(ungrounded),
            grounding_unreadable=len(unreadable),
            # Absence grounding (issue #209): how many blocking "no test"/"missing" claims were
            # demoted, and whether the panel's diff was truncated past the char budget. `None`
            # when no gating absence claim was raised, so the two reads were never spent.
            absence_demoted=len(absence_demoted) or None,
            # Absence claims the head search refuted / could not search, and confirmed findings
            # demoted for restated or unquoted-library evidence (#259). None when none were.
            absence_refuted=len(absence_refuted) or None,
            absence_unsearched=len(absence_unsearched) or None,
            evidence_demoted=len(evidence_demoted) or None,
            diff_truncated=diff_truncated,
            dispositions=len(dispositions),
            unaccounted=len(unaccounted),
            # The targeted re-verification of priors (#218/#220/#232): how many it cleared, and
            # how many re-listings were deferred to carried debt because nobody re-verified them.
            recheck_cleared=len(rechecked_cleared) or None,
            # A round posted FAIL because it carries owed prior debt (#260), and the minors it
            # credited as addressed.
            debt_failed=(verdict != debt_verdict) or None,
            credited_minors=len(credited) or None,
            relisted_deferred=len(deferred) or None,
            # Synthesized findings the report dropped un-refuted, carried as debt (#306).
            report_lost=len(report_lost) or None,
            latency_s=round(elapsed, 1),
            # Model/SDK gateway retries this round (issue #209): a slow gate looked identical to
            # a dead one until this was counted. A finder subagent's retries land here through the
            # round contextvar, so the count spans the whole panel, not just the dispatcher.
            model_retries=self._round_retries(),
            step_s=timings or None,
            slowest_step=(max(timings, key=timings.get) if timings else None),
            degraded=degraded or None,
            incomplete_finders=incomplete_finders or None,
            uncovered_files=uncovered_files,
            file_coverage_known=file_coverage_known,
            complete=complete,
            structural_unavailable=structural_unavailable or None,
            # WHY the structural lane was out, as a countable class (#205): a clawpatch
            # per-request gateway timeout, our own budget SIGKILL, auth, a missing binary…
            structural_reason=structural_class or None,
            # What the lane actually said, when its class alone cannot (an `unclassified` reason, or
            # a relay that delivered nothing — `no-output*`): short, URL/path/secret-scrubbed.
            structural_detail=structural_detail or None,
            # The lane was cut short but its finished features' findings are IN the round (#205):
            # still a gap (complete=False, WARN cap), counted apart from an outage — a partial row
            # does NOT also carry `structural_unavailable` (#274), so a gap is either flag.
            structural_partial=structural_partial or None,
            verify_undelivered=verify_undelivered or None,
            # A clean PASS posted as WARN because a lane did not deliver a full pass (#117).
            coverage_capped=(verdict != finding_verdict) or None,
            posted=posted,
            shadow=self.shadow,
            # #313: files reviewed vs carried, carried findings kept/dropped, and the estimated
            # lane seconds saved. Absent when the flag is off, so that row is unchanged.
            **_inc.telemetry_fields(inc, out_of_scope=len(out_of_scope), timings=timings),
        )
        return f"reviewed:{verdict}" if posted else f"error:post-failed:{verdict}"

    async def _scope_structural(
        self,
        repo: str,
        pr: int,
        head: str,
        findings: list[dict],
        recorded_kept: list[dict],
        reported: list[dict],
        raw: dict,
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """(verdict findings, recorded findings, nearby) — structural scoping (#232 ask 7).

        `findings` is the confined, grounded list the verdict will read; `recorded_kept` the
        recorded objects behind it, position for position (grounding never adds or drops one).
        A nearby finding leaves the verdict list and is flagged `nearby` in the record, so the
        prior-round ledger does not carry it as a debt. Reads only when a structural finding is
        present; any unknown leaves everything as it was."""
        if not any(str(f.get("source") or "").strip().lower() == STRUCTURAL_SOURCE for f in findings):
            return findings, reported, []
        if len(recorded_kept) != len(findings):
            return findings, reported, []  # lost the record↔verdict pairing — scope nothing
        ranges = await self._pr_hunk_ranges(repo, pr)
        if not ranges:
            return findings, reported, []
        if not raw:
            structural = [f for f in findings if str(f.get("source") or "").strip().lower() == STRUCTURAL_SOURCE]
            raw = await self._finding_sources(repo, pr, head, structural)
        # The head text when it was READ; an unreadable file is None, and a Python finding on
        # it keeps gating (its functions cannot be found).
        sources = {
            _norm_path(file): (blob if combined is not UNREADABLE and isinstance(blob, str) else None)
            for file, (blob, combined) in raw.items()
        }
        picked = set(nearby_structural(findings, ranges, sources))
        if not picked:
            return findings, reported, []
        nearby = [mark_nearby(findings[i]) for i in sorted(picked)]
        flagged = {id(recorded_kept[i]): mark_nearby(recorded_kept[i]) for i in picked}
        reported = [flagged.get(id(f), f) for f in reported]
        return [f for i, f in enumerate(findings) if i not in picked], reported, nearby

    # ── scope classification: in-diff vs pre-existing, every lane (#300) ─────────

    async def _merge_base_sha(self, repo: str, base: str, head: str) -> str | None:
        """The merge-base commit SHA of `base...head`, or None (unreadable). Resolved
        server-side (ADR 0078), never model-provided — and the SAME base the PR's hunks are
        cut from. Pre-existing scoping reads the cited files AT this SHA; a read it cannot
        make fails closed, so the finding keeps gating (#300)."""
        if not base or not head:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{quote(base, safe='')}...{quote(head, safe='')}",
                "--jq",
                ".merge_base_commit.sha",
            ]
        )
        if rc != 0:
            return None
        sha = out.strip()
        return sha if re.fullmatch(r"[0-9a-f]{7,40}", sha) else None

    async def _review_rules_block(self, repo: str, pr: int, base_ref: str, paths: list[str]) -> str:
        """Optional policy from the server-resolved base; no rules failure can void a round."""
        import base64

        try:
            if not base_ref:
                raise ValueError("base ref unavailable")
            # Unlike _read_blobs, preserve status so only a missing file is silent.
            rc, raw, err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/contents/.protoreview/rules.yaml?ref={quote(base_ref, safe='')}",
                    "--jq",
                    '(.encoding // "") + "\\u0000" + (.content // "")',
                ]
            )
            if rc != 0:
                if re.search(r"\b404\b", err):
                    return ""
                raise ValueError(f"rules read failed (rc {rc}): {err}")
            encoding, separator, payload = raw.partition("\x00")
            if not separator or encoding.strip() != "base64":
                raise ValueError("rules read returned no base64 content")
            text = base64.b64decode(payload).decode("utf-8")
            rules = _review_rules.parse_rules(text)
            return _review_rules.render_rules_block(_review_rules.group_by_rule(rules, paths))
        except Exception as exc:  # noqa: BLE001 — optional policy must never fail the round
            reason = " ".join(f"{type(exc).__name__}: {exc}".split())[:200]
            with contextlib.suppress(Exception):
                self.telemetry.emit("review_rules_invalid", repo=repo, pr=pr, reason=reason)
            return ""

    async def _read_blobs(self, repo: str, ref: str, paths) -> dict[str, str | None]:
        """{normalized path: text at `ref`}, None for anything that could not be read. Pinned
        to the server-side ref (ADR 0078); the content read `_finding_sources` uses, for the
        merge-base side of #300 scoping."""
        import base64

        out: dict[str, str | None] = {}
        for path in {str(p) for p in paths or [] if p}:
            rc, raw, _err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(ref, safe='')}",
                    "--jq",
                    '(.encoding // "") + "\\u0000" + (.content // "")',
                ]
            )
            encoding, _, payload = raw.partition("\x00")
            text: str | None = None
            if rc == 0 and encoding.strip() == "base64":
                try:
                    text = base64.b64decode(payload.strip()).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001 — an undecodable blob is a failed read
                    text = None
            out[_norm_path(path)] = text
        return out

    def _head_blobs_from_raw(self, raw: dict | None) -> dict[str, str | None]:
        """{normalized path: head text} from a `_finding_sources` result — reusing the blobs
        grounding already fetched this round, so scoping spends no extra head reads. An
        UNREADABLE combined read is None."""
        return {
            _norm_path(file): (blob if combined is not UNREADABLE and isinstance(blob, str) else None)
            for file, (blob, combined) in (raw or {}).items()
        }

    async def _pr_hunks(self, repo: str, pr: int) -> dict[str, list[tuple[int, int, int, int]]] | None:
        """The PR's own base→head hunk geometry per file (BOTH sides), or None (unreadable).

        Same `/files` patches `_pr_hunk_ranges` reads, through `parse_hunks` — `map_head_line_to_base`
        needs the OLD-side line numbers the padded ranges drop. None on any unreadable page ⇒ #300
        scoping stands down and every finding keeps gating."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/files",
                "--paginate",
                "--jq",
                ".[] | {filename: .filename, patch: .patch}",
            ]
        )
        if rc != 0:
            return None
        rows = gh_json_rows(out)
        if not rows:
            return None
        return parse_hunks([r for r in rows if isinstance(r, dict)])

    async def _delta_hunks(self, repo: str, base: str, head: str) -> dict[str, list[tuple[int, int, int, int]]] | None:
        """`base→head` hunk geometry per file, or None (unreadable). The re-anchoring counterpart of
        `_delta_ranges`: `map_base_line_to_head` maps a prior finding's line from the head it was
        raised at to the current head through these (#300 step 2). None is load-bearing — an
        unreadable delta means the prior cannot be re-anchored, so it keeps gating."""
        if not base or not head or base == head:
            return None
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{base}...{head}",
                "--jq",
                "[.files[]? | {filename: .filename, patch: .patch}]",
            ],
        )
        if rc != 0:
            return None
        try:
            files = json.loads(out)
        except json.JSONDecodeError:
            return None
        return parse_hunks(files) if isinstance(files, list) else None

    # ── incremental re-review (#313) ─────────────────────────────────────────

    async def _pr_file_rows(self, repo: str, pr: int) -> dict[str, _inc.FileRow] | None:
        """The PR's files at head with their blob SHAs and patches, or None (unreadable). The
        head side of the incremental cache key."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/files",
                "--paginate",
                "--jq",
                ".[] | {filename: .filename, sha: .sha, status: .status, "
                "previous_filename: .previous_filename, patch: .patch}",
            ]
        )
        if rc != 0:
            return None
        rows = gh_json_rows(out)
        return _inc.file_rows(rows) if rows else None

    async def _prior_file_rows(self, repo: str, merge_base: str, prior_head: str) -> dict[str, _inc.FileRow] | str:
        """The PR's files as they stood at `prior_head`, diffed from THIS head's merge-base, or
        the full-round reason when they cannot be trusted: the compare is unreadable, its own
        merge-base is not `merge_base` (the base moved since that round), or its list may be
        truncated."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{quote(merge_base, safe='')}...{quote(prior_head, safe='')}",
                "--jq",
                "{mb: .merge_base_commit.sha, files: [.files[]? | {filename: .filename, sha: .sha, "
                "status: .status, previous_filename: .previous_filename}]}",
            ]
        )
        if rc != 0:
            return _inc.FULL_UNREADABLE
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return _inc.FULL_UNREADABLE
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            return _inc.FULL_UNREADABLE
        if str(data.get("mb") or "") != merge_base:
            return _inc.FULL_BASE_MOVED
        if len(data["files"]) >= _inc.COMPARE_FILE_CAP:
            return _inc.FULL_TRUNCATED
        rows = _inc.file_rows(data["files"])
        return rows if rows is not None else _inc.FULL_UNREADABLE

    async def _residual_patches(self, repo: str, prior_head: str, head: str) -> dict[str, str] | None:
        """{path: prior→head patch}, or None when the push was not a fast-forward from
        `prior_head` (no clean delta to show), or the compare is unreadable or truncated."""
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{quote(prior_head, safe='')}...{quote(head, safe='')}",
                "--jq",
                "{status: .status, files: [.files[]? | {filename: .filename, patch: .patch}]}",
            ]
        )
        if rc != 0:
            return None
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or data.get("status") != "ahead":
            return None
        files = data.get("files")
        if not isinstance(files, list) or len(files) >= _inc.COMPARE_FILE_CAP:
            return None
        return {
            _norm_path(str(f.get("filename") or "")): str(f.get("patch") or "")
            for f in files
            if isinstance(f, dict) and f.get("filename")
        }

    async def _incremental_plan(
        self,
        repo: str,
        pr: int,
        facts: dict,
        head: str,
        history: list[dict],
        ours: list[dict],
        recipe: str,
        *,
        epic: bool,
        force: bool,
    ) -> _inc.Plan | None:
        """The #313 plan for this round: None when the flag is off or the allowlist skips
        this repo (today's path, untouched), otherwise a scoped or a full plan. Every read
        that fails returns a FULL plan. Never raises: a planning bug reviews the whole PR."""
        if not self.incremental_review_for(repo):
            return None
        try:
            if force:
                return _inc.Plan.full(_inc.FULL_SUMMON)  # an operator's re-sweep reviews everything
            if epic:
                return _inc.Plan.full(_inc.FULL_EPIC)
            if recipe != _inc.INCREMENTAL_RECIPE:
                return _inc.Plan.full(_inc.FULL_RECIPE)
            if not history:
                return _inc.Plan.full(_inc.FULL_FIRST)
            prior = history[-1]
            prior_head = str(prior.get("head") or "")
            body = next(
                (
                    str(r.get("body") or "")
                    for r in reversed(ours or [])
                    if str(r.get("head") or "") == prior_head and not r.get("promoted")
                ),
                "",
            )
            merge_base = await self._merge_base_sha(repo, str(facts.get("base_ref") or ""), head)
            if not merge_base or not prior_head:
                return _inc.Plan.full(_inc.FULL_UNREADABLE)
            prior_rows = await self._prior_file_rows(repo, merge_base, prior_head)
            if isinstance(prior_rows, str):
                return _inc.Plan.full(prior_rows)
            head_rows = await self._pr_file_rows(repo, pr)
            expected = int(facts.get("changed_files") or 0)
            if head_rows is not None and expected and len(head_rows) != expected:
                return _inc.Plan.full(_inc.FULL_TRUNCATED)  # the /files list stops at 3,000
            plan = _inc.select_scope(prior, head_rows, prior_rows, prior_recipe=_inc.recipe_of(body), recipe=recipe)
            if plan.scoped and plan.carried and self.grounding_enabled:
                # Re-ground the carries at THIS head: a row whose quoted evidence is gone is
                # dropped, not carried. An unreadable source keeps the row (fail closed: it gated).
                patches: dict[str, str] = {}
                raw = await self._finding_sources(repo, pr, head, plan.carried, patches_out=patches)
                grounded, _down, _unreadable = apply_grounding(
                    plan.carried, {f: v[1] for f, v in raw.items()}, patches="\n".join(patches.values())
                )
                _inc.drop_ungrounded_carries(plan, grounded)
            return plan
        except Exception:  # noqa: BLE001 — planning only ever narrows a round; failing it reviews in full
            log.exception("[pr-reviewer] incremental planning failed on %s#%s; reviewing in full", repo, pr)
            return _inc.Plan.full(_inc.FULL_UNREADABLE)

    async def _exists_at_base(self, finding: dict, base_sources: dict[str, str | None]) -> str:
        """Ask the #300 verifier whether `finding`'s defect ALREADY exists at the merge-base —
        `"yes"` | `"no"` | `"unsure"`. Only `"yes"` earns pre-existing; no verifier wired, a parse
        failure, an unrecognised answer, or an error all read `"unsure"` and keep the finding gating
        (fail closed). The verifier sees ONLY the base text (never the head), so the very change
        under review cannot talk it into `"yes"`."""
        verifier = self._base_verifier
        if verifier is None:
            return "unsure"
        try:
            answer = await verifier(finding, {k: v for k, v in (base_sources or {}).items() if isinstance(v, str)})
        except Exception:  # noqa: BLE001 — a verifier error must never fail the round
            log.exception("[pr-reviewer] #300 base verifier failed")
            return "unsure"
        norm = str(answer or "").strip().lower()
        return norm if norm in ("yes", "no") else "unsure"

    async def _classify_scopes(self, repo, pr, head, facts, findings, *, raw=None) -> set[int]:
        """Stamp `scope` (`in-diff` | `pre-existing`) IN PLACE on every blocking, non-nearby finding
        (#300). Recomputed EVERY round and fails CLOSED: a target carrying a `pre-existing` label is
        reset to in-diff first, so a stale relief never survives a round that does not re-derive it,
        and every early return (no targets, unreadable diff/merge-base, nothing eligible) leaves all
        targets in-diff (an absent/`in-diff` scope IS the gating default). A finding is relieved ONLY
        when the DETERMINISTIC precondition holds — `base_reproduction_precondition`: its cited line
        maps to the merge-base byte-identically and its claim names no changed file — AND the verifier
        then answers `yes`. Returns the ids stamped `pre-existing`."""
        targets = [
            f
            for f in findings or []
            if isinstance(f, dict)
            and str(f.get("severity") or "").lower() in ("blocker", "major")
            and not f.get("nearby")
        ]
        for f in targets:
            f["scope"] = IN_DIFF_SCOPE  # reset EVERY target every round — a stale/model relief never survives
        if not targets or self._base_verifier is None:
            # No verifier wired ⇒ nothing can ever be relieved to pre-existing, so skip the
            # /files + compare + merge-base + contents reads entirely — they only feed the
            # verifier. The reset above already ran, so this stays fail-closed: every target
            # keeps the in-diff default and goes on gating (#300).
            return set()
        hunks = await self._pr_hunks(repo, pr)
        if not hunks:
            return set()  # unreadable diff ⇒ nothing is provably pre-existing ⇒ all keep gating
        head_src = self._head_blobs_from_raw(raw)
        cited = {_norm_path(str(f.get("file") or "")) for f in targets if f.get("file")}
        missing = cited - set(head_src)
        if missing:
            head_src.update(await self._read_blobs(repo, head, missing))
        base_sha = await self._merge_base_sha(repo, str(facts.get("base_ref") or ""), head)
        if not base_sha:
            return set()  # merge-base unreadable ⇒ ambiguous ⇒ all keep gating
        base_src = await self._read_blobs(repo, base_sha, cited)
        changed = set(hunks)
        eligible = [
            f
            for f in targets
            if base_reproduction_precondition(
                f, hunks.get(_norm_path(str(f.get("file") or ""))), head_src, base_src, changed
            )
        ]
        if not eligible:
            return set()
        pre: set[int] = set()
        for f in eligible:
            if await self._exists_at_base(f, base_src) == "yes":
                f["scope"] = PRE_EXISTING_SCOPE
                pre.add(id(f))
        return pre

    async def _classify_prior_scopes(self, repo, pr, head, facts, history, priors) -> None:
        """Re-classify a PRIOR round's blocking findings against THIS head/merge-base (#300 steps 2+3).

        Each prior's `line` is from the head it was raised at; it is RE-ANCHORED to the current head
        through the raised-at→head diff (`map_base_line_to_head`, reusing the `since` provenance
        `since_ranges`/`prior_touched` key off). A prior whose delta is unreadable, or whose line the
        push since touched (maps to None), cannot be re-anchored and stays IN-DIFF — never classified.
        Re-anchoring never mutates the recorded `line` (the ledger matches priors on file+line): the
        re-anchored line rides a throwaway copy that `_classify_scopes` reads the current head with."""
        prior_head = str((last_substantive_round(history) or {}).get("head") or "")
        targets = [
            f
            for f in priors or []
            if isinstance(f, dict)
            and str(f.get("severity") or "").lower() in ("blocker", "major")
            and not f.get("nearby")
        ]
        for f in targets:
            if is_pre_existing(f):
                f["scope"] = IN_DIFF_SCOPE  # a stale pre-existing never survives a round (#300 step 3)
        if not targets:
            return
        since_heads = {str(f.get("since") or prior_head or "") for f in targets}
        since_hunks = {h: await self._delta_hunks(repo, h, head) for h in since_heads if h and h != head}
        pairs: list[tuple[dict, dict]] = []  # (original prior, re-anchored copy to classify)
        for f in targets:
            since = str(f.get("since") or prior_head or "")
            if not since or since == head:
                anchored = f.get("line")  # raised at THIS head already — no shift
            else:
                hunks_by_file = since_hunks.get(since)
                if hunks_by_file is None:
                    continue  # delta unreadable ⇒ cannot re-anchor ⇒ keep gating
                # A file the push did not touch keeps its line (None hunks ⇒ identity map).
                anchored = map_base_line_to_head(f.get("line"), hunks_by_file.get(_norm_path(str(f.get("file") or ""))))
                if anchored is None:
                    continue  # the push since touched the line ⇒ keep gating, do not classify
            pairs.append((f, {**f, "line": anchored}))
        if not pairs:
            return
        pre_ids = await self._classify_scopes(repo, pr, head, facts, [c for _o, c in pairs], raw=None)
        for orig, copy in pairs:
            if id(copy) in pre_ids:
                orig["scope"] = PRE_EXISTING_SCOPE

    async def _scope_pre_existing(self, repo, pr, head, facts, findings, reported, raw):
        """Classify this round's blocking findings — the record and the verdict list together
        (#300) → `(verdict findings, record, pre_existing)`.

        A finding positively shown `pre-existing` is stamped so in the RECORD (`reported`, what
        the board reads and the next round recalls), dropped from the VERDICT list, and returned
        for the "Pre-existing, not blocking" section.

        The verdict list holds grounding/line-correction COPIES that are not the same objects as
        their recorded rows, so each blocking copy is reset to in-diff FIRST — in place, before
        the first read that can raise — and then takes the scope its recorded row was re-derived
        to THIS round, matched by content; no matching row leaves it in-diff. A `scope:
        pre-existing` the model's report JSON (or a prior round) left on a verdict copy is thus
        wiped unless this round re-derives it against the merge-base. Without this a label the
        finding never earned would sail past `verdict_for` (which drops `is_pre_existing`) and
        silently clear a blocker the record still shows in-diff — and it survives even when
        `_classify_scopes` returns early (no verifier, nothing eligible) or raises, because the
        reset is a plain in-place mutation done before the await."""

        def _blocking(f: object) -> bool:
            return (
                isinstance(f, dict)
                and str(f.get("severity") or "").lower() in ("blocker", "major")
                and not f.get("nearby")
            )

        for f in findings:
            if _blocking(f):
                f["scope"] = IN_DIFF_SCOPE  # fail-closed reset; persists even if the classify below raises
        pre_ids = await self._classify_scopes(repo, pr, head, facts, reported, raw=raw)
        pre_existing = [f for f in reported if id(f) in pre_ids]
        scope_by_key = {_scope_key(f): str(f.get("scope") or "").strip().lower() for f in reported if _blocking(f)}
        kept: list[dict] = []
        for f in findings:
            if _blocking(f):
                # The record row's re-derived ruling wins; no matching row ⇒ in-diff (fail closed).
                f["scope"] = scope_by_key.get(_scope_key(f)) or IN_DIFF_SCOPE
                if is_pre_existing(f):
                    continue  # proven pre-existing THIS round ⇒ out of the verdict
            kept.append(f)
        return kept, reported, pre_existing

    @staticmethod
    def _parse_findings(output: str) -> list[dict]:
        """The report's findings, for the verdict — never FEWER than the report carries.

        The host's `parse_findings` is the normal reader (it coerces and picks the best
        array). But its fence pattern ends a block at the first ``` it meets, including
        one inside a JSON string, so a finding quoting stacked backticks makes it lose
        the findings block; when an earlier block (the dispositions array) still parses,
        its bare-array fallback never runs and it returns ZERO findings — a clean PASS
        over a report that carries a finding. Until v0.45.2 the plugin's own delivery
        check tripped on the same text and discarded the round; #162 fixed that check,
        which left this reader as the only thing standing between that report and a PASS.

        So the plugin reads the report too, with the line-anchored `fenced_blocks`, and
        takes whichever reader found MORE findings. Dropping a finding is the one failure
        this must not have; an extra look costs nothing.
        """
        from .verdicts import extract_findings_json

        own: list[dict] = []
        text = extract_findings_json(output)
        if text:
            try:
                own = [f for f in json.loads(text) if isinstance(f, dict) and ("claim" in f or "severity" in f)]
            except json.JSONDecodeError:
                own = []
        try:
            from graph.review.findings import parse_findings

            host = [f.to_dict() for f in parse_findings(output)]
        except Exception:  # noqa: BLE001 — host-free: the plugin's own read is all there is
            return own
        if len(own) == len(host) and any("raw_ids" in f for f in own):
            return own  # host schemas may discard the plugin-owned accounting metadata
        if len(own) > len(host):
            log.warning(
                "[pr-reviewer] the host parser read %d finding(s) where the report carries %d; using the report's",
                len(host),
                len(own),
            )
            return own
        return host

    # ── stale-head demotion: the PR moved while the panel ran (issue #82) ──────

    async def _stale_head_delta(self, repo: str, pinned: str, current: str) -> tuple[dict, int] | None:
        """(changed ranges, commit count) for pinned→current, or None (unreadable).

        A separate read from `_delta_ranges` because the synthesis header needs the
        COMMIT COUNT too, and both must come from the same compare — a count from one
        read and ranges from another could straddle yet another push.
        """
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/compare/{pinned}...{current}",
                "--jq",
                "{commits: .total_commits, files: [.files[]? | {filename: .filename, patch: .patch}]}",
            ],
        )
        if rc != 0:
            return None
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
            return None
        commits = payload.get("commits")
        return delta_ranges(payload["files"]), (commits if isinstance(commits, int) and commits >= 0 else 0)

    async def _abandon_superseded(
        self, repo: str, pr: int, head: str, watch: _RoundWatch, review_check_id: int | None
    ) -> str:
        """End a round whose PR moved past its head mid-panel (#245). Posts NO review: the
        partial result is never used, for this head or the new one. The `protoReview` run
        this round opened on the old head is concluded `neutral` so it does not dangle
        in_progress (#153). That is a check on a commit the PR no longer points at, not a
        verdict. The caller hands the slot to the new head (`_review_in_slot`)."""
        key = f"{repo}#{pr}"
        new = watch.superseded_by or ""
        self._superseded_to[key] = new
        self._newer_head_hint.pop(key, None)
        self.telemetry.emit(
            "superseded",
            repo=repo,
            pr=pr,
            sha=head,
            new_head=new,
            phase=watch.phase,
            cancelled=True,
            model_retries=self._round_retries(),
        )
        await self._conclude_review_check(
            repo,
            review_check_id,
            NEUTRAL,
            "Superseded — no verdict",
            f"The PR moved to `{new[:12]}` while the panel was reviewing `{head[:12]}`, so this round "
            f"was stopped before posting. The new head is reviewed on its own round.",
        )
        return f"drop:{DROP_SUPERSEDED}"

    async def _abandon_ended(
        self, repo: str, pr: int, head: str, ended: str, phase: str, review_check_id: int | None
    ) -> str:
        """End a round whose PR merged or was closed while it ran (#261). Posts NO review and
        hands off nothing: there is no head left to review. Recorded as `superseded` with
        `superseded: merged|closed`, and the round's `protoReview` run is concluded `neutral`
        so it does not dangle in_progress (#153)."""
        self._newer_head_hint.pop(f"{repo}#{pr}", None)
        self._ended_hint.pop(f"{repo}#{pr}", None)
        self.telemetry.emit(
            "superseded",
            repo=repo,
            pr=pr,
            sha=head,
            superseded=ended,
            phase=phase,
            cancelled=phase != "posting",
            model_retries=self._round_retries(),
        )
        await self._conclude_review_check(
            repo,
            review_check_id,
            NEUTRAL,
            f"PR {ended} — no verdict",
            f"The PR was {ended} while the panel was reviewing `{head[:12]}`, so this round posted nothing.",
        )
        return f"drop:{DROP_SUPERSEDED_MERGED if ended == 'merged' else DROP_SUPERSEDED_CLOSED}"

    async def _stale_head_guard(
        self, repo: str, pr: int, head: str, findings: list[dict]
    ) -> tuple[list[dict], str, bool]:
        """Re-resolve the PR's head at POST time → (findings, synthesis header, superseded).

        `superseded` is True when the PR head has MOVED past the one this round pinned — the
        verdict was verified against a commit the PR no longer has, so it must not post as a
        blocking CHANGES_REQUESTED on the new head (#209). False on the common unmoved case
        and when the current head is unreadable (degrade: post as-is rather than guess).

        The panel runs for minutes and the round pins `head` at dispatch, so a fix
        commit pushed while the finders run leaves the verdict verified against a head
        the PR no longer has. The promotion gate already refuses that verdict
        (`verdict_head != head_sha`), so nothing auto-approves off it — but the POSTED
        review still tells a human `confirmed` about code the push may have just fixed
        (protoAgent#2854 r2 and #2868 r2, one on an already-merged PR). Cheapest viable
        fix: post-filter, don't cancel — the round is already paid for.

        Resolved server-side (`_pr_facts`, the same read the round opened with) — never
        a model-supplied ref. Every failure DEGRADES to posting with a note, never
        raising: a lost verdict is worse than a stale-marked one (the #72 posture). And
        demotion itself fails CLOSED like every other relief here: an unreadable delta
        demotes nothing — the head having moved is stated, the findings keep their
        authority (the `converge` posture: no relief without a readable delta).
        """
        facts = await self._pr_facts(repo, pr)
        current = str(facts.get("head") or "") if facts else ""
        if not current:
            self.telemetry.emit("stale_head", repo=repo, pr=pr, sha=head, current=None, demoted=0)
            return (
                findings,
                (
                    f"The PR's current head could not be resolved at post time — this review was "
                    f"verified against `{head[:12]}` and may not reflect later pushes."
                ),
                False,
            )
        if current == head:
            return findings, "", False  # the common case: byte-identical body, no note, no event
        delta = await self._stale_head_delta(repo, head, current)
        if delta is None:
            self.telemetry.emit(
                "stale_head", repo=repo, pr=pr, sha=head, current=current, demoted=0, delta="unreadable"
            )
            return (
                findings,
                (
                    f"PR advanced during this round (`{head[:12]}` → `{current[:12]}`) and the delta "
                    f"could not be read — findings were verified against the older head and some may "
                    f"already be addressed."
                ),
                True,
            )
        ranges, commits = delta
        demoted = 0
        if isinstance(findings, list):
            findings, demoted = demote_stale_findings(findings, ranges)
        self.telemetry.emit("stale_head", repo=repo, pr=pr, sha=head, current=current, commits=commits, demoted=demoted)
        return (
            findings,
            (
                f"PR advanced {commits} commit(s) during this round (`{head[:12]}` → `{current[:12]}`); "
                f"{demoted} finding(s) in the delta were demoted to *possibly addressed*."
            ),
            True,
        )

    async def _post_verdict(
        self,
        repo: str,
        pr: int,
        head: str,
        verdict: str,
        findings: list[dict],
        recipe: str,
        brief: str = "",
        brief_found: bool = True,
        dispositions: list[dict] | None = None,
        truncated: bool = False,
        confined: list[dict] | None = None,
        notes: str = "",
        carried_lead: str = "",
        hold_blocks: bool = False,
        complete: bool = True,
        review_check_id: int | None = None,
        verified: bool = True,
        diff_id: str | None = None,
        coverage_gaps: dict[str, str] | None = None,
        lanes: int = 0,
        reaffirmed_from: str = "",
        disposition_token: str = "",
        accounting: dict | None = None,
        file_selection: list | None = None,
    ) -> bool:
        # Immediately before posting — the last moment a mid-round push can be caught.
        # The marker keeps the PINNED head on purpose: the round ran against it, and
        # rewriting it would tell the promotion gate the verdict covers code it never saw.
        findings, stale_note, superseded = await self._stale_head_guard(repo, pr, head, findings)
        if superseded:
            # The head this round pinned is not the one that will merge (#209). A blocking
            # CHANGES_REQUESTED here lands on the NEW head — code this panel never saw — so
            # the verdict posts as a non-blocking comment, and the current head is left with
            # no verdict of ours so `needs_backfill`/the sweep queue it for its own round.
            stale_note += (
                " This verdict is posted as a non-blocking comment against the superseded head; "
                "the current head is queued for its own review."
            )
            self.telemetry.emit("superseded", repo=repo, pr=pr, sha=head, verdict=verdict)
        if accounting is not None:
            _accounting.finalize(accounting, accounting.get("report_findings") or [], findings, stage="posted")
            if blocks := self._accounting_blocks(accounting):
                coverage_gaps = {**(coverage_gaps or {}), "finding_accounting": "; ".join(blocks)}
                complete = False
                if self._accounting_unverifies(accounting):
                    verified = False
                verdict = coverage_verdict(verdict, coverage_gaps)
        body = render_verdict_body(
            repo=repo,
            pr=pr,
            head_sha=head,
            verdict=verdict,
            findings=findings,
            brief=brief,
            brief_found=brief_found,
            dispositions=dispositions,
            truncated=truncated,
            shadow=self.shadow,
            recipe=recipe,
            confined=confined,
            notes=notes,
            carried_lead=carried_lead,
            complete=complete,
            verified=verified,
            stale_note=stale_note,
            diff_id=diff_id or "",
            coverage_gaps=coverage_gaps,
            file_selection=file_selection,
            lanes=lanes,
            reaffirmed_from=reaffirmed_from,
            disposition_token=disposition_token,
        )
        if accounting is not None:
            # Budget against the complete body, including its machine-readable ledger.
            # Keep the full provenance in telemetry even when the appendix cannot fit.
            self.telemetry.emit("finding_accounting", repo=repo, pr=pr, sha=head, accounting=accounting)
            body += _accounting.render(accounting, max_chars=max(0, 65536 - len(body)))
        event = "COMMENT"
        if not self.shadow and verdict == FAIL and not superseded:
            # A blocking verdict only against terminal CI (#863) — else comment now;
            # the next push/sweep re-evaluates. `superseded` (#209) forces a comment
            # regardless: a FAIL verified against a head the PR moved past must never block
            # the new head; that head is reviewed on its own round.
            checks = await self._checks_state(repo, head)
            event = "REQUEST_CHANGES" if checks in ("green", "failed", "no-checks") else "COMMENT"
        rc, err, attempts = await self._post_review_with_retry(repo, pr, head, event, body)
        if rc != 0:
            # The verdict is GONE — the panel ran, the judgement was made and paid for,
            # and the only copy of it was in this call frame (issue #72). ERROR, not
            # WARNING: a discarded verdict evaded every `grep ERROR` health check we had,
            # which is how three of them went unnoticed for hours on 2026-08-17.
            # `attempts` is what actually happened, not POST_MAX_ATTEMPTS — a 422 gives
            # up after one, and an alert that rounds that up to "3 attempts" is telling
            # the operator a story about a retry storm that never occurred.
            log.error(
                "[pr-reviewer] VERDICT LOST — posting %s on %s#%s failed after %d attempt(s): %s",
                event,
                repo,
                pr,
                attempts,
                err[-300:],
            )
            # `review_event`, not `event`: Telemetry.emit takes the event NAME first.
            self.telemetry.emit(
                "verdict-lost",
                repo=repo,
                pr=pr,
                sha=head,
                verdict=verdict,
                review_event=event,
                attempts=attempts,
                error=err[-300:],
            )
            await self._escalate(
                f"QA verdict LOST on {repo}#{pr} — the panel produced {verdict} on head "
                f"{head[:12]} and GitHub refused the post after {attempts} attempt(s). "
                f"The PR shows no verdict. Last error: {err[-200:]}",
                dedup_key=f"verdict-lost:{repo}#{pr}@{head}",
            )
            # Count only a refusal GitHub MEANS. A transient failure already exhausted
            # its retries above, and latching a PR out of review over a blip would turn
            # a degradation into a lasting gap.
            if not transient_gh_failure(rc, err):
                key = f"{repo}#{pr}@{head}"
                self._post_failures[key] = self._post_failures.get(key, 0) + 1
                if len(self._post_failures) > 1024:  # bounded, like the promote counter
                    self._post_failures = dict(list(self._post_failures.items())[-512:])
            # A verdict that never landed is, for the gate, an exhaustion: conclude the
            # check red rather than leave it dangling `in_progress` (which would read as
            # "still reviewing" — the very ambiguity #95 exists to remove).
            await self._conclude_review_check(
                repo,
                review_check_id,
                FAILURE,
                f"{verdict} verdict — post refused",
                f"The panel returned **{verdict}** for head `{head[:12]}`, but GitHub refused the "
                f"review post after {attempts} attempt(s), so no verdict is recorded on the PR.",
            )
            return False
        self._post_failures.pop(f"{repo}#{pr}@{head}", None)
        # A verdict exists now, so any "this PR has not been reviewed" notice we left on
        # an earlier exhausted head (#61) is stale and contradicts the review above it.
        await self._clear_exhaustion_comments(repo, pr)
        if not self.shadow and verdict != FAIL and not hold_blocks:
            # A cleared verdict must also LIFT our earlier block: PASS/WARN post as
            # COMMENT, and a comment never supersedes the same reviewer's REQUEST_CHANGES.
            # `hold_blocks` is the one exception — a clean PASS that silently dropped a
            # prior blocker/major has not earned the dismissal yet (issue #26).
            await self._dismiss_stale_blocks(repo, pr)
        if not self.shadow and verdict == FAIL and not superseded:
            # The mirror image of the dismissal above: a FAIL on the head must take back an
            # approve-on-green that an earlier clear round earned (issue #217).
            await self._retract_promotion(repo, pr, head)
        # The verdict landed — conclude the check with it (r2/r3). PASS/WARN clear the
        # gate; a FAIL holds it. This runs AFTER the post, so a check-write failure can
        # never cost the verdict (r7). The verdict text rides in the summary (r6).
        await self._conclude_review_check(
            repo,
            review_check_id,
            SUCCESS if verdict != FAIL else FAILURE,
            f"QA panel: {verdict}",
            self._review_check_summary(verdict, findings, coverage_gaps),
        )
        return True

    async def _post_review_with_retry(
        self, repo: str, pr: int, head: str, event: str, body: str
    ) -> tuple[int, str, int]:
        """POST the verdict review, retrying TRANSIENT refusals → (rc, last error, attempts).

        Bounded on purpose (issue #6: a promotion GitHub keeps refusing must not
        re-attempt forever). Only transient classes are retried — a 422 is GitHub
        telling us the request is wrong, and sleeping changes nothing.

        A review POST is NOT idempotent, so a retry is only safe when the previous
        attempt definitely did not land. A timeout is the one failure where that is
        unknown — we killed the call, GitHub may still have accepted it — so a timeout
        re-reads the PR before re-sending. Without that check the retry turns a
        timed-out-but-landed post into a duplicate review, which is the very pathology
        this release exists to stop. `while True` rather than a bounded `for`: every
        exit is an explicit return, so there is no unreachable tail.
        """
        attempt = 0
        while True:
            attempt += 1
            rc, out, err = await self._run_gh(
                ["api", f"repos/{repo}/pulls/{pr}/reviews", "-X", "POST", "-f", f"event={event}", "-f", f"body={body}"],
                timeout=60,
            )
            if rc == 0:
                if attempt > 1:
                    log.info("[pr-reviewer] posting %s on %s#%s succeeded on attempt %d", event, repo, pr, attempt)
                return 0, "", attempt
            # `gh` puts "Unprocessable Entity (HTTP 422)" on stderr and GitHub's actual
            # reason in the JSON on STDOUT, so logging stderr alone records that
            # something was refused and never why. `lock prevents review` sat in that
            # body unread while two PRs lost a verdict every 7 minutes (#78).
            err = _with_api_detail(err, out)
            if rc == 124:
                # Ambiguous: our timeout, not GitHub's refusal. Ask GitHub what it has.
                landed = await self._verdict_landed(repo, pr, head)
                if landed is True:
                    log.warning(
                        "[pr-reviewer] posting %s on %s#%s timed out but LANDED — not re-sending", event, repo, pr
                    )
                    return 0, "", attempt
                if landed is None:
                    # Cannot confirm either way. Re-sending risks a duplicate review,
                    # which is permanent; giving up loses the verdict, which escalates
                    # and is recoverable. Prefer the recoverable failure (issue #71).
                    return rc, f"{err} (post outcome unconfirmed — not re-sent)", attempt
            if attempt >= POST_MAX_ATTEMPTS or not transient_gh_failure(rc, err):
                return rc, err, attempt
            delay = POST_RETRY_BACKOFF_S[min(attempt - 1, len(POST_RETRY_BACKOFF_S) - 1)]
            log.warning(
                "[pr-reviewer] posting %s on %s#%s failed (attempt %d/%d), retrying in %ss: %s",
                event,
                repo,
                pr,
                attempt,
                POST_MAX_ATTEMPTS,
                delay,
                err[-200:],
            )
            await asyncio.sleep(delay)

    async def _verdict_landed(self, repo: str, pr: int, head: str) -> bool | None:
        """Did a verdict of ours for `head` reach the PR? None when we cannot tell.

        Only meaningful after an ambiguous POST (a timeout). Reuses the marker that
        `_our_reviews` already parses, so "did it land" is answered by the same source
        of truth that decides everything else about review history.
        """
        ours = await self._our_reviews(repo, pr)
        if ours is None:
            return None
        return any(r["head"] == head for r in ours)

    async def _clear_exhaustion_comments(self, repo: str, pr: int) -> None:
        """Delete our exhaustion notices once a real verdict lands (#54 follow-on to #61).

        The notice claims "this PR has not been reviewed". A verdict makes that false, and
        leaving it sitting above the review is worse than never posting it — a reader has
        to work out which of two contradictory bot comments is current.

        Every failure path LOGS. The notice is cosmetic, so a failure here must not fail
        the verdict that just posted; but swallowing `rc != 0` silently means a permanently
        contradictory PR with nothing in the log to explain it, which is how the original
        exhaustion silence went unnoticed for five weeks in the first place.
        """
        rc, out, err = await self._run_gh(
            ["api", f"repos/{repo}/issues/{pr}/comments", "--paginate", "--jq", ".[] | {id, body}"],
            timeout=60,
        )
        if rc != 0:
            log.warning("[pr-reviewer] listing comments to clear on %s#%s failed: %s", repo, pr, err[-300:])
            return
        # This read already used the one-object-per-line form (it is the shape the rest
        # of the file should have had all along); it now shares the parser. Clearing a
        # cosmetic notice is fail-open, so an unreadable list simply clears nothing.
        for item in gh_json_rows(out) or []:
            if not isinstance(item, dict) or EXHAUSTION_MARKER not in str(item.get("body") or ""):
                continue
            rc, _out, err = await self._run_gh(
                ["api", f"repos/{repo}/issues/comments/{item['id']}", "-X", "DELETE"], timeout=60
            )
            if rc != 0:
                log.warning("[pr-reviewer] clearing exhaustion notice on %s#%s failed: %s", repo, pr, err[-300:])

    async def _dismiss_stale_blocks(self, repo: str, pr: int) -> None:
        """Dismiss our own now-stale REQUEST_CHANGES reviews after a later head clears.
        With a `pull_request` branch rule active, changes-requested blocks the merge at
        ANY approval count, and only an APPROVE or a dismissal lifts it — never a
        comment. APPROVE stays reserved for the promotion owner, so the gate lifts
        itself by dismissal. Every non-dismissed blocker goes (GitHub rolls the
        reviewer's effective state back to the previous one otherwise)."""
        # Unreadable ⇒ dismiss nothing. Same shape as before (an unreadable read used
        # to yield `[]`, which also dismissed nothing), but now it says so (issue #71):
        # a block left standing is recoverable next tick, a wrongly-lifted one is not.
        for review in await self._our_reviews(repo, pr) or []:
            if review.get("state") != "CHANGES_REQUESTED" or not review.get("id"):
                continue
            rc, _out, err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/pulls/{pr}/reviews/{review['id']}/dismissals",
                    "-X",
                    "PUT",
                    "-f",
                    "message=Superseded — a later head cleared the QA panel (see the newest verdict).",
                    "-f",
                    "event=DISMISS",
                ],
                timeout=60,
            )
            if rc != 0:
                log.warning("[pr-reviewer] dismissing stale block on %s#%s failed: %s", repo, pr, err[-300:])
            self.telemetry.emit("dismissal", repo=repo, pr=pr, review_id=review["id"], ok=rc == 0)

    async def _retract_promotion(self, repo: str, pr: int, head: str) -> None:
        """A FAIL just landed on `head`: withdraw our approvals and fail the `QA panel` check.

        Approve-on-green can stand on a head whose later round FAILs: the gate approved
        the earlier clear round, then a re-review (a summon, a check re-run) found blocking
        defects on the SAME head. Before this, the PR carried an APPROVED review, a green
        `QA panel` check and a CHANGES_REQUESTED all at once (mythxengine-sdk#409, issue
        #217). The FAIL review itself does not fix either: posted as a comment (CI still
        pending) it leaves our approval as the reviewer's effective state, and the check is
        only rewritten by the sweep's promotion pass, which skips a PR that went draft — so
        the stale green stood for as long as the PR stayed in draft.

        Every non-dismissed APPROVED review of ours is dismissed, not only this head's:
        GitHub falls back to the reviewer's previous state when the latest is dismissed,
        which would be an older approval (the same reasoning as `_dismiss_stale_blocks`).
        Then the check is written as the gate's next pass would write it — strictest
        verdict for the head is FAIL, so `hold:no-clear-verdict` with a FAIL. Best-effort
        throughout, like every other write here: a failure is logged, and the next pass
        rewrites the check anyway.
        """
        for review in await self._our_reviews(repo, pr) or []:
            if review.get("state") != "APPROVED" or not review.get("id"):
                continue
            rc, _out, err = await self._run_gh(
                [
                    "api",
                    f"repos/{repo}/pulls/{pr}/reviews/{review['id']}/dismissals",
                    "-X",
                    "PUT",
                    "-f",
                    "message=Withdrawn — a later QA panel round FAILed this PR (see the newest verdict).",
                    "-f",
                    "event=DISMISS",
                ],
                timeout=60,
            )
            if rc != 0:
                log.warning("[pr-reviewer] withdrawing approval on %s#%s failed: %s", repo, pr, err[-300:])
            self.telemetry.emit(
                "dismissal", repo=repo, pr=pr, sha=head, review_id=review["id"], kind="approval", ok=rc == 0
            )
        if self.promotion_owner:
            await self._publish_qa_check(repo, head, check_for(HOLD_NO_CLEAR_VERDICT, verdict=FAIL))
            await self._disarm_auto_merge(repo, pr, head)

    async def _auto_merge_enabled(self, repo: str, pr: int) -> bool | None:
        """Is GitHub auto-merge enabled on the PR? None = could not read."""
        rc, out, _err = await self._run_gh(["api", f"repos/{repo}/pulls/{pr}", "--jq", ".auto_merge != null"])
        answer = out.strip().lower() if rc == 0 else ""
        return {"true": True, "false": False}.get(answer)

    async def _disarm_auto_merge(self, repo: str, pr: int, head: str) -> None:
        """A FAIL landed: turn off GitHub auto-merge on the PR (issue #235).

        Approve-on-green arms native auto-merge when it promotes onto `main`. Withdrawing the
        approval and failing `QA panel` (`_retract_promotion`) stops the merge only where
        `QA panel` is a REQUIRED check; elsewhere the armed auto-merge lands the PR the
        moment the remaining requirements go green — over a standing FAIL. Disarmed whoever
        armed it: a FAIL on the head is a reason for any pending auto-merge to stop, and a
        human can re-arm it deliberately.

        Unknown state fails closed (we try to disarm). Degrades, never raises: a refusal is
        logged, telemetered and escalated — an armed auto-merge over a FAIL is exactly the
        merge this gate exists to stop, so it must not fail quietly.
        """
        enabled = await self._auto_merge_enabled(repo, pr)
        if enabled is False:
            return
        rc, _out, err = await self._run_gh(["pr", "merge", str(pr), "--repo", repo, "--disable-auto"], timeout=30)
        self.telemetry.emit(
            "auto_merge_disabled", repo=repo, pr=pr, sha=head, ok=rc == 0, known_enabled=enabled is True
        )
        if rc == 0:
            return
        log.warning("[pr-reviewer] disabling auto-merge on %s#%s after a FAIL failed: %s", repo, pr, err[-300:])
        if enabled is None and "not enabled" in err.lower():
            return  # we could not read the state, and GitHub says there was nothing to disarm
        await self._escalate(
            f"pr-reviewer: a FAIL verdict posted on {repo}#{pr} @{head[:7]} but disabling its GitHub "
            f"auto-merge was refused — the PR may still merge over the FAIL. Disable it by hand. "
            f"Last error: {err[-200:]}",
            dedup_key=f"pr-reviewer-disarm-auto-merge:{repo}#{pr}@{head}"[:96],
        )

    # ── re-gate: arm a block the CI clock beat us to (issue #16) ──────────────

    async def evaluate_regate(self, repo: str, pr: int) -> str:
        """Post the blocking review a pending-CI FAIL couldn't post at review time.

        `_post_verdict` must decide COMMENT vs REQUEST_CHANGES the moment the panel
        lands, and #863 forbids blocking against non-terminal CI — so a fast reviewer
        (verdict in ~10s, CI still queued) posts a comment and the gate never arms.
        This is the mirror of `_dismiss_stale_blocks`: that one LIFTS our block when a
        later head clears, this one ARMS it when the checks we were waiting on finish.

        The stored verdict body is re-posted verbatim (plus a one-line note): the
        judgement was already made and paid for — only the GitHub review event changes.
        """
        if self.shadow:
            return HOLD_REGATE_SHADOW
        if not self.regate_enabled:
            return HOLD_REGATE_DISABLED
        facts = await self._pr_facts(repo, pr)
        why = ineligible_reason(facts)
        if why:
            self.telemetry.emit("regate", repo=repo, pr=pr, decision="hold:pr-not-eligible", why=why)
            return "hold:pr-not-eligible"
        head = str(facts["head"])
        ours = await self._our_reviews(repo, pr)
        if ours is None:
            # Blind: `latest` would read as "no FAIL standing" and silently skip a
            # re-gate that IS owed. Hold and re-look next tick (issue #71).
            self.telemetry.emit("regate", repo=repo, pr=pr, sha=head, decision=HOLD_REVIEWS_UNREADABLE)
            return HOLD_REVIEWS_UNREADABLE
        latest = ours[-1] if ours else None
        if not latest or latest["head"] != head or latest["verdict"] != FAIL:
            # No FAIL standing against the current head — a later PASS/WARN supersedes
            # (and `_dismiss_stale_blocks` already handled any block it left behind).
            return HOLD_REGATE_NO_FAIL
        if any(r.get("state") == "CHANGES_REQUESTED" and r["head"] == head for r in ours):
            return HOLD_REGATE_ALREADY
        backoff_key = f"{repo}#{pr}@{head}"
        if self._regate_failures.get(backoff_key, 0) >= REGATE_MAX_FAILURES:
            self.telemetry.emit("regate", repo=repo, pr=pr, sha=head, decision=HOLD_REGATE_BACKOFF)
            return HOLD_REGATE_BACKOFF
        checks = await self._checks_state(repo, head)
        if checks is None:
            decision = HOLD_REGATE_CHECKS_UNKNOWN
        elif checks == "pending":
            decision = HOLD_REGATE_CHECKS_PENDING
        else:
            decision = REGATE
        if decision != REGATE:
            self.telemetry.emit("regate", repo=repo, pr=pr, sha=head, decision=decision)
            return decision
        note = (
            f"_Checks are terminal ({checks}) — arming the FAIL verdict below as a blocking review "
            f"(it posted as a comment while CI was still pending)._\n\n"
        )
        # The stored verdict (including its ledger/accounting) can already fill the
        # GitHub body limit. Omit only the optional note when it cannot fit; never
        # truncate the judgement or prevent its promotion to a blocking review.
        body = latest["body"]
        if len(note) + len(body) <= 65536:
            body = note + body
        rc, _out, err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr}/reviews",
                "-X",
                "POST",
                "-f",
                "event=REQUEST_CHANGES",
                "-f",
                f"body={body}",
            ],
            timeout=60,
        )
        if rc != 0:
            failures = self._regate_failures.get(backoff_key, 0) + 1
            self._regate_failures[backoff_key] = failures
            if len(self._regate_failures) > 1024:  # bounded, like the promote counter
                self._regate_failures = dict(list(self._regate_failures.items())[-512:])
            log.warning(
                "[pr-reviewer] re-gate REQUEST_CHANGES on %s#%s failed (%d/%d): %s",
                repo,
                pr,
                failures,
                REGATE_MAX_FAILURES,
                err[-300:],
            )
            if failures >= REGATE_MAX_FAILURES:
                await self._escalate(
                    f"pr-reviewer: re-gate keeps failing on {repo}#{pr} @{head[:7]} ({failures}× — backing off "
                    f"until a new head). A FAIL verdict is standing but NOT blocking. Last error: {err[-200:]}",
                    dedup_key=f"pr-reviewer-regate-backoff:{backoff_key[:64]}",
                )
            self.telemetry.emit("regate", repo=repo, pr=pr, sha=head, decision="error:regate-failed")
            return "error:regate-failed"
        self._regate_failures.pop(backoff_key, None)
        self.telemetry.emit("regate", repo=repo, pr=pr, sha=head, decision=REGATE, checks=checks)
        return REGATE

    # ── promotion (edge + sweep share this) ───────────────────────────────────

    async def _rerun_contradicted_verify(
        self, runner, recipe: str, inputs: dict, result: dict, *, repo: str, pr: int, head: str
    ) -> dict:
        """A verifier that answered `nothing-to-verify` over a synthesis carrying findings
        (#167) is re-run ALONE: the finders' and synthesizer's outputs are seeded, so only
        `verify` and `report` run again — seconds, where the panel is minutes. Bounded by
        `verify_reruns`. A host whose runner cannot seed (protoAgent < #3571) still counts
        the contradiction; either way, a round that stays contradicted posts exactly as
        today (`verified=false`, held), never as clean — unless its report ALSO lost every
        finding, in which case the dispatcher voids the round (#306, below).

        Also triggered (#306) when the verifier annotated NOTHING over a non-empty
        synthesis without saying `nothing-to-verify` — a prose "the findings were not
        included in the input" reply (`verifier_ignored_synthesis`). The re-run is the
        same restated handover, and a re-run that still annotates nothing has not cleared.
        """
        steps = result.get("steps") if isinstance(result.get("steps"), dict) else {}
        if "verify" not in steps or "synthesize" not in steps:
            return result

        def _unverified(verify_out: str, synth: list[dict]) -> bool:
            return verifier_contradicts_synthesis(verify_out, synth) or verifier_ignored_synthesis(verify_out, synth)

        synthesized = self._parse_findings(str(steps.get("synthesize") or ""))
        if not _unverified(str(steps.get("verify") or ""), synthesized):
            return result
        if not _accepts_keyword(runner, "seed_outputs") or self.verify_reruns <= 0:
            self.telemetry.emit(VERIFY_CONTRADICTED, repo=repo, pr=pr, sha=head, attempt=0, rerun=False, cleared=False)
            return result
        seeded = {k: str(v) for k, v in steps.items() if k not in ("verify", "report")}
        # Not a byte-for-byte repeat (#182): the identical request reproduced the identical
        # contradiction (2 of 2, and #384's separate panels agree), while the same payload
        # in any other shape reads fine. The re-run hands the verifier the SAME array,
        # restated — an explicit count first, no delegation banner, no prose brief.
        seeded["synthesize"] = restate_findings(synthesized) + _accounting.restate_dispositions(steps.get("synthesize"))
        self.report_phase("verify")  # the seeded re-run runs only verify + report
        for attempt in range(1, self.verify_reruns + 1):
            try:
                async with asyncio.timeout(self.panel_attempt_timeout_s):
                    again = await self._invoke_runner(
                        runner, recipe, inputs, seed_outputs=seeded, seed_source=result, authored={"synthesize"}
                    )
            except Exception as exc:  # noqa: BLE001 — a failed re-run leaves the original round
                log.warning("[pr-reviewer] %s#%s verify re-run %d failed: %s", repo, pr, attempt, exc)
                break
            again_steps = again.get("steps") if isinstance(again.get("steps"), dict) else {}
            if again.get("failed") or "verify" not in again_steps or not again.get("output"):
                break
            cleared = not _unverified(str(again_steps["verify"] or ""), synthesized)
            if cleared:
                # Only a re-run that VERIFIED replaces the round's verify and report. A re-run
                # that contradicted again wrote its report over a "nothing-to-verify" reply
                # and, on protoAgent#3591, carried 1 of the 2 findings the original carried —
                # adopting it would drop a finding on the fail-closed path. The original
                # round (all findings, `verified=false`) stands until something verifies.
                result = {
                    **result,
                    "output": again["output"],
                    "isolation_gaps": {
                        **{k: v for k, v in result.get("isolation_gaps", {}).items() if k not in ("verify", "report")},
                        **again["isolation_gaps"],
                    },
                    # Composite outputs retain their original segment identities. They
                    # must not be attributed to the first invocation's construction.
                    "context_adoptions": {
                        **result.get("context_adoptions", {}),
                        **{
                            k: {
                                "run_id": again.get("run_id"),
                                "review_context": again.get("review_context"),
                                "tool_receipts": again.get("tool_receipts"),
                            }
                            for k in ("verify", "report")
                        },
                    },
                    "steps": {**steps, **{k: v for k, v in again_steps.items() if k in ("verify", "report")}},
                    "timings": {**(result.get("timings") or {}), **(again.get("timings") or {})},
                    "degraded": [*(result.get("degraded") or []), *(again.get("degraded") or [])],
                }
                steps = result["steps"]
            self.telemetry.emit(
                VERIFY_CONTRADICTED,
                repo=repo,
                pr=pr,
                sha=head,
                attempt=attempt,
                rerun=True,
                restated=True,
                cleared=cleared,
            )
            if cleared:
                return result
        # Still contradicted after the restated re-run (#189: 1 in 11). Every fresh round
        # on this shape has verified — the contradiction is a property of the verify turn,
        # not the PR — and the sweep re-dispatches nothing for a head that holds a verdict,
        # so a held PASS here waits for a person. One fresh panel, counted like any attempt.
        if not self.verify_fallback_panel:
            return result
        try:
            async with asyncio.timeout(self.panel_attempt_timeout_s):
                fresh = await self._invoke_runner(runner, recipe, inputs)
        except Exception as exc:  # noqa: BLE001 — a failed fallback leaves the restated round
            log.warning("[pr-reviewer] %s#%s verify fallback panel failed: %s", repo, pr, exc)
            return result
        fresh_steps = fresh.get("steps") if isinstance(fresh.get("steps"), dict) else {}
        if (
            fresh.get("failed")
            or "verify" not in fresh_steps
            or "synthesize" not in fresh_steps
            or not fresh.get("output")
        ):
            return result
        fresh_synth = self._parse_findings(str(fresh_steps.get("synthesize") or ""))
        cleared = not _unverified(str(fresh_steps.get("verify") or ""), fresh_synth)
        self.telemetry.emit(
            VERIFY_CONTRADICTED,
            repo=repo,
            pr=pr,
            sha=head,
            attempt=self.verify_reruns + 1,
            rerun=True,
            fallback=True,
            cleared=cleared,
        )
        # The fresh panel is a whole round: its finders, synthesis and report replace the
        # contradicted round's — whichever way its verifier went, it is the newer evidence.
        return fresh

    def _round_in_flight(self, repo: str, pr: int) -> bool:
        """Is a panel round for this PR dispatched and unfinished, or queued to run?

        Two in-memory sources, no GitHub read. The chokepoint slot is the one every round
        takes (push, backfill, summon) and frees only when the round ends, however it ends.
        The panel queue adds a summon or backfill still WAITING for a cross-PR slot: it has
        not taken the chokepoint slot yet, but it will run a panel on this PR, and approving
        in the gap is the same race (issue #217). Webhook entries are left to the chokepoint:
        the webhook takes a queue slot for EVERY pull_request action (labeled, edited, ...)
        before filtering, so counting its waiters would hold promotion behind events that
        never run a panel; a webhook round that does run takes the chokepoint slot.

        Both sources are per-process, which is the scope the reviewer runs in (one machinery
        per state home, issue #198); a restart forgets them, and also kills the round they
        describe.
        """
        if self.chokepoint.in_flight(repo, pr):
            return True
        queue = self.panel_sem
        if isinstance(queue, PanelQueue):
            return queue.has_round_for(repo, pr, exclude_kinds=("webhook",))
        return False

    async def _recheck_priors(
        self,
        runner,
        recipe: str,
        inputs: dict,
        steps: dict,
        output: str,
        reported: list[dict],
        relistings: list[tuple[int, dict]],
        unaccounted: list[dict],
        *,
        ranges: dict | None,
        since_ranges: dict | None,
        repo: str,
        pr: int,
        head: str,
        round_number: int,
        disputed: set[str] | None = None,
        accounting: dict | None = None,
        isolation_gaps: dict[str, str] | None = None,
        seed_source: dict | None = None,
    ) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        """(reported, unaccounted, cleared, deferred) — prior blocker/majors re-verified at
        THIS head before they are re-asserted (#218, #220, #232 ask 5).

        Two kinds of prior are in question. A verdict-less RE-LISTING (the report carried an
        `open` prior into its findings after the verify step, so no verifier saw it) would
        otherwise block on a claim about code that may be gone (protoAgent#4017 r2). An
        UNACCOUNTED prior — one this round did not credibly fix or refute — would otherwise be
        carried forever when the panel's `fixed` cannot be proven mechanically (a fix 13 lines
        from the cited line, protoAgent#3811) or the prior was never verified to begin with
        (protoContent#565). Each gets ONE seeded verify step — the finders and the report are
        not re-run — over just those priors, restated without their earlier ruling.

        Fail-CLOSED throughout: no seeding host, the knob off, a crashed or empty re-check, or
        a prior the verifier did not rule on ⇒ that prior is treated exactly as before. Only a
        `refuted` that `recheck_clears` honours clears anything.

        `disputed` (#234): anchors a SAME-head round refuted with evidence. Such a prior is
        re-checked even when it is confirmed on unmoved code, and a verifier `refuted` clears it.
        """
        disputed = disputed or set()

        def _disputed(prior: dict) -> bool:
            # by `row_names`, so a dispute of a drifted anchor reaches its prior (#260)
            return any(row_names({"prior": a}, prior) for a in disputed)

        relisted_priors = [p for _, p in relistings]
        targets: list[tuple[str, int]] = [("relisted", k) for k in range(len(relistings))]
        targets += [
            ("prior", k)
            for k, m in enumerate(unaccounted)
            if not any(same_prior(m, p) for p in relisted_priors)
            and needs_recheck(m, ranges, since_ranges, disputed=_disputed(m))
        ]
        targets = targets[:MAX_PRIOR_RECHECK]
        candidates = [
            recheck_payload(reported[relistings[k][0]] if kind == "relisted" else unaccounted[k]) for kind, k in targets
        ]
        rulings: list[dict | None] = [None] * len(candidates)
        reason = ""
        if not candidates:
            reason = "nothing-to-recheck"
        elif not self.prior_recheck:
            reason = "disabled"
        elif not _accepts_keyword(runner, "seed_outputs") or "verify" not in steps or "synthesize" not in steps:
            reason = "cannot-seed"
        else:
            # Everything but `verify` is seeded — `report` too, with this round's own output,
            # so the engine runs exactly one step and the round's report is untouched.
            seeded = {k: str(v) for k, v in steps.items() if k != "verify"}
            seeded["synthesize"] = restate_findings(candidates)
            seeded["report"] = output
            self.report_phase("verify")
            try:
                async with asyncio.timeout(self.panel_attempt_timeout_s):
                    again = await self._invoke_runner(
                        runner, recipe, inputs, seed_outputs=seeded, seed_source=seed_source, authored={"synthesize"}
                    )
            except Exception as exc:  # noqa: BLE001 — a failed re-check leaves the priors as they were
                log.warning("[pr-reviewer] %s#%s prior re-check failed: %s", repo, pr, exc)
                again = {}
                reason = "crashed"
            again_steps = again.get("steps") if isinstance(again.get("steps"), dict) else {}
            verify_out = str(again_steps.get("verify") or "")
            if not reason and (again.get("failed") or not verify_out.strip()):
                reason = "no-verify-output"
            context_gaps = again.get("isolation_gaps", {})
            if isolation_gaps is not None:
                isolation_gaps.update({f"prior-recheck:{sid}": why for sid, why in context_gaps.items()})
            if context_gaps.get("verify") or context_gaps.get("execution"):
                reason = reason or "isolation-unverified"
            if not reason:
                rulings = align_recheck(candidates, self._parse_findings(verify_out))
        ruling_for = dict(zip(targets, rulings))

        cleared: list[dict] = []
        deferred: list[dict] = []
        drop: set[int] = set()
        out = list(reported)
        settled: list[dict] = []  # priors a re-listing already settled
        for k, (i, prior) in enumerate(relistings):
            ruling = ruling_for.get(("relisted", k))
            outcome, value = resolve_relisting(out[i], prior, ruling, ranges, since_ranges)
            if outcome == "cleared":
                _accounting.dispose(accounting, out[i], "refuted", "prior relisting cleared by recheck", ruling)
                drop.add(i)
                cleared.append({**prior, "recheck_note": (ruling or {}).get("note", "")})
                settled.append(prior)
            elif outcome == "deferred":
                _accounting.dispose(
                    accounting, out[i], "unsupported", "unverified relisting deferred to prior debt ledger", value
                )
                drop.add(i)
                deferred.append(value)
                settled.append(prior)  # carried by `deferred`, named once
            elif outcome in ("confirmed", "inherited"):
                # The round's own finding, now with a ruling — judged by the verdict like any
                # other; `carried_by: synthesizer` keeps it out of the verify-coverage count
                # (the main verify step never saw it) and out of `carried_debt`.
                out[i] = {**value, "carried": True, "carried_by": "synthesizer"}
        out = [f for j, f in enumerate(out) if j not in drop]
        still: list[dict] = []
        for k, prior in enumerate(unaccounted):
            if any(same_prior(prior, p) or matches_group(p, prior) for p in settled):
                continue  # its re-listing was settled above — the same prior, one outcome
            ruling = ruling_for.get(("prior", k))
            if ruling and recheck_clears(prior, ruling["verdict"], ranges, since_ranges, disputed=_disputed(prior)):
                cleared.append({**prior, "recheck_note": ruling.get("note", "")})
                continue
            if ruling and ruling["verdict"] == "confirmed":
                # The fresh ruling replaces the stale record, so a note that said "unverified —
                # 404" no longer describes it (#260 `evidence_unverified`).
                prior = {k2: v for k2, v in prior.items() if k2 not in ("raised_unverified", "source_unavailable")}
                prior["verdict"] = "confirmed"
                prior["note"] = f"{ruling.get('note') or ''} — {RECHECK_CONFIRMED_NOTE}".lstrip(" —")
                prior["rechecked"] = "confirmed"
            still.append(prior)
        if candidates:
            verdicts = [r["verdict"] if r else "" for r in rulings]
            self.telemetry.emit(
                "prior_recheck",
                repo=repo,
                pr=pr,
                sha=head,
                round=round_number,
                candidates=len(candidates),
                relisted=len(relistings),
                ran=not reason,
                reason=reason or None,
                confirmed=verdicts.count("confirmed"),
                refuted=verdicts.count("refuted"),
                uncertain=verdicts.count("uncertain"),
                unruled=verdicts.count(""),
                cleared=len(cleared),
                deferred=len(deferred),
            )
        return out, still, cleared, deferred

    async def evaluate_promotion(self, repo: str, pr: int) -> str:
        """One PR through the approve-on-green pure function; applies only when we own
        promotion AND not shadow. Every hold is telemetered (the dry-run evidence)."""
        # Short-circuit BEFORE any GitHub read when promotion is structurally impossible:
        # not the owner, or in shadow. `promotion_decision` returns HOLD_NOT_OWNER first
        # thing in that case regardless of facts/reviews/checks/threads, so the four reads
        # below are pure waste on every sweep pass for every PR. On a non-owner/shadow
        # posture that was the bulk of the sweep's GitHub traffic (audit: 62% of promotion
        # evals). Same decision, same telemetry — just without the I/O.
        if not (self.promotion_owner and not self.shadow):
            self.telemetry.emit("promotion", repo=repo, pr=pr, decision=HOLD_NOT_OWNER)
            return HOLD_NOT_OWNER
        facts = await self._pr_facts(repo, pr)
        why = ineligible_reason(facts)
        if why:
            self.telemetry.emit("promotion", repo=repo, pr=pr, decision="hold:pr-not-eligible", why=why)
            return "hold:pr-not-eligible"
        head = str(facts["head"])
        ours = await self._our_reviews(repo, pr)
        if ours is None:
            # `promoted` below is computed FROM `ours`, so a blind pass reads as
            # "never promoted" and re-approves a head we already approved — the exact
            # every-tick re-approval loop the marker-parse regression caused (issue #71).
            self.telemetry.emit("promotion", repo=repo, pr=pr, sha=head, decision=HOLD_REVIEWS_UNREADABLE)
            return HOLD_REVIEWS_UNREADABLE
        # The latest PANEL ROUND decides — not `ours[-1]`, which can be our own promotion
        # body (marker-bearing, no findings). Same shadowing that made delta re-reviews
        # recall nothing before #24; here it would silently promote with an empty
        # findings list and defeat the carry-forward below.
        history = panel_rounds(ours)
        # PASS/WARN are non-blocking (promotable — Quinn's WARN "does NOT block merge");
        # a latest FAIL holds until a re-review clears it.
        latest = history[-1] if history else None
        # Strictest-verdict-wins for the CURRENT head (issue #89). When the newest round
        # is for the current head, re-derive its verdict as the STRICTEST across EVERY
        # panel round that names this head. `panel_rounds` folds a head's reviews into
        # one round keeping whichever GitHub returned LAST — a last-writer-wins race when
        # two reviews land concurrently for the same head. A PASS arriving after a
        # co-landed FAIL would otherwise shadow it and auto-approve straight past the
        # blocker. Fails closed: FAIL > WARN > PASS, the harsher verdict wins the tie. A
        # stale-head `latest` is left untouched — it holds regardless of its verdict.
        # A zero-finding incomplete round (the coverage cap alone) drops out once a
        # COMPLETE round exists for the head, so one blind lane cannot hold the head at
        # hold:incomplete-coverage forever (qaEngineer#59) — see `strictest_head_round`.
        if latest is not None and latest["head"] == head:
            latest = strictest_head_round(ours, head) or latest
        clear = latest if latest and latest["verdict"] in (PASS, WARN) else None
        promoted = any(r["state"] == "APPROVED" and r["head"] == head for r in ours)
        obs = Observations(
            head_sha=head,
            checks_state=await self._map_checks_for_promotion(repo, head),
            unresolved_threads=await self._unresolved_threads(repo, pr),
            verdict_head=clear["head"] if clear else None,
            verdict_promoted=promoted,
            promotion_owner=self.promotion_owner and not self.shadow,
            # Only a clear verdict from a COMPLETE panel may auto-approve (#49): an
            # incomplete pass (a finder was down) holds until a full pass clears the head.
            complete=bool(clear.get("complete", True)) if clear else True,
            verified=bool(clear.get("verified", True)) if clear else True,
            # A round dispatched and unfinished has not spoken yet — `clear` is the newest
            # COMPLETE round, and the running one may FAIL it (issue #217).
            round_in_flight=self._round_in_flight(repo, pr),
            # A clear verdict whose own record still carries a confirmed prior blocker/major
            # (#218/#220) — an explicit hold now, not a side effect of `verified=false`.
            carried_debt=bool(carried_debt(clear)) if clear else False,
        )
        backoff_key = f"{repo}#{pr}@{head}"
        if self._promote_failures.get(backoff_key, 0) >= PROMOTE_MAX_FAILURES:
            self.telemetry.emit("promotion", repo=repo, pr=pr, sha=head, decision=HOLD_PROMOTE_BACKOFF)
            return HOLD_PROMOTE_BACKOFF
        decision = promotion_decision(obs)
        self.telemetry.emit("promotion", repo=repo, pr=pr, sha=head, decision=decision)
        # Promotion holds on ANY open thread (fail-closed, above), but the `QA panel` check
        # speaks only for the PANEL — so a thread another reviewer opened must not fail it
        # (issue #105). Split the open threads by server-side authorship into the panel's
        # own vs. everyone else's, and hand the OWN count to the mapping. Read only when the
        # decision actually turns on threads, so the common paths pay nothing for it.
        panel_unresolved = await self._panel_owned_unresolved(repo, pr) if decision == HOLD_THREADS_UNRESOLVED else None
        # The gate GitHub can enforce (checks.py). Written from the SAME decision that
        # drives approve-on-green — one judgement, published two ways — and before the
        # early return, so a hold is what the check reports too. It deliberately does not
        # wait on the APPROVE below: the check states what the PANEL concluded about this
        # head, which is true whether or not the courtesy review posts.
        record = None
        if not obs.round_in_flight and not any(r["head"] == head for r in ours):
            record = await self._record_outcome(repo, pr, facts, head)
        if record is None or not record[0].startswith("hold-"):
            await self._publish_qa_check(
                repo,
                head,
                check_for(
                    decision,
                    # The latest verdict FOR THIS HEAD — a stale one is not this head's.
                    verdict=(latest["verdict"] if latest and latest["head"] == head else None),
                    unresolved=obs.unresolved_threads,
                    panel_unresolved=panel_unresolved,
                    # Whether the automatic re-run for an unverified head is still to come (#220).
                    verify_retry=verify_retry_state(ours, head) if decision == HOLD_UNVERIFIED else "",
                ),
            )
        if decision != PROMOTE:
            # Recheck every guard before re-arming an approved head after a hold.
            # The existing approval remains deduplicated.
            if (
                decision == HOLD_ALREADY_PROMOTED
                and facts.get("auto_merge") is False
                and not merge_held(facts)
                and not release_branch(facts)
                and promotion_decision(replace(obs, verdict_promoted=False)) == PROMOTE
            ):
                await self._arm_promotion_auto_merge(repo, pr, facts)
            return decision
        verdict = clear["verdict"] if clear else PASS
        # A promoted WARN carries its findings forward (issue #22). Otherwise the PR
        # reads APPROVED seconds after a confirmed finding lands and the finding has no
        # consumer at all — which is how projectBoard-plugin#80 shipped a defect. The
        # marker gains `findings=N` so merge tooling can gate on "approved WITH findings"
        # without parsing prose. Deliberately NOT a block: this session showed a
        # hallucinated blocker surviving two rounds, so gate rigidity must not outrun
        # verdict reliability.
        open_findings = [f for f in (clear.get("findings") or []) if isinstance(f, dict)] if clear else []
        marker = f"<!-- protoagent-qa-review head={head} verdict={verdict} promoted=true"
        if open_findings:
            marker += f" findings={len(open_findings)}"
        body = (
            f"{marker} -->\n"
            f"Promoting the {verdict} verdict for head `{head[:12]}`: all checks terminal-green, "
            f"zero unresolved review threads. (approve-on-green)"
            f"{render_promotion_findings(open_findings)}"
        )
        rc, _out, err = await self._run_gh(
            ["api", f"repos/{repo}/pulls/{pr}/reviews", "-X", "POST", "-f", "event=APPROVE", "-f", f"body={body}"],
            timeout=60,
        )
        if rc != 0:
            failures = self._promote_failures.get(backoff_key, 0) + 1
            self._promote_failures[backoff_key] = failures
            if len(self._promote_failures) > 1024:  # bounded, like the chokepoint
                self._promote_failures = dict(list(self._promote_failures.items())[-512:])
            log.warning(
                "[pr-reviewer] promotion APPROVE on %s#%s failed (%d/%d): %s",
                repo,
                pr,
                failures,
                PROMOTE_MAX_FAILURES,
                err[-300:],
            )
            if failures >= PROMOTE_MAX_FAILURES:
                await self._escalate(
                    f"pr-reviewer: promotion APPROVE keeps failing on {repo}#{pr} @{head[:7]} "
                    f"({failures}× — backing off until a new head). Last error: {err[-200:]}",
                    dedup_key=f"pr-reviewer-promote-backoff:{backoff_key[:64]}",
                )
            return "error:approve-failed"
        self._promote_failures.pop(backoff_key, None)
        await self._arm_promotion_auto_merge(repo, pr, facts)
        return PROMOTE

    async def _arm_promotion_auto_merge(self, repo: str, pr: int, facts: dict) -> None:
        armed = False
        held = merge_held(facts)
        opt_in = self._auto_merge_opt_in(repo, facts)
        skipped = ""
        if release_branch(facts):
            # Release PRs are merged by hand, pinned to the reviewed head (issue #396).
            skipped = AUTO_MERGE_SKIP_RELEASE_BRANCH
            log.info(
                "[pr-reviewer] not arming auto-merge on %s#%s: head branch %r is a release "
                "branch — release PRs are merged by hand",
                repo,
                pr,
                str(facts.get("head_ref") or ""),
            )
        elif not held and str(facts.get("base_ref") or "") == "main" and opt_in != "none":
            # Quinn's last step: arm native squash auto-merge — but only onto main
            # (stacked PRs excluded; #901's scope lesson) and only where the repo
            # (`auto_merge_repos`) or the PR (`auto_merge_label`) opted in: the App can
            # now write Contents everywhere, so an un-asked arm would merge any PASS.
            # Best-effort: a repo with auto-merge disabled just declines.
            rc2, _o, _e = await self._run_gh(["pr", "merge", str(pr), "--repo", repo, "--auto", "--squash"], timeout=30)
            armed = rc2 == 0
        self.telemetry.emit(
            "promoted",
            repo=repo,
            pr=pr,
            sha=facts["head"],
            auto_merge_armed=armed,
            auto_merge_opt_in=opt_in,
            merge_held=held,
            **({"auto_merge_skipped": skipped} if skipped else {}),
        )

    # ── the dispatch-path `protoReview` check (#95) ───────────────────────────

    async def _start_review_check(self, repo: str, sha: str) -> int | None:
        """Open an `in_progress` `protoReview` check run for this head → its id, or None.

        Posted for every panel that proceeds past the drop/skip gates, regardless of
        shadow/ownership: unlike the `QA panel` promotion gate, this check is driven by
        the review itself (the same `_review` call opens AND concludes it), so it never
        dangles and is safe to require even in shadow mode.

        Degrades, never raises (r7): a failure is logged at WARNING and returns None; the
        review is the job and must not be lost to bookkeeping. A None id makes every later
        `_conclude_review_check` a no-op, so the whole lifecycle no-ops without the App
        permission rather than half-writing a check that can never conclude.
        """
        rc, out, err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/check-runs",
                "-X",
                "POST",
                "-f",
                f"name={REVIEW_CHECK_NAME}",
                "-f",
                f"head_sha={sha}",
                "-f",
                f"status={IN_PROGRESS}",
                "--jq",
                ".id",
            ],
            timeout=60,
        )
        if rc != 0:
            # A missing `checks: write` on the App installation lands here; name the
            # permission once you read the log rather than leaving a bare 403.
            log.warning(
                "[pr-reviewer] could not open the %s check on %s@%s (needs App permission `Checks: read & write`): %s",
                REVIEW_CHECK_NAME,
                repo,
                sha[:7],
                err[-200:],
            )
            return None
        try:
            check_run_id = int(str(out).strip())
        except (TypeError, ValueError):
            log.warning(
                "[pr-reviewer] %s check create on %s@%s returned no id (%r) — cannot conclude it",
                REVIEW_CHECK_NAME,
                repo,
                sha[:7],
                (out or "")[:80],
            )
            return None
        self.telemetry.emit("review_check", repo=repo, sha=sha, status=IN_PROGRESS, check_run_id=check_run_id)
        return check_run_id

    async def _conclude_review_check(
        self, repo: str, check_run_id: int | None, conclusion: str, title: str, summary: str
    ) -> None:
        """PATCH the `protoReview` check to completed+conclusion. Degrades, never raises (r7).

        `check_run_id is None` (the open never succeeded) is a no-op — the verdict still
        posted, which is the job; the check is bookkeeping. A failed PATCH is logged at
        WARNING and swallowed for the same reason.
        """
        if check_run_id is None:
            return
        rc, _out, err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/check-runs/{check_run_id}",
                "-X",
                "PATCH",
                "-f",
                f"status={COMPLETED}",
                "-f",
                f"conclusion={conclusion}",
                "-f",
                f"output[title]={title}",
                "-f",
                f"output[summary]={summary}",
            ],
            timeout=60,
        )
        if rc != 0:
            log.warning(
                "[pr-reviewer] could not conclude the %s check (%s) on %s via id %s: %s",
                REVIEW_CHECK_NAME,
                conclusion,
                repo,
                check_run_id,
                err[-200:],
            )
            return
        self.telemetry.emit(
            "review_check", repo=repo, status=COMPLETED, conclusion=conclusion, check_run_id=check_run_id
        )

    @staticmethod
    def _review_check_summary(verdict: str, findings: list[dict] | None, gaps: dict[str, str] | None = None) -> str:
        """The `output.summary` for a concluded check — carries the verdict text (r6), and
        says so when a lane did not deliver a full pass, so a green check never reads as
        full coverage it did not have (#117)."""
        n = len([f for f in (findings or []) if isinstance(f, dict)])
        tail = f" ({n} finding{'s' if n != 1 else ''})" if n else ""
        coverage = (
            f" Coverage was incomplete — {', '.join(f'`{s}`' for s in gaps)} did not complete a full "
            "pass, so this is not a clean pass."
            if gaps
            else ""
        )
        if gaps and any(sid.startswith("context:") for sid in gaps):
            coverage = (
                " Coverage was incomplete — runner independence is unverified; see the isolation Gaps in the review."
            )
        if verdict == FAIL:
            return (
                f"The QA panel returned **{verdict}** — blocking defects stand against this "
                f"head{tail}. See the review for details; push a fix to clear it.{coverage}"
            )
        return f"The QA panel returned **{verdict}**{tail}. See the review for details.{coverage}"

    async def publish_queued_check(self, repo: str, head: str, ahead: int, eta_s: float | None) -> None:
        """Publish the `QA panel` check as `queued` while this head waits for a panel slot (#209).

        Called best-effort, from OUTSIDE the PanelQueue lock, the moment a round has to wait
        (webhook `_PanelSlot.on_wait`). Without it GitHub shows nothing for a queued head and
        `Review at head` reads "no QA panel verdict", so an operator cannot tell a queued
        review from a dead one.

        Rides the SAME gate as the rest of the QA-panel check: a `queued` REQUIRED status in a
        repo we do not drive would block every merge there forever, so it publishes only when
        we own the gate (`qa_check` on, promotion-owner, not shadow) — the same posture
        `evaluate_promotion` takes before it ever writes this check. It also holds the allowlist
        rail `handle_pr_event` holds before it ever looks a PR up: the webhook takes the panel
        slot for EVERY pull_request event — unmanaged repos included — before that gate has run,
        so without this an unmanaged repo would get a GitHub write on our credentials (#209).

        Publishes through the SAME idempotent-by-state path (`_publish_qa_check`), which degrades
        rather than raising, so a publish failure is logged and never blocks or fails the round
        (r3). `only_if_unstarted` is the second half of the fix: a redelivery of a dispatch
        action can wait behind the queue while the head's own panel is already `in_progress` (or
        has concluded), and a bare publish would rewrite that live check BACKWARDS to "Queued
        behind N" that no round then moves forward — so the queued write is refused once the
        check has started. Once the slot is acquired the normal in_progress/completed flow PATCHes
        this same run forward (r4).
        """
        if not head or not (self.qa_check and self.promotion_owner and not self.shadow):
            return
        if bad_repo(repo) or (self.repos and repo not in self.repos):
            return
        await self._publish_qa_check(repo, head, queued_run(ahead, eta_s), only_if_unstarted=True)

    async def _publish_qa_check(
        self,
        repo: str,
        sha: str,
        run: CheckRun,
        *,
        only_if_open: bool = False,
        only_if_unstarted: bool = False,
        never_reopen: bool = False,
    ) -> None:
        """Publish (or update) this head's `QA panel` check run. Degrades, never raises.

        Idempotent by state, not by call: the sweep re-evaluates every open PR every few
        minutes, and re-POSTing would stack a new check run per pass — GitHub keeps them
        all, so a week-old PR would carry hundreds and the PR's check list would become
        unreadable. So: read ours for this SHA, PATCH it when what we would say changed,
        and write nothing at all when it hasn't.

        `only_if_open` is for the close path: it may finish a run that is still waiting,
        and must never create one or overwrite a verdict that already concluded.

        `only_if_unstarted` is for the `queued` publish (#209): it may create or refresh a run
        that has not started, but must NEVER move one BACKWARDS — once the panel opened this
        head's check `in_progress` (or concluded it), a late/duplicate queued write would rewrite
        a live check to "Queued behind N" that no round then advances.

        `never_reopen` is for the round-start `reviewing` publish (#268): it may create a run or
        advance a queued/in-progress one, but leaves a CONCLUDED verdict alone — a summon on a
        cleared head must not flip its green check back to pending; the gate refresh after the
        round writes whatever that round decides.
        """
        if not self.qa_check:
            return
        rc, out, _err = await self._run_gh(
            [
                "api",
                f"repos/{repo}/commits/{sha}/check-runs?check_name={quote(CHECK_NAME)}",
                "--jq",
                ".check_runs[0] | {id: .id, status: .status, conclusion: .conclusion, title: .output.title}",
            ],
        )
        existing: dict = {}
        if rc == 0 and out.strip() and out.strip() != "null":
            try:
                parsed = json.loads(out)
            except json.JSONDecodeError:
                parsed = None
            # Anything but an object means the read didn't answer the question we asked
            # (a jq that matched nothing, a shape change) — treat it as "no run yet" and
            # create one, rather than subscripting whatever came back.
            existing = parsed if isinstance(parsed, dict) else {}
        if only_if_open and (not existing.get("id") or existing.get("status") == COMPLETED):
            return
        if never_reopen and existing.get("status") == COMPLETED:
            return
        if only_if_unstarted and existing.get("id") and existing.get("status") in (IN_PROGRESS, COMPLETED):
            # The head's panel has already opened (or concluded) this check; a `queued` write
            # here would move it backwards to "Queued behind N" and dangle (#209). Leave it.
            return
        if (
            existing.get("status") == run.status
            and (existing.get("conclusion") or None) == run.conclusion
            and (existing.get("title") or "") == run.title
        ):
            return  # already says exactly this
        fields = [
            "-f",
            f"status={run.status}",
            "-f",
            f"output[title]={run.title}",
            "-f",
            f"output[summary]={run.summary}",
        ]
        if run.conclusion:
            fields += ["-f", f"conclusion={run.conclusion}"]
        if existing.get("id"):
            args = ["api", f"repos/{repo}/check-runs/{existing['id']}", "-X", "PATCH", *fields]
        else:
            args = [
                "api",
                f"repos/{repo}/check-runs",
                "-X",
                "POST",
                "-f",
                f"name={CHECK_NAME}",
                "-f",
                f"head_sha={sha}",
                *fields,
            ]
        rc, _out, err = await self._run_gh(args, timeout=60)
        if rc != 0:
            # A missing `checks: write` on the App installation lands here on every pass;
            # say which permission, once you read the log, rather than a bare 403.
            log.warning(
                "[pr-reviewer] could not publish the %s check on %s@%s (needs App permission "
                "`Checks: read & write`): %s",
                CHECK_NAME,
                repo,
                sha[:7],
                err[-200:],
            )
            return
        self.telemetry.emit(
            "qa_check", repo=repo, sha=sha, status=run.status, conclusion=run.conclusion or "", title=run.title
        )

    async def _map_checks_for_promotion(self, repo: str, sha: str) -> str | None:
        # Preserve no-checks as a distinct hold: terminal for the QA check, but
        # NEVER green for promotion (fails closed).
        return await self._checks_state(repo, sha)

    # ── backfill: a first review for a PR no live event ever reached (issue #17) ──

    async def needs_backfill(self, repo: str, pr: int) -> str | None:
        """The head SHA to review, or None when this PR already has a current verdict.

        `hold:no-clear-verdict` is otherwise terminal: dispatch actions only fire for
        live webhook events, so a PR opened before the reviewer existed — or while it
        was down, or whose panel exhausted — holds on every tick, forever, and can
        never be promoted. Cheap checks first; this runs per-PR per-pass.
        """
        facts = await self._pr_facts(repo, pr)
        why = ineligible_reason(facts)
        if why:
            # Previously returned None with NO telemetry, so a permanently-skipped PR
            # (a locked conversation, say) looked exactly like one the sweep never
            # reached. `locked` is worth a log line because it is not self-correcting.
            self.telemetry.emit("drop", repo=repo, pr=pr, reason=DROP_PR_NOT_ELIGIBLE, why=why, action=BACKFILL_ACTION)
            if why == "locked":
                log.info("[pr-reviewer] %s#%s is locked — GitHub refuses reviews there; skipping", repo, pr)
            elif why == "archived":
                log.info("[pr-reviewer] %s#%s is in an archived repo — GitHub refuses writes there; skipping", repo, pr)
            return None
        head = str(facts["head"])
        ours = await self._our_reviews(repo, pr)
        if ours is None:
            # Reviews unreadable ⇒ we cannot know whether a verdict exists, and
            # backfilling on a guess costs a full panel AND posts a duplicate review
            # on a PR that may already be reviewed (issue #71). The cost is asymmetric:
            # a skipped backfill is retried on the very next tick, a spurious one is
            # permanent on the PR. Fail CLOSED and wait for a readable pass.
            return None
        if any(r["head"] == head for r in ours):
            return None  # a verdict for the CURRENT head exists — nothing to backfill
        # A reviewer of record still owns this head (#318): don't take a panel slot to hold.
        record = await self._record_outcome(repo, pr, facts, head, publish_hold=not self._round_in_flight(repo, pr))
        if record is not None and record[0].startswith("hold-"):
            return None
        return head

    async def backfill_review(self, repo: str, pr: int, head: str) -> str:
        """Review a PR the sweep found without a verdict — same path as the edge, so
        every guard (self-authored, eligibility, cooldown, in-flight) still applies.

        The sweep is already bounded to `backfill_per_pass` reviews and runs them
        serially, but those panels share a process with the webhook's — so a backfill
        firing during a webhook burst would push total concurrency past the cap. When
        `build_routers` injected a `panel_sem`, the backfill queues behind the SAME
        cross-PR bound (#96); with none injected it runs unbounded, as before.
        """
        # PR-wide, not sha-keyed (#258). A chokepoint slot is keyed by the sha its caller
        # admitted with, and the webhook admits with the EVENT's sha while its round reviews
        # the head it resolves. A queued push for an older head (protoAgent#4023: `4c8ac0c1`)
        # got its panel slot after the PR had moved on, so its round reviewed `9e890531`
        # under a slot keyed `4c8ac0c1`. The backfill's sha-keyed `admit(9e890531,
        # supersede_stale=True)` read that as an older head in flight and ran a SECOND panel
        # on the same sha (the #89 duplicate). It also ran a parallel panel next to a
        # genuinely older-head round (data-plugin#1). Now ANY round for the PR, running or
        # queued (`_round_in_flight`: chokepoint + panel queue), keeps the backfill out.
        # A newer head is not lost: the hint makes the running round check its head at its
        # next boundary, or on the supersede poll, and hand its slot to the new head (#245).
        # If that round finishes instead, the next sweep pass backfills the head as before.
        if self._round_in_flight(repo, pr):
            if head not in self.chokepoint.held_shas(repo, pr):
                self._hint_newer_head(repo, pr, head)
            self.telemetry.emit("drop", repo=repo, pr=pr, sha=head, reason=DROP_IN_FLIGHT, action=BACKFILL_ACTION)
            return f"drop:{DROP_IN_FLIGHT}"
        decision = self.chokepoint.admit(repo, pr, head)
        if decision != "accept":
            self.telemetry.emit("drop", repo=repo, pr=pr, sha=head, reason=decision, action=BACKFILL_ACTION)
            return f"drop:{decision}"
        self.telemetry.emit("backfill", repo=repo, pr=pr, sha=head)
        sem = self.panel_sem
        try:
            if isinstance(sem, PanelQueue):
                # The tracked slot registers this backfill in the queue's running/waiter
                # view (so GET /queue sees it) and emits its own `queued` telemetry.
                async with sem.slot(repo=repo, pr=pr, head=head, kind=BACKFILL_ACTION):
                    outcome = await self._review_in_slot(repo, pr, head)
            else:
                # A raw semaphore (a test injection) or None — the legacy path, unchanged:
                # `locked()` is True exactly when no slot is free, i.e. this panel WILL wait —
                # the queue-depth signal the operator reads out of the panel stats.
                if sem is not None and sem.locked():
                    self.telemetry.emit("queued", kind=BACKFILL_ACTION, repo=repo, pr=pr, sha=head)
                slot = sem if sem is not None else contextlib.nullcontext()
                async with slot:
                    outcome = await self._review_in_slot(repo, pr, head)
        finally:
            self.chokepoint.done(repo, pr, head)
        self._refresh_after_round(repo, pr, outcome)
        return outcome

    def _detach_backfill(self, repo: str, pr: int, head: str) -> str:
        """Start a backfill panel WITHOUT waiting for it, so the sweep pass moves on.

        A panel takes 5–15 minutes, plus however long it waits for a `panel_sem` slot. Run
        inline, one backfill froze the whole level pass for that long — and the pass is also
        the ONLY thing that re-gates a FAIL or promotes a clear verdict, for every PR in every
        repo. Under a review flood the sweep went from ~80 gate decisions per 10 minutes to
        none: complete PASS verdicts sat unpromoted for 20+ minutes behind someone else's
        backfill, and a re-gate — "the merge-race is live NOW" — waited just as long.

        Safe to detach: `backfill_review` admits through the chokepoint before its first
        await, so a webhook or a later pass reaching the same PR drops as `in-flight`, never
        a second panel. Outstanding backfills are capped at `backfill_per_pass`.
        """
        if len(self._backfills) >= max(1, self.backfill_per_pass):
            return BACKFILL_DEFERRED
        task = asyncio.ensure_future(self.backfill_review(repo, pr, head))
        self._backfills.add(task)

        def _settled(t: asyncio.Task) -> None:
            self._backfills.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("[pr-reviewer] detached backfill of %s#%s failed", repo, pr, exc_info=t.exception())

        task.add_done_callback(_settled)
        return BACKFILL_STARTED

    def _refresh_after_round(self, repo: str, pr: int, outcome: str) -> None:
        """Refresh the gate once a round has ended and freed its slot (#268) — unless it FAILed.

        A FAIL writes its own gate inline, before it returns (`_retract_promotion`: the check
        red, every standing approval withdrawn). A refresh after it adds nothing and can only
        race it: GitHub can serve the reviews list without the FAIL just posted (and a FAIL
        that failed to post leaves the older PASS standing), so `evaluate_promotion` would
        read a clear verdict and APPROVE beside the FAIL — the #217 shape. Every other
        outcome (PASS/WARN, a reaffirm, a drop) leaves the gate to the refresh.
        """
        if outcome.rsplit(":", 1)[-1] == FAIL:
            return
        self.request_gate_refresh(repo, pr, reason=outcome)

    def request_gate_refresh(self, repo: str, pr: int, *, reason: str = "") -> bool:
        """Re-publish this PR's gate (`evaluate_promotion`) now, not on the next sweep (#268).

        Called when a round ends (`_refresh_after_round`: every outcome but a FAIL, which
        writes its own gate) and when another check on the PR completes (CI going green is
        half of approve-on-green). Fire-and-forget: returns at once, never
        raises, and the sweep remains the backstop for anything this misses. Returns whether a
        refresh is now pending. A no-op when we do not own promotion or run in shadow:
        `evaluate_promotion` would only telemeter `hold:not-promotion-owner` there.
        """
        if not (self.promotion_owner and not self.shadow):
            return False
        # The allowlist gate, as on every event path: a check_run webhook for a repo we do
        # not manage must not trigger PR reads on our credentials.
        if bad_repo(repo) or (self.repos and repo not in self.repos):
            return False
        key = f"{repo}#{pr}"
        pending = self._gate_refreshes.get(key)
        if pending is not None and not pending.done():
            self._gate_dirty.add(key)
            return True
        try:
            task = asyncio.get_running_loop().create_task(self._refresh_gate(repo, pr, key, reason))
        except RuntimeError:  # no running loop (a sync caller in tests) — the sweep covers it
            return False
        self._gate_refreshes[key] = task

        def _settled(t: asyncio.Task) -> None:
            if self._gate_refreshes.get(key) is t:
                del self._gate_refreshes[key]

        task.add_done_callback(_settled)
        return True

    async def _refresh_gate(self, repo: str, pr: int, key: str, reason: str) -> None:
        while True:
            self._gate_dirty.discard(key)
            # The round that asked for this may still hold a slot for a moment: a summon's
            # panel-queue slot is released by its caller after `handle_summon` returns.
            # Evaluated now, the gate would read its own round as in flight.
            deadline = time.monotonic() + GATE_REFRESH_WAIT_S
            while self._round_in_flight(repo, pr):
                if time.monotonic() >= deadline:
                    # A newer round holds the PR; it refreshes the gate when it ends.
                    self.telemetry.emit("gate_refresh", repo=repo, pr=pr, reason=reason, decision=HOLD_ROUND_IN_FLIGHT)
                    return
                await asyncio.sleep(GATE_REFRESH_POLL_S)
            try:
                decision = await self.evaluate_promotion(repo, pr)
            except Exception:  # noqa: BLE001 — a refresh must never take anything down
                log.warning("[pr-reviewer] gate refresh failed on %s#%s", repo, pr, exc_info=True)
                return
            self.telemetry.emit("gate_refresh", repo=repo, pr=pr, reason=reason, decision=decision)
            if key not in self._gate_dirty:
                return
            reason = "coalesced"

    async def drain_gate_refreshes(self) -> None:
        """Wait for every pending gate refresh to settle — shutdown, and tests."""
        while self._gate_refreshes:
            await asyncio.gather(*list(self._gate_refreshes.values()), return_exceptions=True)

    async def drain_backfills(self) -> None:
        """Wait for every detached backfill to settle — shutdown, and tests."""
        while self._backfills:
            await asyncio.gather(*list(self._backfills), return_exceptions=True)

    async def _disarm_merge_hold(self, repo: str, pr: int) -> None:
        """Best-effort enforcement before any reconcile backfill or promotion work."""
        if self.shadow or not self.promotion_owner:
            return
        try:
            facts = await self._pr_facts(repo, pr)
            if not facts or facts.get("state") != "open" or facts.get("merged"):
                return
            if not merge_held(facts) or not facts.get("auto_merge"):
                return
            self.telemetry.emit("promotion", repo=repo, pr=pr, sha=facts.get("head"), decision=HOLD_MERGE_HOLD)
            rc, _out, err = await self._run_gh(["pr", "merge", str(pr), "--repo", repo, "--disable-auto"], timeout=30)
            if rc != 0:
                log.warning("[pr-reviewer] merge-hold disarm on %s#%s failed: %s", repo, pr, err[-300:])
        except Exception:  # noqa: BLE001 — a failed disarm must not stop reconciliation
            log.warning("[pr-reviewer] merge-hold disarm on %s#%s failed", repo, pr, exc_info=True)

    async def reconcile_pr(
        self, repo: str, pr: int, *, backfill_budget: int = 0, detach_backfill: bool = False
    ) -> tuple[str, int]:
        """One PR reconciled to the state its verdict implies. Returns (outcome, budget left).

        Order matters, and it is the cheap-and-decisive-first order:
          1. backfill — no verdict at all, so nothing downstream can decide anything
          2. re-gate  — a FAIL that isn't blocking yet (the merge-race is live NOW)
          3. promote  — a clear verdict on terminal-green (the existing behaviour)
        A backfilled PR skips 2 and 3 this pass: the fresh review just posted its own
        verdict through the normal path, and the next tick sees the settled state.
        """
        await self._disarm_merge_hold(repo, pr)
        if backfill_budget > 0:
            head = await self.needs_backfill(repo, pr)
            if head and (wait := self._exhaustion_backoff_left(repo, pr, head)) > 0:
                self.telemetry.emit(
                    "drop",
                    repo=repo,
                    pr=pr,
                    sha=head,
                    reason=DROP_EXHAUSTION_BACKOFF,
                    action=BACKFILL_ACTION,
                    wait_s=round(wait),
                )
                head = None
            if head:
                if detach_backfill:  # the sweep: see `_detach_backfill`
                    return self._detach_backfill(repo, pr, head), backfill_budget - 1
                return await self.backfill_review(repo, pr, head), backfill_budget - 1
        regated = await self.evaluate_regate(repo, pr)
        if regated == REGATE:
            # A block just went up; promotion on the same pass would be incoherent.
            return regated, backfill_budget
        decision = await self.evaluate_promotion(repo, pr)
        if decision == HOLD_UNVERIFIED:
            # A verifier flake holds the head and nothing else would ever re-run it (#220).
            # Spends the backfill budget like a backfill — it is a panel. With none left this
            # pass, the next tick tries again.
            retried = await self._retry_unverified(repo, pr, detach=detach_backfill, budget=backfill_budget)
            if retried in (VERIFY_RETRY_STARTED, VERIFY_RETRY_RAN):
                return decision, backfill_budget - 1
        return decision, backfill_budget

    async def _retry_unverified(self, repo: str, pr: int, *, detach: bool, budget: int) -> str | None:
        """The bounded automatic re-run for a head held at `hold:unverified` (#220).

        protoContent#565 and #568 sat ~10 hours "Not cleared yet": the round's verifier
        flaked, only a verified round posted AFTER it lifts that hold (#170), and nothing
        scheduled one — the head waited for a human to notice and type `@vera review`, or
        for a commit. This is that summon, without the human: one fresh panel per head,
        through the same path a summon takes (cooldown and reaffirm bypassed, the in-flight
        guard and the panel queue kept). A paused PR is not re-run — "stop reviewing this"
        outranks a retry nobody asked for. Bounded twice: `verify_retry_state` counts the
        head's unverified rounds on GitHub (one re-run, ever), and `_verify_retried` stops a
        re-run that crashed without posting from being re-scheduled every tick. When the
        re-run is unverified too, the operator is told once and the check title says so.
        """
        facts = await self._pr_facts(repo, pr)
        if ineligible_reason(facts):
            return None
        head = str(facts["head"])
        ours = await self._our_reviews(repo, pr)
        if ours is None:
            return None  # blind on our own history — no retry on a guess
        state = verify_retry_state(ours, head)
        key = f"{repo}#{pr}@{head}"
        if state == VERIFY_RETRY_EXHAUSTED:
            if key not in self._verify_escalated:
                _remember(self._verify_escalated, key)
                self.telemetry.emit("verify_retry", repo=repo, pr=pr, sha=head, outcome="exhausted")
                await self._escalate(
                    f"pr-reviewer: the verifier failed twice on {repo}#{pr} @{head[:7]} — the head holds at "
                    "hold:unverified and the panel will not re-run it on its own. Summon `@vera review` or push.",
                    dedup_key=f"pr-reviewer-unverified-twice:{repo}#{pr}@{head[:7]}",
                )
            return VERIFY_RETRY_GAVE_UP
        if state != VERIFY_RETRY_DUE or key in self._verify_retried or budget <= 0:
            return None
        if self.summon_enabled:
            from .summon import is_paused

            if is_paused(await self._pr_comments(repo, pr)):
                self.telemetry.emit("verify_retry", repo=repo, pr=pr, sha=head, outcome="paused")
                return None
        if detach and len(self._backfills) >= max(1, self.backfill_per_pass):
            return None  # the detached-panel cap is full; the next tick tries again
        _remember(self._verify_retried, key)
        self.telemetry.emit("verify_retry", repo=repo, pr=pr, sha=head, outcome="scheduled")
        if not detach:
            await self._run_verify_retry(repo, pr, head)
            return VERIFY_RETRY_RAN
        task = asyncio.ensure_future(self._run_verify_retry(repo, pr, head))
        self._backfills.add(task)

        def _settled(t: asyncio.Task) -> None:
            self._backfills.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("[pr-reviewer] unverified re-run of %s#%s failed", repo, pr, exc_info=t.exception())

        task.add_done_callback(_settled)
        return VERIFY_RETRY_STARTED

    async def _run_verify_retry(self, repo: str, pr: int, head: str) -> str:
        """One fresh panel on `head`, admitted and queued exactly like a summon (#220)."""
        decision = self.chokepoint.admit(repo, pr, head, bypass_cooldown=True)
        if decision != "accept":
            self.telemetry.emit("drop", repo=repo, pr=pr, sha=head, reason=decision, action=VERIFY_RETRY_ACTION)
            return f"drop:{decision}"
        sem = self.panel_sem
        try:
            if isinstance(sem, PanelQueue):
                async with sem.slot(repo=repo, pr=pr, head=head, kind=VERIFY_RETRY_ACTION):
                    outcome = await self._bounded_review(repo, pr, force=True)
            else:
                slot = sem if sem is not None else contextlib.nullcontext()
                async with slot:
                    outcome = await self._bounded_review(repo, pr, force=True)
        finally:
            self.chokepoint.done(repo, pr, head)
        self._refresh_after_round(repo, pr, outcome)
        return outcome

    async def sweep_once(self) -> int:
        """The 3-minute level pass: every open PR in every managed repo reconciled
        (backfill → re-gate → promote). Returns PRs evaluated. Never raises."""
        count = 0
        budget = self.backfill_per_pass
        for repo in await self.sweep_repos():
            try:
                rc, out, _err = await self._run_gh(
                    ["api", f"repos/{repo}/pulls?state=open&per_page=100", "--jq", "[.[].number]"]
                )
                numbers = json.loads(out) if rc == 0 else []
            except Exception:  # noqa: BLE001
                numbers = []
            for pr in numbers if isinstance(numbers, list) else []:
                try:
                    _outcome, budget = await self.reconcile_pr(
                        repo, int(pr), backfill_budget=budget, detach_backfill=True
                    )
                    count += 1
                except Exception:  # noqa: BLE001
                    log.exception("[pr-reviewer] sweep reconcile failed on %s#%s", repo, pr)
        return count


# How long the first sweep pass waits for the App token before going ahead without it.
# Bounded: a mint that keeps failing must not stall the sweep forever — it enumerates with
# whatever `gh` has (a PAT, or nothing) exactly as before, one log line later.
AUTH_READY_WAIT_S = 20.0


async def sweep_loop(
    dispatcher: Dispatcher,
    interval_s: int,
    stop_event: asyncio.Event,
    *,
    auth_ready: asyncio.Event | None = None,
    auth_ready_wait_s: float = AUTH_READY_WAIT_S,
) -> None:
    """The background surface body — single-flight by construction (one loop).

    The first pass waits (bounded) for `auth_ready`, which the App-auth surface sets once
    the installation token is published (issue #99). Without it the first enumeration ran
    ~600 ms before the token existed, failed, and swept 0 repos for a whole interval on
    every boot and every image roll."""
    if auth_ready is not None and not auth_ready.is_set():
        try:
            await asyncio.wait_for(auth_ready.wait(), timeout=auth_ready_wait_s)
        except asyncio.TimeoutError:
            log.warning(
                "[pr-reviewer] App token not ready after %.0fs; first sweep pass proceeds without it (issue #99)",
                auth_ready_wait_s,
            )
    while not stop_event.is_set():
        try:
            await dispatcher.sweep_once()
        except Exception:  # noqa: BLE001
            log.exception("[pr-reviewer] sweep pass failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass
