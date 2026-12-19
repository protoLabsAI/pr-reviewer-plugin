"""The protoPatch (`clawpatch`) structural pass — resolve, run, map (ADR 0078 B2).

protoPatch is the cross-file/systemic analysis engine a hunk-by-hunk diff read can't
match; here it joins the ADR 0077 review panel as a fifth, NON-LLM finder. This module
owns the deterministic machinery:

  - `resolve_pr_refs` — head+base SHAs from the PR via `gh`, SERVER-SIDE (the model
    never supplies a ref; a model-picked SHA is how you review the wrong code).
  - `run_clawpatch` — `clawpatch ci --provider gateway --json --state-dir <per-review>
    --since <baseSha>` in the cached checkout, under a hard wall-clock budget
    (SIGKILL past it; the CLI has no timeout flag of its own). The state dir is this
    pass's OWN scratch dir under the repo's (#223), never one shared between reviews.
  - `read_findings` / `map_finding` — `ci --json` emits COUNTS only, so the finding
    objects are read from `<state>/findings/*.json`, filtered to open items whose
    evidence touches this PR's changed files, and mapped into the ADR 0077 contract
    with `source: "protopatch"`.

Failure posture (ADR 0078 D3): every failure — timeout, missing binary, missing
gateway credentials, clone failure, non-zero exit — degrades to a typed
`PROTOPATCH UNAVAILABLE` message the structural-finder turns into a Gap + empty
findings array. The tool never raises: a starved structural pass must not void the
four-finder panel review.

Keep tool docstrings PLAIN string literals (an f-string docstring → __doc__ is None →
the tool ships with no description).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from .checkout_cache import CheckoutCache, CheckoutError, checkout_root_for, redact
from .gh_cli import bad_repo, resolve_token, run_gh
from .lintcheck import LintChecker, render_refuted
from .refutations import RefutationStore, _norm_path, premark_refuted
from .result_cache import StructuralResultCache, plugin_version, result_key, result_root_for

log = logging.getLogger("protoagent.plugins.pr_reviewer")

# protoPatch severity → the ADR 0077 scale.
SEVERITY_MAP = {"critical": "blocker", "high": "major", "medium": "minor", "low": "nit"}

# clawpatch exit codes (protoPatch docs/spec.md) → operator-readable reasons.
_EXIT_REASONS = {
    2: "invalid usage/config or git failure",
    3: "dirty worktree",
    # clawpatch raises exit 4 for EVERY provider failure — auth, an HTTP error, a failed
    # request, an empty reply, or a reply that isn't parseable JSON (its `provider-failure`
    # class). Naming only auth sent diagnosis the wrong way; the detail after this says which.
    4: "gateway provider failure: auth, HTTP error, or an unusable model reply",
    5: "gateway quota/rate limit",
    6: "tests/validation failed",
    7: "state lock conflict (another run in flight?)",
    8: "malformed provider output",
}

UNAVAILABLE_PREFIX = "PROTOPATCH UNAVAILABLE"
# The line `unavailable()` tells the relay to write INSTEAD of echoing the tool's text. A
# relay that obeys produces this and an empty array, with `UNAVAILABLE_PREFIX` nowhere in
# its reply — so an outage check that knows only the prefix reads a faithful relay of an
# outage as a clean, delivered, empty structural pass.
GAP_LINE_PREFIX = "Gap: structural pass unavailable"
# A pass that was CUT SHORT (budget SIGKILL, or a feature failed) after some features had already
# finished is not an outage: those features' findings are real and used to be thrown away with the
# whole pass (#205). `partial_result()` returns them under this prefix with an explicit Gap line,
# so the lane is still flagged incomplete (verdict capped at WARN) while its findings flow through.
PARTIAL_PREFIX = "PROTOPATCH PARTIAL"
GAP_PARTIAL_PREFIX = "Gap: structural pass partial"
# A third chance to be seen: the run header a partial result opens with. The relay is a model, and the
# failure that matters is one that drops BOTH markers above and reads as a clean, complete pass (the
# #138 fail-open class) — but it reliably echoes the header it is told to relay. Detection only: it
# carries no reason (see `_NO_REASON_MARKERS`).
PARTIAL_HEADER = "protoPatch structural pass partial on"
# Any one in the structural lane's output means the structural pass did not run in full.
STRUCTURAL_GAP_MARKERS = (UNAVAILABLE_PREFIX, GAP_LINE_PREFIX, PARTIAL_PREFIX, GAP_PARTIAL_PREFIX, PARTIAL_HEADER)
_NO_REASON_MARKERS = (PARTIAL_HEADER,)
# Feature statuses (clawpatch `featureStatuses`) that mean a review of the feature FINISHED.
COMPLETED_FEATURE_STATUSES = frozenset({"reviewed", "needs-fix"})


_URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+")
_ABS_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.@-]+/)+[\w.@-]*")
_MARKDOWN_RE = re.compile(r"[`*_\[\]|<>]")


def outage_reason(structural_output: str, limit: int = 180) -> str:
    """The reason a structural outage gave, fit to print in a PR comment — "" when none.

    Read from the lane's own Gap line (either marker). The text has been through the relay
    model and began as clawpatch's stderr, so it is untrusted display text: URLs and
    absolute paths are dropped (a PR is no place for the reviewer's gateway address or
    filesystem layout), markdown control characters are removed, and it is clipped. Tokens
    were already redacted at the source.
    """
    text = structural_output or ""
    for marker in STRUCTURAL_GAP_MARKERS:
        if marker in _NO_REASON_MARKERS:
            continue  # detection-only: what follows is a repo#pr, not a reason
        _before, found, after = text.partition(marker)
        if not found:
            continue
        reason = (after.splitlines() or [""])[0].lstrip(" —-:")
        reason = _ABS_PATH_RE.sub("(path)", _URL_RE.sub("(url)", reason))
        reason = " ".join(_MARKDOWN_RE.sub("", reason).split())
        if reason:
            return reason if len(reason) <= limit else reason[: limit - 1].rstrip() + "…"
    return ""


_EXIT_RE = re.compile(r"clawpatch exit (\d+)")
# The coverage a partial result puts at the FRONT of its Gap line, so the display clip in
# `outage_reason` can never drop it and `classify_outage` can strip it before matching.
_PARTIAL_LEAD_RE = re.compile(r"^\s*\d+ of \d+ features? reviewed\s*[—-]\s*", re.IGNORECASE)


def classify_outage(reason: str) -> str:
    """A countable class for a structural outage reason — "" when there was none.

    `outage_reason` is display text; this is the telemetry key (issue #205). Ten of the
    eighteen incomplete rounds in one week were `find_structural` outages, and telling a
    clawpatch per-request timeout (`exit 4 … no reply within the 270000ms gateway timeout`)
    from an auth failure (`exit 4 … 401`) or a missing binary meant grepping the container
    log, because the reviewed row only said `structural_unavailable: true`.

    Classes: `budget-timeout` (our SIGKILL), `feature-cap` (the plan left features unreviewed, #232),
    `not-installed`, `no-credentials`, `checkout`,
    `exit-N` for a clawpatch exit code, refined for exit 4 into `exit-4:gateway-timeout`
    (clawpatch's own provider timeout), `exit-4:gateway-<status>` (an HTTP error status the
    detail names — 401 is auth, 5xx the gateway) or `exit-4:provider` (anything else in that
    class), and `unclassified` for a reason this does not recognise (the reason itself then
    rides in `structural_detail`, see `structural_outage`). A lane that gave NO reason is
    `structural_outage`'s job, not this one's.
    """
    text = _PARTIAL_LEAD_RE.sub("", (reason or "").strip(), count=1)  # "33 of 36 features reviewed — "
    if not text:
        return ""
    lowered = text.lower()
    if lowered.startswith("timed out after"):
        return "budget-timeout"
    if lowered.startswith(FEATURE_CAP_REASON):
        return "feature-cap"
    if "is not installed" in lowered or "command not found" in lowered:
        return "not-installed"
    if lowered.startswith("no gateway credentials"):
        return "no-credentials"
    if lowered.startswith("checkout failed"):
        return "checkout"
    m = _EXIT_RE.search(text)
    if m:
        code = int(m.group(1))
        if code == 4:
            if "gateway timeout" in lowered:
                return "exit-4:gateway-timeout"
            status = _HTTP_STATUS_RE.search(text)
            return f"exit-4:gateway-{status.group(1)}" if status else "exit-4:provider"
        return f"exit-{code}"
    return "unclassified"


# An HTTP error status named in a clawpatch exit-4 detail ("HTTP 401 Unauthorized", "status 502").
# Only a labelled number counts: a bare 3-digit run is as likely a token count as a status.
_HTTP_STATUS_RE = re.compile(r"\b(?:HTTP|status)[\s:=]*([45]\d\d)\b", re.IGNORECASE)

# The headers protoAgent's subagent runner (graph/agent.py) puts on a relay that did not finish. The
# relay is a model told to call `protopatch_review` once and relay its answer verbatim; when it
# instead loops on the tool until max_turns, or answers without calling it at all, the lane carries
# no Gap line and no findings array — so there is no reason to read, and the round used to record
# `structural_reason: None` (two of twelve gaps on Vera, 2026-10-18/19).
_RELAY_MAX_TURNS = "hard-stopped at max_turns"
_RELAY_HEADER_RE = re.compile(r"^\s*\[[^\]\n]*\]\s*(?:--[^\n]*)?")
DETAIL_LIMIT = 160
_SECRET_RE = re.compile(
    r"((?:api[_-]?key|token|secret|password|authorization|bearer)\s*[:=]?\s*)[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)


def _display_snippet(text: str, limit: int = DETAIL_LIMIT) -> str:
    """Untrusted lane text made fit for telemetry: the core's bracketed header dropped (it is the
    same on every such lane; the class already says which), URLs and absolute paths replaced, any
    `key=`/`Bearer` secret masked, markdown stripped, whitespace collapsed, clipped."""
    body = _RELAY_HEADER_RE.sub("", text or "", count=1)
    body = _ABS_PATH_RE.sub("(path)", _URL_RE.sub("(url)", body))
    body = _SECRET_RE.sub(r"\1***", body)
    body = " ".join(_MARKDOWN_RE.sub("", body).split())
    return body if len(body) <= limit else body[: limit - 1].rstrip() + "…"


def structural_outage(structural_output: str) -> tuple[str, str]:
    """(class, detail) for a structural lane that did NOT deliver a full pass — the class is never "".

    `classify_outage` reads the reason a Gap line gave. A lane can also fail without one: the relay
    model looped on the tool until the core hard-stopped it at max_turns (protoAgent#4322, ten
    complete passes and then "I don't see any content to evaluate"), or replied without calling the
    tool at all (protoAgent#4358, "I'm ready to help"). Those are relay failures, not protoPatch
    outages, and they are counted as such:

      - `no-output:max-turns` — the core's max_turns header, no Gap line and no findings array;
      - `no-output` — anything else that delivered neither (the relay answered off-contract);
      - `unclassified` — a Gap marker with no readable reason, or a reason no class matches.

    `detail` is "" for a recognised protoPatch class (the class says it all) and otherwise a short,
    display-safe snippet of what the lane said (`_display_snippet`), so the next unknown shape can be
    named from telemetry instead of a container log that a restart has already rotated away."""
    text = structural_output or ""
    reason = outage_reason(text)
    if reason:
        cls = classify_outage(reason)
        return cls, (_display_snippet(reason) if cls == "unclassified" else "")
    if _RELAY_MAX_TURNS in text:
        return "no-output:max-turns", _display_snippet(text)
    if any(m in text for m in STRUCTURAL_GAP_MARKERS):
        return "unclassified", _display_snippet(text)
    return "no-output", _display_snippet(text)


def unavailable(reason: str) -> str:
    return (
        f"{UNAVAILABLE_PREFIX} — {reason}\n\n"
        "The structural pass did not run. In your reply, state exactly one Gap line — "
        f"`{GAP_LINE_PREFIX} — {reason}` — and emit an empty findings "
        "array (```json\n[]\n```). Do not retry, do not invent findings."
    )


def partial_result(coverage: str, reason: str, header: str, findings: list[dict]) -> str:
    """The tool's answer for a pass that was cut short AFTER some features finished (#205).

    Same shape as a normal result — a header and the fenced findings array — plus the Gap line
    the relay must state, so the lane is flagged incomplete (WARN cap) without losing the findings
    the completed features produced. `coverage` ("33 of 36 features reviewed") leads the reason
    on purpose: see `_PARTIAL_LEAD_RE`."""
    gap = f"{GAP_PARTIAL_PREFIX} — {coverage} — {reason}"
    return (
        f"{PARTIAL_PREFIX} — {coverage} — {reason}\n\n"
        f"{header}\n\n"
        "The pass was cut short, but the features that finished produced the findings below. In your "
        f"reply, state exactly one Gap line — `{gap}` — then relay the fenced findings array below "
        "EXACTLY as given: same items, nothing added, edited, re-graded or dropped. Do not call the "
        "tool again.\n\n"
        f"```json\n{json.dumps(findings, indent=2)}\n```"
    )


def is_partial_output(text: str) -> bool:
    """Did the structural lane's output come from a partial pass (either marker)?"""
    out = text or ""
    return PARTIAL_PREFIX in out or GAP_PARTIAL_PREFIX in out or PARTIAL_HEADER in out


def pass_coverage(state_dir: Path) -> tuple[int, int] | None:
    """(features finished, features claimed) for THIS pass, from clawpatch's own state dir.

    The latest run record that claimed features names them; each feature's record says whether its
    review finished. None when nothing readable was claimed — callers then treat the pass as having
    produced nothing. Never raises: a half-written file (the pass was SIGKILLed) is just skipped."""
    claimed: list[str] = []
    for run in sorted((state_dir / "runs").glob("*.json"), reverse=True):
        try:
            ids = json.loads(run.read_text()).get("claimedFeatureIds")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(ids, list) and ids:
            claimed = [str(i) for i in ids]
            break
    if not claimed:
        return None
    done = 0
    for fid in claimed:
        try:
            status = json.loads((state_dir / "features" / f"{fid}.json").read_text()).get("status")
        except (OSError, ValueError, AttributeError):
            continue
        done += status in COMPLETED_FEATURE_STATUSES
    return done, len(claimed)


# clawpatch's own gateway-request timeout (CLAWPATCH_GATEWAY_TIMEOUT_MS), sized PER ATTEMPT and
# kept strictly inside the attempt's slice of the wall-clock budget (#209). The DEFAULT still scales
# with the budget — `budget - headroom`, floored at 30s — so an operator who raised time_budget_s
# for a slow gateway review still gets the long request they asked for; an inherited value is
# honoured but capped to that same window. Only a value allowed to outlive our SIGKILL dies as an
# opaque `fetch failed` (~300s socket) instead of clawpatch's own clean, classifiable gateway
# timeout. On the retry the attempt budget shrinks, so the second request's timeout tightens below
# the ~300s socket window on its own — no fixed ceiling needed.
GATEWAY_TIMEOUT_HEADROOM_S = 30  # keep the request this far under the wall-clock SIGKILL
GATEWAY_TIMEOUT_FLOOR_MS = 30_000  # never below 30s, however small the attempt budget

# A transient gateway failure gets ONE retry, but only when at least this much of the wall-clock
# budget survives the first attempt — below it a second attempt cannot finish, so we degrade now.
RETRY_MIN_BUDGET_S = 90

# Concurrent feature reviews per structural pass (#221). Left alone, clawpatch runs about half the
# host's CPU cores of them at once, capped at 10 (Vera's host has 24 cores, so 10) — each a
# 50-115k-token prompt. One big PR (5+ features, ~5% of passes, median 9) then puts 0.3-0.7M tokens
# of KV cache into the smart lane in seconds; the lane holds ~0.8M per replica, saturates, and every
# request on it crawls until the 600s gateway timeout kills it (homelab-iac#284). Typical passes
# have 1-3 features (95%), so a cap of 4 leaves them untouched and only trims the rare burst.
DEFAULT_STRUCTURAL_JOBS = 4
MAX_STRUCTURAL_JOBS = 10  # clawpatch's own ceiling for its default; a higher setting is clamped


def structural_jobs(value) -> int | None:
    """The `--jobs` value for one structural pass, from the `structural_jobs` setting.

    Unset / blank -> DEFAULT_STRUCTURAL_JOBS. `0` -> None: pass no `--jobs`, so clawpatch picks its
    own default (the pre-#221 behaviour, and the rollback switch). Above MAX_STRUCTURAL_JOBS it is
    clamped. Anything that is not a whole number >= 0 (a bool, a float, text, a negative) falls back
    to the default with a warning rather than raising: a typo in one setting must not stop the
    structural pass, and must not silently turn the cap off either."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_STRUCTURAL_JOBS
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        parsed = int(value)
    if parsed is None or parsed < 0:
        log.warning(
            "[pr-reviewer] ignoring structural_jobs=%r (expected a whole number >= 0); using %d",
            value,
            DEFAULT_STRUCTURAL_JOBS,
        )
        return DEFAULT_STRUCTURAL_JOBS
    if parsed == 0:
        return None
    return min(parsed, MAX_STRUCTURAL_JOBS)


# ── The feature plan (#232) ─────────────────────────────────────────────────────────────────────
# `clawpatch ci --since <base>` reviews every feature that OWNS a changed file or lists one as
# CONTEXT. Its Python mapper lists `pyproject.toml` as context of every Python feature, so a one-line
# version bump selected 276 of protoAgent's 361 features (protoAgent#4003: a ~150-line diff, 5
# features own a changed file, 271 came in through `pyproject.toml` alone). At `--jobs 4` that is
# hours of review; every such pass hit the budget. The plugin now picks the features itself:
#   - a lockfile, generated file, changelog fragment or dependency manifest never pulls a feature
#     in through CONTEXT (the feature's own code did not change; its findings are confined to the
#     diff anyway, so reviewing it for a version bump buys nothing reportable),
#   - the rest are ranked by changed lines in files the feature owns, then in its context files,
#   - at most `structural_max_features` are reviewed; the rest are a COVERAGE GAP (partial pass,
#     "N of M features reviewed"), never a silent drop.
LOW_SIGNAL_BASENAMES = frozenset(
    {
        # lockfiles
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "pdm.lock",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "bun.lock",
        "Cargo.lock",
        "Gemfile.lock",
        "composer.lock",
        "go.sum",
        "mix.lock",
        "Package.resolved",
        # generated
        "THIRD_PARTY_LICENSES.md",
        "CHANGELOG.md",
        # dependency manifests
        "pyproject.toml",
        "Pipfile",
        "setup.cfg",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "Gemfile",
        "composer.json",
        "mix.exs",
    }
)
LOW_SIGNAL_DIRS = ("changelog.d",)
_REQUIREMENTS_RE = re.compile(r"^requirements[\w.-]*\.(?:txt|in)$", re.IGNORECASE)

# Features reviewed per pass. At `--jobs 4` the smart lane finishes roughly 1.5-2.5 features a
# minute (one feature is ~20-90 s of prompt and 100-300 s of reply), so 16 is ~4 waves, about
# 10-12 minutes, inside the 1500 s budget with room for a slow wave or the transient retry.
DEFAULT_MAX_FEATURES = 16
FEATURE_CAP_REASON = "feature cap reached"
PLAN_FILENAME = "feature-plan.txt"
PLAN_STEP_BUDGET_S = 120  # `init` + `map` are local and heuristic (~2-3 s on protoAgent)
ENGINE_VERSION_BUDGET_S = 30  # `--version` is local; a hang here must not eat the pass budget


def is_low_signal(path: str) -> bool:
    """A changed file that says nothing about which features a change touches: a lockfile, a
    generated file, a changelog fragment, or a dependency manifest (#232)."""
    parts = path.replace("\\", "/").strip("/").split("/")
    name = parts[-1] if parts else ""
    return (
        name in LOW_SIGNAL_BASENAMES
        or bool(_REQUIREMENTS_RE.match(name))
        or any(d in parts[:-1] for d in LOW_SIGNAL_DIRS)
    )


def structural_max_features(value) -> int | None:
    """The per-pass feature cap from the `structural_max_features` setting.

    Unset / blank -> DEFAULT_MAX_FEATURES. `0` -> None: no cap (the lockfile/manifest scoping still
    applies). Anything that is not a whole number >= 0 falls back to the default with a warning, so a
    typo can neither stop the pass nor silently lift the cap."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_MAX_FEATURES
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        parsed = int(value)
    if parsed is None or parsed < 0:
        log.warning(
            "[pr-reviewer] ignoring structural_max_features=%r (expected a whole number >= 0); using %d",
            value,
            DEFAULT_MAX_FEATURES,
        )
        return DEFAULT_MAX_FEATURES
    return parsed or None


def parse_numstat(out: str) -> dict[str, int]:
    """{path: changed lines} from `git diff --numstat` (with or without `-z`, which keeps unusual paths
    unquoted, as clawpatch reads them). A binary file (`-\t-`) counts as 1."""
    lines: dict[str, int] = {}
    text = out or ""
    for row in text.split("\0") if "\0" in text else text.splitlines():
        parts = row.split("\t")
        if len(parts) < 3 or not parts[2].strip():
            continue
        added, deleted = parts[0].strip(), parts[1].strip()
        n = (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
        lines[_norm_path(parts[2].strip())] = max(n, 1)
    return lines


BASE_SOURCE_FILES_MAX = 200  # merge-base texts read per plan; past it the base side stays unknown
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_hunk_ranges(diff: str) -> tuple[dict[str, list[tuple[int, int]]], dict[str, list[tuple[int, int]]]]:
    """(head-side, base-side) changed line ranges per file from `git diff --unified=0 --no-renames`.

    The head side keeps a pure deletion as the one line it sits after (as `_changed_ranges` does);
    the base side lists only lines the diff really removes, so a file the PR only adds to has no
    base entry at all. A deleted file is keyed by its old path on the base side only."""
    head: dict[str, list[tuple[int, int]]] = {}
    base: dict[str, list[tuple[int, int]]] = {}
    old = new = ""
    for line in (diff or "").splitlines():
        if line.startswith("--- "):
            name = line[4:].strip()
            old = "" if name == "/dev/null" else _norm_path(name[2:] if name.startswith("a/") else name)
        elif line.startswith("+++ "):
            name = line[4:].strip()
            new = "" if name == "/dev/null" else _norm_path(name[2:] if name.startswith("b/") else name)
        elif line.startswith("@@ "):
            m = _HUNK_RE.match(line)
            if not m:
                continue
            a, b = int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1
            c, d = int(m.group(3)), int(m.group(4)) if m.group(4) is not None else 1
            if new:
                head.setdefault(new, []).append((c, c + max(d, 1) - 1))
            if old and b > 0:
                base.setdefault(old, []).append((a, a + b - 1))
    return head, base


def read_head_source(checkout: Path, path: str) -> str | None:
    """The text of one file of the checked-out head, for the symbol scope (#340) — None when it is
    not a regular file inside the checkout (a symlink a PR added must not point the parser
    elsewhere), is too large, or cannot be read."""
    try:
        from .symbol_scope import MAX_SOURCE_BYTES

        root = Path(checkout).resolve()
        target = root / path
        if target.is_symlink() or not target.is_file():
            return None
        if not target.resolve().is_relative_to(root) or target.stat().st_size > MAX_SOURCE_BYTES:
            return None
        return target.read_text(errors="replace")
    except (OSError, ValueError):
        return None


def read_feature_records(state_dir: Path) -> list[dict]:
    """The features `clawpatch map` wrote to `<state>/features/`. Unreadable records are skipped."""
    out: list[dict] = []
    for path in sorted((state_dir / "features").glob("*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("featureId"):
            out.append(record)
    return out


def _paths(entries) -> set[str]:
    return {_norm_path(str(e.get("path"))) for e in entries or [] if isinstance(e, dict) and e.get("path")}


class FeaturePlan:
    """Which features one structural pass reviews, and why (#232).

    `eligible` is ranked: features the diff touches first, then SIBLINGS — features that own a
    changed file while the diff provably touches none of their own code (#340, `sibling_features`).
    The cap therefore always spends itself on the touched ones first, and what it leaves out is one
    of two different things: a touched feature (`gap` — a coverage gap, the pass is partial) or a
    sibling (`dropped_siblings` — depth not taken, stated in the header, the pass is complete)."""

    def __init__(self, mapped: int, eligible: list[dict], cap: int | None, low_signal_only: int, low_signal_files):
        self.mapped = mapped
        self.eligible = eligible  # ranked: touched before siblings, then most changed lines first
        self.cap = cap
        self.selected = eligible if cap is None else eligible[:cap]
        self.low_signal_only = low_signal_only  # matched ONLY through a lockfile/manifest as context
        self.low_signal_files = sorted(low_signal_files)

    @property
    def dropped(self) -> int:
        return len(self.eligible) - len(self.selected)

    @property
    def siblings(self) -> int:
        return sum(1 for f in self.eligible if f.get("sibling"))

    @property
    def dropped_siblings(self) -> int:
        return sum(1 for f in self.eligible[len(self.selected) :] if f.get("sibling"))

    @property
    def gap(self) -> int:
        """Features the diff touches that the cap left unreviewed — the only kind of drop that
        makes a pass partial."""
        return self.dropped - self.dropped_siblings

    @property
    def required(self) -> int:
        """The denominator of "N of M features reviewed": everything but the left-out siblings."""
        return len(self.eligible) - self.dropped_siblings

    def summary(self) -> str:
        text = f"plan: {len(self.selected)} of {len(self.eligible)} eligible feature(s) of {self.mapped} mapped"
        if self.gap:
            text += f", {self.gap} over the per-pass cap of {self.cap}"
        if self.dropped_siblings:
            text += (
                f"; {self.dropped_siblings} more own a changed file but the diff touches none of their own "
                f"code — not reviewed (per-pass cap of {self.cap}; depth, not a coverage gap)"
            )
        if self.low_signal_only:
            text += (
                f"; {self.low_signal_only} more depend on the diff only through a lockfile or dependency "
                "manifest and are out of scope"
            )
        return text


def _route_pattern(route) -> re.Pattern | None:
    """A pattern for a feature's route as test code spells it: `GET /items/{id}` matches
    `/items/42` and an f-string's `/items/{item_id}`. None when the route has no usable path
    (a bare `/` would match everything)."""
    path = str(route or "").strip().split(" ")[-1]
    if not path.startswith("/") or len(path.strip("/")) < 2:
        return None
    path = path.rstrip("/")  # `/items/` is called as `/items`, `/items/` and `/items/3` alike
    parts = re.split(r"\{[^{}/]*\}", path)
    return re.compile("[^/\\s\"'?#]+".join(re.escape(part) for part in parts) + r"(?![\w-])")


def sibling_features(
    features: list[dict],
    changed_lines: dict[str, int],
    ranges: dict[str, list[tuple[int, int]]] | None,
    read_source,
    base_ranges: dict[str, list[tuple[int, int]]] | None = None,
    read_base=None,
) -> set[str]:
    """Ids of the features that own a changed file while the diff PROVABLY touches none of their
    own code (#340).

    clawpatch maps one feature per route handler and each handler owns its whole file, so file
    ownership alone cannot tell the two handlers a PR edits from the twenty-three it does not. A
    feature is a sibling only when ALL of this holds — anything short of it leaves the feature
    ranked as touched, exactly as before:

      - every changed file it owns is Python the planner could parse at head, with the diff's line
        ranges known, and holds at least one of the feature's entrypoint symbols;
      - every changed source file that reaches it as CONTEXT (#346) is such a Python file too, the
        text that change touches there mentions neither the feature's entrypoint symbols nor its
        route (a changed test of this handler counts against it), and the names it touches are
        carried into the feature's own files as seeds (a handler calling a changed helper of a
        context module is touched);
      - each of those symbols is a definition in that file, and `touched_symbols` says the diff
        touches none of them — not directly, not through a changed helper, constant or import they
        reference, on EITHER side of the diff: what the base side's removed lines touched (a deleted
        or renamed helper) seeds the head side's answer.

    `read_source(path)` returns the head text of a file or None; `read_base(path)` the merge-base
    text. `ranges` / `base_ranges` are the head- and base-side changed lines; a file with base-side
    changes whose base text cannot be read or parsed is unknown, and without `base_ranges` at all
    nothing can be proven. Ranges are widened by one line each way, so a change at a definition's
    edge still counts against it. Never raises."""
    try:
        from .symbol_scope import touched_source, touched_symbols

        if not ranges or base_ranges is None:
            return set()
        changed = set(changed_lines)
        signal = {p for p in changed if not is_low_signal(p)}
        analysed: dict[tuple[str, frozenset[str]], tuple[set[str], set[str], str] | None] = {}

        def analyse(path: str, seeds: frozenset[str] = frozenset()):
            """(touched names, definition names, touched text) of one Python file at head, the
            base side and `seeds` (names its changed context touched) counted in — or None."""
            key = (path, seeds)
            if key in analysed:
                return analysed[key]
            analysed[key] = None
            if not path.endswith((".py", ".pyi")) or (path in changed and not ranges.get(path)):
                return None
            names, text = set(seeds), ""
            if base_ranges.get(path):
                before = read_base(path) if read_base is not None else None
                gone = [(a - 1, b + 1) for a, b in base_ranges[path]]
                removed = touched_symbols(before, gone)
                if removed is None:
                    return None  # the base side is unknown: nothing in this file is provable
                names |= removed[0]
                text = touched_source(before, gone, removed[0]) or ""
            source = read_source(path)
            widened = [(a - 1, b + 1) for a, b in ranges.get(path) or []]
            found = touched_symbols(source, widened, names)
            if found is None:
                return None
            here = touched_source(source, widened, found[0])
            if here is None:
                return None
            analysed[key] = (found[0], found[1], f"{text}\n{here}")
            return analysed[key]

        out: set[str] = set()
        for feature in features:
            owned = _paths(feature.get("ownedFiles")) & changed
            context = (_paths(feature.get("contextFiles")) & signal) - owned
            if not owned and not context:
                continue
            symbols: dict[str, set[str]] = {}
            mentions: list[re.Pattern] = []
            for entry in feature.get("entrypoints") or []:
                if isinstance(entry, dict) and entry.get("path") and entry.get("symbol"):
                    name = re.split(r"[.:]", str(entry["symbol"]).strip())[-1]
                    symbols.setdefault(_norm_path(str(entry["path"])), set()).add(name)
                    mentions.append(re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])"))
                    route = _route_pattern(entry.get("route"))
                    if route is not None:
                        mentions.append(route)
            if not symbols or not owned <= set(symbols):
                continue  # no entrypoint symbol, or a changed file it owns holds none: file-level
            # Changed files that reach the feature as CONTEXT (#346): what they touch is carried
            # into the feature's own files as seeds (it calls a changed helper of theirs), and the
            # touched text is searched for the feature's handler or route (a changed test of it).
            seeds: set[str] = set()
            untouched = True
            for path in sorted(context):
                found = analyse(path)
                if found is None or any(m.search(found[2]) for m in mentions):
                    untouched = False
                    break
                seeds |= found[0]
            for path, names in sorted(symbols.items()) if untouched else ():
                if path not in changed and not seeds:
                    continue  # its own file is unchanged and nothing it could reference changed
                found = analyse(path, frozenset(seeds))
                if found is None or not names <= found[1] or names & found[0]:
                    untouched = False
                    break
            if untouched:
                out.add(str(feature["featureId"]))
        return out
    except Exception:  # noqa: BLE001 — an analysis fault ranks every feature as touched, never raises
        log.exception("[pr-reviewer] structural symbol scope failed; ranking by file only")
        return set()


def plan_features(
    features: list[dict], changed_lines: dict[str, int], cap: int | None, siblings: set[str] | None = None
) -> FeaturePlan:
    """Rank the features a diff touches and keep the top `cap` (None = all).

    Eligible: the feature OWNS a changed file, or lists a changed file that is not low-signal as
    context. Ranked: features in `siblings` (see `sibling_features`) after every other one; then by
    changed lines in owned files that are not low-signal, then by changed lines in such context
    files, then by feature id (deterministic). A feature that owns only a low-signal file (the
    config feature for `pyproject.toml`) stays eligible, ranked last among the touched ones."""
    changed = set(changed_lines)
    signal = {p for p in changed if not is_low_signal(p)}
    eligible: list[dict] = []
    low_signal_only = 0
    low_signal_files: set[str] = set()
    for feature in features:
        owned = _paths(feature.get("ownedFiles")) & changed
        context = (_paths(feature.get("contextFiles")) & changed) - owned
        if not owned and not (context & signal):
            if context:
                low_signal_only += 1
                low_signal_files |= context
            continue
        eligible.append(
            {
                "id": str(feature["featureId"]),
                "owned_lines": sum(changed_lines[p] for p in owned & signal),
                "context_lines": sum(changed_lines[p] for p in context & signal),
                "files": len(_paths(feature.get("ownedFiles")) | _paths(feature.get("contextFiles"))),
            }
        )
        if siblings and eligible[-1]["id"] in siblings:
            eligible[-1]["sibling"] = True
    eligible.sort(key=lambda f: (bool(f.get("sibling")), -f["owned_lines"], -f["context_lines"], f["id"]))
    return FeaturePlan(len(features), eligible, cap, low_signal_only, low_signal_files)


_PROGRESS_RE = re.compile(r"^clawpatch review (feature-start|feature-done|feature-error) (.*)$")
_PROMPT_RE = re.compile(r"prompt=(\d+) bytes; approxTokens=(\d+)")


def feature_outcomes(stderr: str, state_dir: Path, ids: list[str]) -> list[dict]:
    """Per planned feature: how it ended and how long it took (#232 ask 1).

    `status` is `finished` (its review completed), `error` (it failed), `killed` (in flight when the
    pass ended) or `not-started` (it never got a worker). A pass where most features never started is
    over-planned; one where a few have been in flight for the whole budget is a hang. `elapsed_s` is
    clawpatch's own per-feature figure from its progress lines; prompt size comes from the feature's
    record. Never raises."""
    seen: dict[str, dict] = {}
    for line in (stderr or "").splitlines():
        m = _PROGRESS_RE.match(line.strip())
        if not m:
            continue
        fields = dict(kv.split("=", 1) for kv in m.group(2).split(" ") if "=" in kv)
        fid = fields.get("feature")
        if not fid:
            continue
        row = seen.setdefault(fid, {"status": "killed"})
        if m.group(1) != "feature-start":
            row["status"] = "finished" if m.group(1) == "feature-done" else "error"
            elapsed = fields.get("elapsed", "").rstrip("s")
            if elapsed.isdigit():
                row["elapsed_s"] = int(elapsed)
    out: list[dict] = []
    for fid in ids:
        row = {"id": fid, "status": "not-started", **seen.get(fid, {})}
        try:
            record = json.loads((state_dir / "features" / f"{fid}.json").read_text())
            status = record.get("status")
            if status in COMPLETED_FEATURE_STATUSES:
                row["status"] = "finished"
            for entry in reversed(record.get("analysisHistory") or []):
                m = _PROMPT_RE.search(str(entry.get("summary") or ""))
                if m:
                    row["prompt_bytes"], row["approx_tokens"] = int(m.group(1)), int(m.group(2))
                    break
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        out.append(row)
    return out


def gateway_timeout_ms(attempt_budget_s: int, inherited: str | None = None) -> int:
    """CLAWPATCH_GATEWAY_TIMEOUT_MS for one attempt. The default SCALES with the attempt's budget
    (`budget - headroom`, floored at 30s), so raising time_budget_s really does buy a longer gateway
    request; an inherited value takes precedence but is capped at that same `budget - headroom` so
    the request can never outlive our SIGKILL. An inherited value larger than the budget is exactly
    what let a request run to ~300s and die as an opaque `fetch failed` instead of clawpatch's own
    clean, classifiable gateway timeout (#209)."""
    cap_ms = max((attempt_budget_s - GATEWAY_TIMEOUT_HEADROOM_S) * 1000, GATEWAY_TIMEOUT_FLOOR_MS)
    try:
        desired = int(inherited) if inherited not in (None, "") else cap_ms
    except (TypeError, ValueError):
        desired = cap_ms
    return max(min(desired, cap_ms), 1)


# The shape of a TRANSIENT gateway failure worth one retry: a dropped/blocked request, a socket or
# provider timeout, or a gateway 5xx. clawpatch collapses its whole provider-failure class into
# exit 4, so the stderr detail is the only separator (mirrors `classify_outage`).
_TRANSIENT_GATEWAY_RE = re.compile(
    r"fetch failed|request failed|gateway timeout|no reply within|socket hang ?up|"
    r"econnreset|econnrefused|etimedout|network|timed out|\b50[234]\b",
    re.IGNORECASE,
)


def is_transient_gateway_failure(rc: int, text: str) -> bool:
    """True when a clawpatch exit is a transient gateway failure a single retry could clear — as
    opposed to auth (401/403), a bad model reply, or quota, where the same call just fails again."""
    if rc != 4:
        return False
    return bool(_TRANSIENT_GATEWAY_RE.search(text or ""))


def _with_attempts(reason: str, attempts: int) -> str:
    """Append the clawpatch attempt count to a degradation reason (#209): with a retry in play the
    reason alone no longer tells the operator how many gateway runs were spent."""
    return f"{reason} (after {attempts} attempt{'' if attempts == 1 else 's'})"


async def resolve_pr_refs(repo: str, pr: int) -> tuple[str, str] | str:
    """(head_sha, base_sha) for the PR, resolved server-side; an error string on failure."""
    rc, out, err = await run_gh(
        ["api", f"repos/{repo}/pulls/{pr}", "--jq", '(.head.sha // "") + " " + (.base.sha // "")'],
        timeout=15,
    )
    if rc != 0:
        return f"could not resolve PR #{pr} in {repo}: {err or out or f'gh exit {rc}'}"
    parts = out.split()
    if len(parts) != 2:
        return f"PR #{pr} in {repo} returned no head/base SHAs"
    return parts[0], parts[1]


async def _default_run_clawpatch(args: list[str], cwd: Path, env: dict, budget_s: int) -> tuple[int, str, str, bool]:
    """Run the clawpatch CLI → (rc, stdout, stderr, timed_out). SIGKILL past the budget."""
    try:
        proc = await asyncio.create_subprocess_exec(
            args[0],
            *args[1:],
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", f"{args[0]}: command not found", False
    # Read both pipes as they fill rather than with `communicate()`, so a pass SIGKILLed at the budget
    # still hands back the stderr it wrote: its per-feature progress lines are the only record of
    # which features were in flight, done or never started (#232).
    out: list[bytes] = []
    err: list[bytes] = []

    async def pump(stream, sink: list[bytes]) -> None:
        while chunk := await stream.read(65536):
            sink.append(chunk)

    done = asyncio.gather(pump(proc.stdout, out), pump(proc.stderr, err), proc.wait())
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(done), timeout=budget_s)
    except asyncio.TimeoutError:
        timed_out = True
        proc.kill()
        try:
            await asyncio.wait_for(done, timeout=10)  # the pipes close with the process
        except (asyncio.TimeoutError, asyncio.CancelledError):
            done.cancel()
    text = (b"".join(out).decode(errors="replace"), b"".join(err).decode(errors="replace"))
    if timed_out:
        return 124, text[0], text[1], True
    return proc.returncode or 0, text[0], text[1], False


# Lines of context around a changed hunk that still count as "this PR's code" when picking a
# finding's anchor — the same padding `rounds.DELTA_CONTEXT_LINES` gives the dispatcher's scoping.
ANCHOR_CONTEXT_LINES = 5


def _touches_change(ref: dict, ranges: dict[str, list[tuple[int, int]]] | None) -> bool:
    """Does one evidence location overlap a line this PR changed (± `ANCHOR_CONTEXT_LINES`)?"""
    if not ranges:
        return False
    spans = ranges.get(_norm_path(str(ref.get("path") or "")))
    if not spans:
        return False
    try:
        start = int(ref.get("startLine") or 0)
        end = int(ref.get("endLine") or start)
    except (TypeError, ValueError):
        return False
    if start <= 0:
        return False
    end = max(end, start)
    return any(start <= hi + ANCHOR_CONTEXT_LINES and lo - ANCHOR_CONTEXT_LINES <= end for lo, hi in spans)


def outside_changed_lines(record: dict, ranges: dict[str, list[tuple[int, int]]] | None) -> bool:
    """Whether all evidence paths miss changed lines, including anchor context."""
    refs = [e for e in record.get("evidence") or [] if isinstance(e, dict) and e.get("path")]
    return bool(ranges and refs and not any(_touches_change(ref, ranges) for ref in refs))


def map_finding(record: dict, ranges: dict[str, list[tuple[int, int]]] | None = None) -> dict | None:
    """One protoPatch FindingRecord → an ADR 0077 finding dict, or None if not reportable.

    Category passes through verbatim (the contract's category vocabulary is advisory);
    severity maps critical/high/medium/low → blocker/major/minor/nit; `source` is
    always "protopatch". Only open/uncertain findings report — fixed, wont-fix and
    false-positive records are protoPatch's own resolved state.

    The finding is anchored (file, line, quote) at its FIRST evidence location — unless
    `ranges` (this PR's changed lines) shows another of its locations in code the PR changed,
    which then wins (#232). The dispatcher scopes structural findings by their anchor: a
    cross-location finding ("this change breaks that caller") anchored at its untouched end
    would read as a pre-existing note about code the PR never touched.
    """
    if record.get("status") not in ("open", "uncertain"):
        return None
    title = str(record.get("title") or "").strip()
    if not title:
        return None
    evidence_refs = [e for e in record.get("evidence") or [] if isinstance(e, dict) and e.get("path")]
    first = next((e for e in evidence_refs if _touches_change(e, ranges)), evidence_refs[0] if evidence_refs else {})
    quote = str(first.get("quote") or "").strip()
    reasoning = str(record.get("reasoning") or "").strip()
    recommendation = str(record.get("recommendation") or "").strip()
    evidence = quote or reasoning[:400]
    if recommendation:
        evidence = f"{evidence} Fix: {recommendation[:200]}".strip()
    confidence = str(record.get("confidence") or "").strip()
    if confidence:
        evidence = f"{evidence} (protopatch confidence: {confidence})"
    return {
        "file": str(first.get("path") or ""),
        "line": int(first.get("startLine") or 0),
        "severity": SEVERITY_MAP.get(str(record.get("severity") or "").lower(), "minor"),
        "category": str(record.get("category") or "").strip().lower(),
        "claim": title,
        "evidence": evidence.strip(),
        "source": "protopatch",
    }


def read_findings(
    state_dir: Path,
    changed_files: set[str] | None,
    ranges: dict[str, list[tuple[int, int]]] | None = None,
    cached: list[dict] | None = None,
    *,
    line_scope: str = "off",
    would_drop: list | None = None,
) -> list[dict]:
    """Open findings from `<state>/findings/*.json`, confined to this PR.

    The state dir is per REVIEW (#223): it holds only this pass's findings, so another PR's
    findings on a shared file can never leak in. `changed_files`, when known, still confines the
    report to the diff. Deduped by protoPatch `signature`. `ranges` (changed lines per file)
    picks each finding's anchor — see `map_finding`.

    `cached` is extra RAW FindingRecords a result-cache hit replayed (#312). They take the same
    road as the fresh ones, after them: the same confinement to THIS pass's diff, the same
    signature dedup (a replayed record and a fresh twin count once), the same anchor choice
    against this pass's changed lines — a cached row is re-validated, never trusted as rendered.
    """
    if line_scope not in ("off", "shadow", "enforce"):
        line_scope = "shadow"
    findings_dir = state_dir / "findings"
    records: list[tuple[str, dict]] = []  # (fallback signature, raw record)
    if findings_dir.is_dir():
        for path in sorted(findings_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(record, dict):
                records.append((path.name, record))
    for i, record in enumerate(cached or []):
        if isinstance(record, dict):
            records.append((f"cached:{i}", record))
    out: list[dict] = []
    seen: set[str] = set()
    for fallback_sig, record in records:
        sig = str(record.get("signature") or record.get("findingId") or fallback_sig)
        if sig in seen:
            continue
        paths = {str(e.get("path")) for e in record.get("evidence") or [] if isinstance(e, dict) and e.get("path")}
        if changed_files is not None and paths and not (paths & changed_files):
            continue  # a prior PR's finding — not this diff's
        mapped = map_finding(record, ranges)
        if mapped:
            seen.add(sig)
            if line_scope != "off" and outside_changed_lines(record, ranges):
                if would_drop is not None:
                    would_drop.append(mapped)
                if line_scope == "enforce":
                    continue
            out.append(mapped)
    return out


def attribute_findings(records: list[dict], scopes: dict[str, set[str]]) -> tuple[dict[str, list[dict]], int]:
    """Which reviewed feature produced each raw FindingRecord (#312) — (attributed, orphans).

    The engine's own attribution (a `featureId` on the record) wins when it names a reviewed
    feature. Otherwise a record belongs to every reviewed feature whose owned+context files cover
    ALL its evidence paths: the only features whose review saw everything the finding cites — and,
    because the cache key hashes those same files, exactly the features whose cache entries go
    stale the moment any cited file changes. `orphans` counts records that fit no reviewed feature
    (an evidence-less record counts too): one orphan means this run's results cannot be separated
    per feature, so the caller must cache NOTHING from it — an entry that silently dropped a
    finding would replay as a clean pass."""
    attributed: dict[str, list[dict]] = {fid: [] for fid in scopes}
    orphans = 0
    for record in records:
        fid = str(record.get("featureId") or "")
        if fid in attributed:
            attributed[fid].append(record)
            continue
        paths = {
            _norm_path(str(e.get("path")))
            for e in record.get("evidence") or []
            if isinstance(e, dict) and e.get("path")
        }
        homes = [f for f, scope in scopes.items() if paths and paths <= scope]
        if not homes:
            orphans += 1
            continue
        for f in homes:
            attributed[f].append(record)
    return attributed, orphans


# One structural pass gets its OWN clawpatch state dir, under the repo's persistent one (#223).
# A per-repo dir shared by concurrent reviews made them fail each other's feature claims with
# `exit 7` (`feature locked`), let one PR pick up another's findings on a shared file, and kept a
# lock forever when a redeploy killed a run. The repo dir stays the home of what SHOULD persist
# (refuted claims, provider-failure captures); the working state is per review.
SCRATCH_DIRNAME = "scratch"
# A scratch dir kept for a postmortem (its run failed) is dropped once it is this old.
SCRATCH_KEEP_FAILED_S = 6 * 3600
# Per-repo working dirs from before the per-pass scratch dir (#223/#225): nothing reads or writes
# them any more, so the prune removes any it finds directly under a repo dir (#373).
LEGACY_REPO_DIRS = ("reports", "features", "findings", "runs", "locks", "locks-stale", "patches")
# Provider-failure captures are kept for diagnosis, but not forever: files older than this go (#373).
PROVIDER_FAILURES_KEEP_S = 30 * 86400
# Siblings of the repo dirs under the state root that are NOT repo dirs (refutations.py's LLM store,
# keyed `<owner>/<name>.json` — an owner named like a legacy dir must never be swept).
_NON_REPO_STATE_DIRS = frozenset({"llm-refutations"})


# The residual paths of an epic PR reviewed by its residual only (#273), keyed by the
# SERVER-resolved (repo, pr, head). The dispatcher sets it when it scopes a round; the structural
# pass, which the panel reaches through a model-called tool that only carries (pr, repo), reads it
# back after resolving the head itself — so the scope can never come from the model. A different
# head finds nothing and plans from the whole PR diff, as before. Bounded: rounds overwrite.
_STRUCTURAL_SCOPES: dict[tuple[str, int, str], frozenset[str]] = {}
_STRUCTURAL_SCOPES_MAX = 256


def set_structural_scope(repo: str, pr: int, head: str, paths: list[str] | None) -> None:
    """Scope this head's structural pass to `paths`, or (None) clear it so it plans the whole diff."""
    key = (repo, int(pr), head)
    _STRUCTURAL_SCOPES.pop(key, None)
    if paths is None:
        return
    _STRUCTURAL_SCOPES[key] = frozenset(_norm_path(p) for p in paths if p)
    while len(_STRUCTURAL_SCOPES) > _STRUCTURAL_SCOPES_MAX:
        _STRUCTURAL_SCOPES.pop(next(iter(_STRUCTURAL_SCOPES)))


def structural_scope(repo: str, pr: int, head: str) -> frozenset[str] | None:
    return _STRUCTURAL_SCOPES.get((repo, int(pr), head))


# The repo a review round is BOUND to, keyed by PR number (#279). The structural pass is
# reached through a model-called tool that carries only (pr, repo); when the model omits
# `repo`, the tool must fall back to THIS round's bound repo, never the agent's default_repo
# — on protoContent#596 (default_repo set elsewhere) an omitted repo silently resolved the
# structural pass against another repo's PR. The dispatcher registers the binding when it
# scopes a round; a round for the same PR number in another repo overwrites it, and a direct
# tool call outside any round finds nothing and falls back to default_repo as before.
# Bounded LRU, same as `_STRUCTURAL_SCOPES`.
_BOUND_REPOS: dict[int, str] = {}
_BOUND_REPOS_MAX = 256


def set_bound_repo(repo: str, pr: int) -> None:
    """Bind this PR's round to `repo` (#279) so the structural tool, called with `repo`
    omitted, resolves to it instead of the agent default. Empty `repo` clears the binding."""
    key = int(pr)
    _BOUND_REPOS.pop(key, None)
    if not str(repo or "").strip():
        return
    _BOUND_REPOS[key] = str(repo).strip()
    while len(_BOUND_REPOS) > _BOUND_REPOS_MAX:
        _BOUND_REPOS.pop(next(iter(_BOUND_REPOS)))


def bound_repo(pr: int) -> str:
    """The repo the round for this PR is bound to, or `""` when none is (a direct tool call)."""
    return _BOUND_REPOS.get(int(pr), "")


def _prune_repo_leftovers(repo_dir: Path, now: float) -> int:
    """Remove `repo_dir`'s pre-#223 working dirs and its stale provider-failure captures (#373).

    Touches nothing else: `scratch/`, `refuted.json` and the `provider-failures/` dir itself (live
    scratch dirs symlink to it) stay. Returns the number of entries removed; never raises."""
    removed = 0
    for name in LEGACY_REPO_DIRS:
        legacy = repo_dir / name
        try:
            if legacy.is_dir() and not legacy.is_symlink():
                shutil.rmtree(legacy, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    captures = repo_dir / "provider-failures"
    try:
        entries = list(captures.iterdir()) if captures.is_dir() and not captures.is_symlink() else []
    except OSError:
        entries = []
    for f in entries:
        try:
            if f.is_file() and not f.is_symlink() and now - f.stat().st_mtime > PROVIDER_FAILURES_KEEP_S:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


class ProtoPatchRunner:
    """The orchestration the tool calls — every step degrades to `unavailable(...)`."""

    def __init__(self, cfg: dict, *, run_clawpatch=None, run_git=None, run_lint=None, telemetry=None):
        self.cfg = cfg or {}
        # Where the per-pass `structural_plan` event goes (#232); None = not recorded.
        self.telemetry = telemetry
        home = Path(os.environ.get("PR_REVIEWER_HOME") or Path.home() / ".protoagent" / "pr-reviewer")
        self.checkout_root = checkout_root_for(self.cfg)  # shared with the absence search (#259)
        self.state_root = Path(self.cfg.get("state_root") or home / "clawpatch")
        # Claims this repo's verifier already refuted (#190) — shared with the dispatcher,
        # which writes them when a round posts; the structural pass reads them here.
        self.refutations = RefutationStore.from_cfg(self.cfg)
        # Lint-rule claims checked with the repo's own pinned ruff, in this checkout (#232 ask 6).
        self.lint = LintChecker(self.cfg, tools_dir=home / "tools", run=run_lint)
        self.budget_s = int(self.cfg.get("time_budget_s") or 600)
        self.jobs = structural_jobs(self.cfg.get("structural_jobs"))  # None = clawpatch's own default
        self.max_features = structural_max_features(self.cfg.get("structural_max_features"))  # None = no cap
        # False = the pre-#232 path: `clawpatch ci --since <base>` picks the features (the rollback switch).
        self.plan_features = str(self.cfg.get("structural_plan", "")).strip().lower() not in ("false", "0", "no", "off")
        # False = rank by file ownership alone and count every capped feature as a gap (pre-#340).
        self.symbol_scope = str(self.cfg.get("structural_symbol_scope", "")).strip().lower() not in (
            "false",
            "0",
            "no",
            "off",
        )
        self.line_scope = str(self.cfg.get("structural_line_scope", "shadow")).strip().lower()
        if self.line_scope not in ("off", "shadow", "enforce"):
            self.line_scope = "shadow"
        # Per-feature structural results reused across passes when nothing a feature's prompt
        # depends on changed (#312). None = `structural_result_cache: false`, the off switch:
        # every planned feature runs, exactly as before.
        self.result_cache = (
            StructuralResultCache(result_root_for(self.cfg))
            if str(self.cfg.get("structural_result_cache", "")).strip().lower() not in ("false", "0", "no", "off")
            else None
        )
        self.bin = str(self.cfg.get("clawpatch_bin") or "clawpatch")
        self.model = str(self.cfg.get("model") or "")
        self.gateway_base_url = str(self.cfg.get("gateway_base_url") or "")
        self.gateway_api_key_env = str(self.cfg.get("gateway_api_key_env") or "").strip()
        self.cache = CheckoutCache(
            self.checkout_root,
            ttl_s=int(self.cfg.get("checkout_ttl_s") or 3600),
            entry_limit=int(self.cfg.get("checkout_max_entries") or 50),
            size_limit_bytes=int(self.cfg.get("checkout_max_bytes") or 5 * 1024**3),
            run_git=run_git,
        )
        self._run_clawpatch = run_clawpatch or _default_run_clawpatch
        self._run_git = run_git  # tests inject; None = the cache's default runner
        self._startup_pruned = False  # one-time cache sweep, deferred to first use

    async def _resolve_git_token(self) -> str | None:
        if token := resolve_token():
            return token
        rc, out, _err = await run_gh(["auth", "token"], timeout=10)
        return out.strip() if rc == 0 and out.strip() else None

    def _gateway_creds(self) -> tuple[str, str]:
        """(api_key, base_url) for clawpatch's gateway provider. Env wins; inside a
        host, the agent's own model config (`model.api_key` / `model.api_base`) is
        the fallback — wizard-configured deployments keep the key in config, not
        env, so env-only resolution would starve the subprocess. Host-free (tests,
        standalone) the lazy import just fails and env is all there is.

        `pr_reviewer.gateway_api_key_env` names the env var that holds the key for
        `gateway_base_url`, for an endpoint that does not take the gateway's key — the host's
        own model passthrough wants the operator token. When it is set that variable is the
        ONLY key source: unset or empty means no key, never the gateway key sent to an
        endpoint it was not issued for. It also REQUIRES `gateway_base_url`: without one there
        is no endpoint the key was issued for, so no key is returned."""
        if self.gateway_api_key_env:
            # The named key belongs to `gateway_base_url` and to nothing else: with no base URL
            # set it would be paired with the host's gateway and sent there (#407 review).
            if not self.gateway_base_url:
                return "", ""
            return os.environ.get(self.gateway_api_key_env) or "", self.gateway_base_url
        key = os.environ.get("GATEWAY_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        base = self.gateway_base_url
        if not key or not base:
            try:
                from graph.sdk import config as host_config

                hc = host_config()
                key = key or str(getattr(hc, "api_key", "") or "")
                base = base or str(getattr(hc, "api_base", "") or "")
            except Exception:  # noqa: BLE001 — no host present
                pass
        return key, base

    async def _changed_ranges(self, checkout: Path, base_sha: str) -> dict[str, list[tuple[int, int]]] | None:
        """{file: [(start, end), …]} of head-side lines this PR changes — what decides whether
        a remembered refutation still applies (#190). None when the diff is unreadable."""
        from .checkout_cache import _default_run_git

        run = self._run_git or _default_run_git
        rc, out, _err = await run(["-C", str(checkout), "diff", "--unified=0", f"{base_sha}...HEAD"])
        if rc != 0:
            return None
        ranges: dict[str, list[tuple[int, int]]] = {}
        current = ""
        for line in out.splitlines():
            if line.startswith("+++ "):
                current = line[4:].strip()
                current = current[2:] if current.startswith("b/") else current
            elif line.startswith("@@ ") and current:
                m = re.search(r"\+(\d+)(?:,(\d+))?", line)
                if m:
                    start = int(m.group(1))
                    count = int(m.group(2)) if m.group(2) is not None else 1
                    ranges.setdefault(_norm_path(current), []).append((start, start + max(count, 1) - 1))
        return ranges

    async def _changed_files(self, checkout: Path, base_sha: str) -> set[str] | None:
        from .checkout_cache import _default_run_git

        run = self._run_git or _default_run_git
        rc, out, _err = await run(["-C", str(checkout), "diff", "--name-only", f"{base_sha}...HEAD"])
        if rc != 0:
            return None  # unknown — report unconfined rather than dropping everything
        return {line.strip() for line in out.splitlines() if line.strip()}

    def _prune(self) -> int:
        """Best-effort cache maintenance: the checkout cache (TTL sweep + LRU entry/byte caps)
        and the structural result cache (#312) alike. Degrades, never raises — a failed prune
        must not void the review (ADR 0078 D3)."""
        try:
            if self.result_cache is not None and (results := self.result_cache.prune()):
                log.info("[pr-reviewer] pruned %d stale structural result(s) from the cache", results)
        except Exception:  # noqa: BLE001 — maintenance is best-effort, never fatal
            log.exception("[pr-reviewer] structural result cache prune failed")
        try:
            removed = self.cache.prune()
        except Exception:  # noqa: BLE001 — maintenance is best-effort, never fatal
            log.exception("[pr-reviewer] checkout cache prune failed")
            return 0
        if removed:
            log.info("[pr-reviewer] pruned %d stale checkout(s) from the cache", removed)
        return removed

    def _prune_scratch(self, repo_dir: Path | None = None) -> int:
        """Drop scratch state dirs kept for a postmortem once they are `SCRATCH_KEEP_FAILED_S`
        old — for one repo, or (at startup) every repo, which also clears dirs a redeploy
        orphaned mid-run. Each visited repo dir also loses its pre-#223 `LEGACY_REPO_DIRS` and
        any `provider-failures/` capture older than `PROVIDER_FAILURES_KEEP_S` (#373).
        Best-effort, never raises."""
        removed = 0
        try:
            dirs = [repo_dir] if repo_dir is not None else [d for d in self.state_root.glob("*") if d.is_dir()]
            now = time.time()
            for d in dirs:
                if d.name in _NON_REPO_STATE_DIRS:
                    continue
                for scratch in (d / SCRATCH_DIRNAME).glob("*"):
                    try:
                        if now - scratch.stat().st_mtime > SCRATCH_KEEP_FAILED_S:
                            shutil.rmtree(scratch, ignore_errors=True)
                            removed += 1
                    except OSError:
                        continue
                removed += _prune_repo_leftovers(d, now)
        except Exception:  # noqa: BLE001 — maintenance is best-effort, never fatal
            log.exception("[pr-reviewer] scratch state prune failed")
        return removed

    async def _changed_lines(self, checkout: Path, base_sha: str) -> dict[str, int] | None:
        """{file: changed lines} for the diff clawpatch's `--since` reads; None when unreadable."""
        from .checkout_cache import _default_run_git

        run = self._run_git or _default_run_git
        rc, out, _err = await run(
            ["-C", str(checkout), "diff", "--numstat", "-z", "--no-renames", f"{base_sha}...HEAD"]
        )
        return parse_numstat(out) if rc == 0 else None

    async def _plan(
        self,
        checkout: Path,
        base_sha: str,
        state_dir: Path,
        env: dict,
        deadline: float,
        changed: set[str] | None,
        scope: frozenset[str] | None = None,
    ):
        """Map the checkout into this pass's state dir and pick the features to review (#232).

        None when a plan cannot be made (map failed, nothing mapped, diff unreadable): the pass then
        falls back to `clawpatch ci --since`, the pre-#232 behaviour. Never raises."""
        try:
            for step in (["init"], ["map"]):
                budget = max(min(PLAN_STEP_BUDGET_S, int(deadline - time.monotonic())), 1)
                rc, _out, _err, timed_out = await self._run_clawpatch(
                    [self.bin, "--state-dir", str(state_dir), "--json", "-q", *step], checkout, env, budget
                )
                if rc != 0 or timed_out:
                    log.warning(
                        "[pr-reviewer] structural plan: clawpatch %s failed (exit %s%s); using --since",
                        step[0],
                        rc,
                        ", timed out" if timed_out else "",
                    )
                    return None
            features = read_feature_records(state_dir)
            lines = await self._changed_lines(checkout, base_sha)
            if lines is None or changed is None or not any(isinstance(f.get("ownedFiles"), list) for f in features):
                return None  # nothing mapped, or a record shape this planner does not know: let clawpatch pick
            if scope is not None:
                lines = {path: n for path, n in lines.items() if path in scope}  # epic residual (#273)
            # Every file the name-only diff lists is in the plan, even one numstat did not count: a
            # plan built from an incomplete diff must never decide that nothing needs reviewing.
            for path in changed:
                lines.setdefault(_norm_path(path), 1)
            siblings: set[str] = set()
            if self.symbol_scope:
                siblings = await self._siblings(features, lines, checkout, base_sha)
            return plan_features(features, lines, self.max_features, siblings)
        except Exception:  # noqa: BLE001 — a failed plan falls back to the pre-#232 path, never raises
            log.exception("[pr-reviewer] structural plan failed; using --since")
            return None

    async def _siblings(self, features: list[dict], lines: dict[str, int], checkout: Path, base_sha: str) -> set[str]:
        """The features this diff provably does not touch (#340, `sibling_features`): both sides'
        changed line ranges from one `--unified=0` diff, the head text from the checkout and the
        base text from the merge base. Any git fault leaves that side unknown. Never raises."""
        try:
            from .checkout_cache import _default_run_git
            from .symbol_scope import MAX_SOURCE_BYTES

            run = self._run_git or _default_run_git
            rc, out, _err = await run(
                ["-C", str(checkout), "diff", "--unified=0", "--no-renames", f"{base_sha}...HEAD"]
            )
            if rc != 0:
                return set()
            head_ranges, base_ranges = parse_hunk_ranges(out)
            listed = {p for f in features for key in ("ownedFiles", "contextFiles") for p in _paths(f.get(key))}
            wanted = sorted(p for p in base_ranges if p in head_ranges and p in listed and p.endswith((".py", ".pyi")))
            before: dict[str, str] = {}
            if wanted and len(wanted) <= BASE_SOURCE_FILES_MAX:
                rc, merge_base, _err = await run(["-C", str(checkout), "merge-base", base_sha, "HEAD"])
                merge_base = merge_base.strip()
                if rc == 0 and re.fullmatch(r"[0-9a-f]{40,64}", merge_base):
                    for path in wanted:
                        rc, text, _err = await run(["-C", str(checkout), "show", f"{merge_base}:{path}"])
                        if rc == 0 and len(text) <= MAX_SOURCE_BYTES:
                            before[path] = text
            return sibling_features(
                features,
                lines,
                head_ranges,
                lambda path: read_head_source(checkout, path),
                base_ranges,
                before.get,
            )
        except Exception:  # noqa: BLE001 — a failed analysis ranks every feature as touched
            log.exception("[pr-reviewer] structural symbol scope failed; ranking by file only")
            return set()

    async def _head_blobs(self, checkout: Path) -> dict[str, str] | None:
        """{path: blob SHA} for every file at the checked-out head — the content identity the
        result cache keys on (#312). None when the tree cannot be read; an EMPTY listing reads
        as None too, so a failed read can never key every feature to the same all-absent hash."""
        from .checkout_cache import _default_run_git

        run = self._run_git or _default_run_git
        rc, out, _err = await run(["-C", str(checkout), "ls-tree", "-r", "-z", "HEAD"])
        if rc != 0:
            return None
        blobs: dict[str, str] = {}
        for row in out.split("\0"):
            meta, _tab, path = row.partition("\t")
            parts = meta.split()
            if len(parts) >= 3 and path:
                blobs[_norm_path(path)] = parts[2]
        return blobs or None

    async def _engine_version(self, checkout: Path, env: dict) -> str | None:
        """`clawpatch --version`, first line — part of the result-cache key, so an engine
        upgrade invalidates every cached result. None (the cache sits this pass out) when it
        cannot be read. Never raises."""
        try:
            rc, out, _err, timed_out = await self._run_clawpatch(
                [self.bin, "--version"], checkout, env, ENGINE_VERSION_BUDGET_S
            )
            if rc != 0 or timed_out:
                return None
            lines = (out or "").strip().splitlines()
            return lines[0].strip() or None if lines else None
        except Exception:  # noqa: BLE001 — an unreadable version disables the cache, never the pass
            return None

    async def _split_cached(self, plan: FeaturePlan, checkout: Path, state_dir: Path, env: dict):
        """(cache hits, features to run, feature id → key) for one planned pass (#312).

        A hit is a selected feature whose key — its owned+context files' head blob SHAs, its id,
        the engine version, the model and this plugin's version — already maps to a COMPLETED
        result; its stored raw records ride back as `{"id", "records"}`. Anything that stops a
        key from being computed (unreadable tree, unknown engine version, a cache fault)
        degrades to running every selected feature. Never raises."""
        selected = list(plan.selected)
        try:
            if self.result_cache is None:
                return [], selected, {}
            blobs = await self._head_blobs(checkout)
            if not blobs:
                return [], selected, {}
            engine = await self._engine_version(checkout, env)
            if not engine:
                return [], selected, {}
            records = {str(r.get("featureId")): r for r in read_feature_records(state_dir)}
            hits: list[dict] = []
            to_run: list[dict] = []
            keys: dict[str, str] = {}
            for f in selected:
                rec = records.get(f["id"])
                if rec is None:
                    to_run.append(f)
                    continue
                keys[f["id"]] = result_key(
                    f["id"],
                    _paths(rec.get("ownedFiles")),
                    _paths(rec.get("contextFiles")),
                    blobs,
                    engine,
                    self.model,
                    plugin_version(),
                )
                entry = self.result_cache.get(keys[f["id"]])
                if (
                    isinstance(entry, dict)
                    and entry.get("outcome") == "finished"
                    and isinstance(entry.get("records"), list)
                ):
                    hits.append({"id": f["id"], "records": [r for r in entry["records"] if isinstance(r, dict)]})
                else:
                    to_run.append(f)
            return hits, to_run, keys
        except Exception:  # noqa: BLE001 — a cache fault costs a re-run, never the pass
            log.exception("[pr-reviewer] structural result cache read failed; running every feature")
            return [], selected, {}

    def _store_results(self, state_dir: Path, ran_ids: list[str], keys: dict[str, str]) -> None:
        """Cache the findings of every feature THIS run completed (#312).

        Only a feature whose own record says its review finished (`COMPLETED_FEATURE_STATUSES`)
        is stored — a killed, errored or never-started feature is not, however the pass ended.
        Findings are attributed per feature (`attribute_findings`); one finding that fits no ran
        feature means the run's results cannot be separated, and nothing is cached from it.
        Degrades, never raises."""
        if self.result_cache is None or not keys or not ran_ids:
            return
        try:
            ran = set(ran_ids)
            features: dict[str, dict] = {}
            for rec in read_feature_records(state_dir):
                fid = str(rec.get("featureId"))
                if fid in ran:
                    features[fid] = rec
            scopes = {
                fid: _paths(rec.get("ownedFiles")) | _paths(rec.get("contextFiles")) for fid, rec in features.items()
            }
            raw: list[dict] = []
            findings_dir = state_dir / "findings"
            if findings_dir.is_dir():
                for path in sorted(findings_dir.glob("*.json")):
                    try:
                        record = json.loads(path.read_text())
                    except (OSError, json.JSONDecodeError):
                        continue
                    if isinstance(record, dict):
                        raw.append(record)
            attributed, orphans = attribute_findings(raw, scopes)
            if orphans:
                log.warning(
                    "[pr-reviewer] structural result cache: %d finding(s) fit no reviewed feature; caching nothing",
                    orphans,
                )
                return
            for fid in ran_ids:
                key = keys.get(fid)
                rec = features.get(fid)
                if not key or rec is None or rec.get("status") not in COMPLETED_FEATURE_STATUSES:
                    continue
                self.result_cache.put(key, {"feature": fid, "outcome": "finished", "records": attributed.get(fid, [])})
        except Exception:  # noqa: BLE001 — a cache fault costs a re-run, never the pass
            log.exception("[pr-reviewer] structural result cache store failed")

    def _emit_plan(self, repo: str, pr: int, record: dict, result: str) -> None:
        """One `structural_plan` event per pass (#232 ask 1): what was planned, what finished, and how
        long each feature took — so an over-planned pass can be told from a hang without the log."""
        if self.telemetry is None or not record:
            return
        try:
            outcome = (
                "unavailable"
                if result.startswith(UNAVAILABLE_PREFIX)
                else "partial"
                if result.startswith(PARTIAL_PREFIX)
                else "complete"
            )
            reason = classify_outage(outage_reason(result)) if outcome != "complete" else None
            self.telemetry.emit("structural_plan", repo=repo, pr=pr, outcome=outcome, reason=reason or None, **record)
        except Exception:  # noqa: BLE001 — telemetry never breaks the pass
            log.exception("[pr-reviewer] structural_plan telemetry failed")

    async def review(self, pr: int, repo: str) -> str:
        """The full structural pass → prose header + fenced ADR 0077 findings JSON,
        or an `unavailable(...)` degradation message. Never raises.

        Cache maintenance rides on this entry point (pr-reviewer#87): a one-time
        startup prune clears any garbage accumulated before this wiring existed, and a
        prune after every run — win or fail — holds the checkout cache under its TTL +
        entry/byte caps. Maintenance cadence, never the hot path."""
        if not self._startup_pruned:
            self._startup_pruned = True
            self._prune()  # first use: sweep pre-fix accumulation before anything runs
            self._prune_scratch()  # and scratch dirs a redeploy orphaned mid-run
        scratch: list[Path] = []
        record: dict = {}
        try:
            result = await self._run_review(pr, repo, scratch, record)
            if not result.startswith((UNAVAILABLE_PREFIX, PARTIAL_PREFIX)):
                # A pass that produced findings has nothing left to inspect: drop its state dir
                # (each holds a full report set). A failed pass keeps its dir for a postmortem.
                for d in scratch:
                    shutil.rmtree(d, ignore_errors=True)
            if result.startswith(UNAVAILABLE_PREFIX):
                # The ONLY place the reason is kept (#140). It goes to the relay subagent,
                # which paraphrases it, and a synthesizer that guessed "gateway auth error"
                # one round and "provider error" the next for the same fault; nothing logged
                # it, so the operator who could fix a route or a key never saw which it was.
                log.warning("[pr-reviewer] structural pass unavailable on %s#%s: %s", repo, pr, result.splitlines()[0])
            elif result.startswith(PARTIAL_PREFIX):
                log.warning("[pr-reviewer] structural pass PARTIAL on %s#%s: %s", repo, pr, result.splitlines()[0])
            self._emit_plan(repo, pr, record, result)
            return result
        finally:
            self._prune()  # after each use — success or degradation alike

    async def _run_review(
        self, pr: int, repo: str, scratch: list[Path] | None = None, record: dict | None = None
    ) -> str:
        record = {} if record is None else record
        if err := bad_repo(repo):
            return unavailable(err)
        gateway_key, gateway_base = self._gateway_creds()
        if not gateway_key:
            if self.gateway_api_key_env:
                if not self.gateway_base_url:
                    return unavailable(
                        "no gateway credentials (pr_reviewer.gateway_api_key_env is set but "
                        "pr_reviewer.gateway_base_url is empty; the named key is only sent to that URL)"
                    )
                return unavailable(
                    f"no gateway credentials (pr_reviewer.gateway_api_key_env names "
                    f"{self.gateway_api_key_env}, which is unset or empty)"
                )
            return unavailable(
                "no gateway credentials (GATEWAY_API_KEY / OPENAI_API_KEY unset, no model.api_key in host config)"
            )

        refs = await resolve_pr_refs(repo, pr)
        if isinstance(refs, str):
            return unavailable(refs)
        head_sha, base_sha = refs

        token = await self._resolve_git_token()
        try:
            checkout = await self.cache.resolve(repo, head_sha, token)
        except CheckoutError as exc:
            return unavailable(f"checkout failed: {exc}")

        changed = await self._changed_files(checkout, base_sha)
        # An epic reviewed by its residual (#273): plan, select and confine to the residual commits'
        # files only, so the attested slices neither fill the feature cap nor cost the budget.
        scope = structural_scope(repo, pr, head_sha)
        if scope is not None and changed is not None:
            changed = {p for p in changed if _norm_path(p) in scope}

        repo_dir = self.state_root / repo.replace("/", "-")
        repo_dir.mkdir(parents=True, exist_ok=True)
        self._prune_scratch(repo_dir)
        state_dir = repo_dir / SCRATCH_DIRNAME / f"{head_sha[:12]}-{uuid.uuid4().hex[:8]}"
        state_dir.mkdir(parents=True)
        if scratch is not None:
            scratch.append(state_dir)  # review() drops it on success, keeps it on failure
        # Provider-failure captures are diagnostics that must outlive the scratch dir: point the
        # dir clawpatch writes them into at the repo's persistent one.
        captures = repo_dir / "provider-failures"
        captures.mkdir(exist_ok=True)
        (state_dir / "provider-failures").symlink_to(captures, target_is_directory=True)

        env = os.environ.copy()
        env["GATEWAY_API_KEY"] = gateway_key
        if gateway_base:
            env["OPENAI_BASE_URL"] = gateway_base
        # The CLI's own gateway-request timeout must sit strictly inside our wall-clock budget, and
        # an inherited CLAWPATCH_GATEWAY_TIMEOUT_MS must NOT override that (#209): a request allowed
        # to outlive the budget dies by our SIGKILL as an opaque `fetch failed` (~300s) instead of
        # clawpatch's own clean, classifiable gateway timeout. It is set per attempt below.
        inherited_timeout = env.get("CLAWPATCH_GATEWAY_TIMEOUT_MS")

        started = time.monotonic()
        deadline = started + self.budget_s
        record.update(sha=head_sha, base=base_sha, budget_s=self.budget_s, jobs=self.jobs, cap=self.max_features)
        if scope is not None:
            record["scoped_paths"] = len(scope)
        plan = (
            await self._plan(checkout, base_sha, state_dir, env, deadline, changed, scope)
            if self.plan_features
            else None
        )
        cached: list[dict] = []  # result-cache hits (#312): [{"id", "records"}], merged at render
        to_run = list(plan.selected) if plan is not None else []
        feature_keys: dict[str, str] = {}
        render = dict(
            pr=pr,
            repo=repo,
            head_sha=head_sha,
            base_sha=base_sha,
            checkout=checkout,
            changed=changed,
            state_dir=state_dir,
            plan=plan,
            cached=None,
        )
        if plan is None:
            record["planner"] = "since"
            args = [self.bin, "ci", "--provider", "gateway", "--json", "--state-dir", str(state_dir)]
            args += ["--since", base_sha]
        else:
            record.update(
                planner="plugin",
                mapped=plan.mapped,
                eligible=len(plan.eligible),
                selected=len(plan.selected),
                dropped=plan.dropped,
                siblings=plan.siblings,
                dropped_siblings=plan.dropped_siblings,
                low_signal_only=plan.low_signal_only,
                low_signal_files=plan.low_signal_files[:20] or None,
            )
            if not plan.selected:
                # Nothing owns or depends on a changed source file: there is nothing to review, the same
                # answer `ci --since` gives an untouched map (see `FeaturePlan` for the lockfile case).
                if self.result_cache is not None:
                    record.update(features_cached=0, features_run=0)
                record["elapsed_s"] = round(time.monotonic() - started, 1)
                return await self._render_findings(**render, elapsed=time.monotonic() - started)
            if self.result_cache is not None:
                # Serve what an earlier pass already reviewed (#312): a feature whose prompt inputs
                # and engine/model/plugin versions are unchanged is a hit; only the misses run.
                cached, to_run, feature_keys = await self._split_cached(plan, checkout, state_dir, env)
                record.update(features_cached=len(cached), features_run=len(to_run))
                render["cached"] = cached or None
            plan_path = state_dir / PLAN_FILENAME
            plan_path.write_text("".join(f"{f['id']}\n" for f in to_run))
            args = [self.bin, "review", "--provider", "gateway", "--json", "--state-dir", str(state_dir)]
            args += ["--feature-list", str(plan_path)]
        args_tail: list[str] = []
        if self.jobs is not None:
            args_tail += ["--jobs", str(self.jobs)]  # cap the burst one big PR puts on the lane (#221)
        if self.model:
            args_tail += ["--model", self.model]
        args += args_tail

        # One structural pass may run clawpatch twice: a TRANSIENT gateway failure (a dropped
        # request / socket timeout / gateway 5xx — #209) gets a single retry when enough of the
        # budget survives the first attempt. Any other exit degrades exactly as before, never raises.
        attempt = 0
        stderr_seen: list[str] = []
        try:
            # Every selected feature served from the result cache (#312) ⇒ nothing to run: the
            # engine is skipped entirely and the pass renders from the replayed records below.
            while plan is None or to_run:
                attempt += 1
                remaining_s = deadline - time.monotonic()
                attempt_budget_s = max(round(remaining_s), 1)
                gateway_ms = gateway_timeout_ms(attempt_budget_s, inherited_timeout)
                env["CLAWPATCH_GATEWAY_TIMEOUT_MS"] = str(gateway_ms)
                log.debug(
                    "[pr-reviewer] clawpatch attempt %d: gateway timeout=%dms, wall-clock=%ds (budget=%ds, inherited=%s)",
                    attempt,
                    gateway_ms,
                    attempt_budget_s,
                    self.budget_s,
                    inherited_timeout,
                )
                rc, stdout, stderr, timed_out = await self._run_clawpatch(args, checkout, env, attempt_budget_s)
                stderr_seen.append(stderr or "")
                if timed_out:
                    return await self._cut_short(
                        f"timed out after {self.budget_s}s (budget exceeded; review proceeds without it)",
                        f"timed out after {self.budget_s}s (budget exceeded; findings from the finished features kept)",
                        attempt,
                        **render,
                        elapsed=time.monotonic() - started,
                    )
                if rc == 127:
                    return unavailable(
                        _with_attempts(f"`{self.bin}` is not installed (npm: @protolabsai/protopatch)", attempt)
                    )
                if rc == 0:
                    break
                if plan is not None and rc == 2 and "feature-list" in f"{stderr}{stdout}":
                    # An engine without `review --feature-list` (protoPatch < 0.7.0): run the pass the
                    # pre-#232 way instead of losing it. Not a gateway attempt, so it is not counted.
                    log.warning("[pr-reviewer] clawpatch has no --feature-list; using ci --since (needs >= 0.7.0)")
                    plan = render["plan"] = None
                    # `ci --since` re-reviews everything itself: drop the cache hits (nothing to
                    # merge, nothing attributable to store) along with the plan's telemetry fields.
                    cached, to_run, feature_keys = [], [], {}
                    render["cached"] = None
                    record.pop("features_cached", None)
                    record.pop("features_run", None)
                    record.update(planner="since", feature_list_unsupported=True)
                    args = [self.bin, "ci", "--provider", "gateway", "--json", "--state-dir", str(state_dir)]
                    args += ["--since", base_sha] + args_tail
                    attempt -= 1
                    continue
                reason_name = _EXIT_REASONS.get(rc, "runtime failure")
                detail = redact(redact((stderr or stdout).strip()[-400:], token), gateway_key)
                reason = f"clawpatch exit {rc} ({reason_name}): {detail}"
                remaining_s = deadline - time.monotonic()
                if (
                    attempt == 1
                    and is_transient_gateway_failure(rc, stderr or stdout)
                    and remaining_s >= RETRY_MIN_BUDGET_S
                ):
                    log.warning(
                        "[pr-reviewer] clawpatch transient gateway failure (exit %d) on attempt %d; retrying "
                        "once with %.0fs of the %ds budget left (#209)",
                        rc,
                        attempt,
                        remaining_s,
                        self.budget_s,
                    )
                    continue
                return await self._cut_short(reason, reason, attempt, **render, elapsed=time.monotonic() - started)
            if plan is not None and plan.gap:
                # Every planned feature finished, but the plan itself left out features the diff
                # touches: a coverage gap, never a complete pass (the fail-open this guards: a capped
                # pass reading as clean). A cache hit counts as reviewed — its findings are in the
                # pass — just not re-run. Left-out SIBLINGS (#340) are not a gap: the diff touches
                # none of their own code, the header says how many, and the pass is complete.
                done = pass_coverage(state_dir)
                return await self._render_findings(
                    **render,
                    elapsed=time.monotonic() - started,
                    partial=(
                        f"{(done[0] if done else len(to_run)) + len(cached)} of {plan.required} features reviewed",
                        f"{FEATURE_CAP_REASON}: the {len(plan.selected)} features with the most changed lines "
                        f"were reviewed, {plan.gap} were not (structural_max_features={plan.cap})",
                    ),
                )
            return await self._render_findings(**render, elapsed=time.monotonic() - started)
        finally:
            record["attempts"] = attempt
            record["elapsed_s"] = round(time.monotonic() - started, 1)
            if plan is not None and plan.selected:
                ids = [f["id"] for f in plan.selected]
                outcomes = feature_outcomes(stderr_seen[-1] if stderr_seen else "", state_dir, ids)
                cached_ids = {h["id"] for h in cached}
                for row in outcomes:
                    if row["id"] in cached_ids:
                        row["status"] = "cached"  # served from the result cache, not run (#312)
                ranked = {f["id"]: f for f in plan.selected}
                record["features"] = [{**ranked[o["id"]], **o} for o in outcomes]
                record["finished"] = sum(o["status"] == "finished" for o in outcomes)
                # Cache what THIS run completed — on every exit, success or cut short alike; the
                # per-feature status gate inside keeps partial/killed/errored features out.
                self._store_results(state_dir, [f["id"] for f in to_run], feature_keys)

    async def _cut_short(self, reason: str, partial_reason: str, attempt: int, **render) -> str:
        """The answer for a pass that did not finish: its findings so far, or an outage (#205).

        Any non-zero exit or budget kill used to return `unavailable()` and drop everything — including
        the findings features that HAD finished had already written (49 of them across three
        budget-killed passes on one night). When at least one claimed feature finished, those findings
        are returned as a PARTIAL result: still a lane gap (the verdict stays capped at WARN), but the
        findings are not lost. With nothing finished it is the outage it always was. Never raises.

        With a plan (#232) the denominator is every ELIGIBLE feature, not just the planned ones, so a
        pass that was both capped and cut short says how much of the diff's features it really covered
        (left-out siblings, which the diff does not touch, are not in it — #340).
        A result-cache hit (#312) counts as reviewed on both sides of the fraction: its findings are
        already in hand, so a pass cut short after serving hits still returns them as a partial."""
        cached = render.get("cached") or []
        try:
            coverage = pass_coverage(render["state_dir"])
            finished = (coverage[0] if coverage else 0) + len(cached)
            if finished > 0:
                plan = render.get("plan")
                claimed = (coverage[1] if coverage else 0) + len(cached)
                total = max(claimed, plan.required) if plan is not None else claimed
                return await self._render_findings(
                    **render,
                    partial=(
                        f"{finished} of {total} features reviewed",
                        _with_attempts(partial_reason, attempt),
                    ),
                )
        except Exception:  # noqa: BLE001 — salvage is best-effort; the outage below is the safe answer
            log.exception("[pr-reviewer] could not salvage a cut-short structural pass")
        return unavailable(_with_attempts(reason, attempt))

    async def _render_findings(
        self,
        *,
        pr: int,
        repo: str,
        head_sha: str,
        base_sha: str,
        checkout: Path,
        changed: set[str] | None,
        state_dir: Path,
        elapsed: float,
        partial: tuple[str, str] | None = None,
        plan: FeaturePlan | None = None,
        cached: list[dict] | None = None,
    ) -> str:
        """The header + fenced findings array for a pass, complete — or partial when `partial` is
        (coverage, reason). The one place findings are read, confined and pre-marked. `cached`
        (result-cache hits, #312) rides its raw records through the SAME read as the fresh ones:
        the same diff confinement, dedup, anchor choice, lint check and refutation pre-marks."""
        ranges = await self._changed_ranges(checkout, base_sha)
        replayed = [r for hit in cached or [] for r in hit.get("records") or [] if isinstance(r, dict)]
        would_drop: list[dict] = []
        findings = read_findings(
            state_dir, changed, ranges, cached=replayed, line_scope=self.line_scope, would_drop=would_drop
        )
        if self.line_scope != "off":
            _telemetry(self.cfg).emit(
                "structural_line_scope",
                repo=repo,
                pr=pr,
                sha=head_sha,
                mode=self.line_scope,
                reported=len(findings),
                would_drop=len(would_drop),
                dropped=[
                    {**{key: f[key] for key in ("file", "line", "severity")}, "claim": f["claim"][:200]}
                    for f in would_drop
                ],
            )
        # A finding that cites a lint rule is settled by the linter CI runs, not by a model
        # (#232 ask 6, protoAgent#4017 r1: F841 on a tuple-unpack target, which F841 never
        # flags). Refuted ⇒ dropped here, before the relay can carry it; anything uncertain
        # leaves the finding as it was. Bounded and never raises.
        findings, lint_refuted, lint_version = await self.lint.check(checkout, findings)
        # A repeat of a claim this repo's verifier already refuted, at a spot this PR does
        # not touch, goes to the synthesizer already marked (#190) — it is dropped there
        # instead of costing a verify round on every PR that touches the file.
        premarked = premark_refuted(findings, self.refutations, repo, ranges)
        confinement = f"{len(changed)} changed file(s)" if changed is not None else "unconfined (diff unavailable)"
        repeats = f", {premarked} refuted before (pre-marked)" if premarked else ""
        header = (
            f"{PARTIAL_HEADER if partial else 'protoPatch structural pass on'} {repo}#{pr} — "
            f"head {head_sha[:12]}, base {base_sha[:12]}, {elapsed:.0f}s, {len(findings)} reportable finding(s)"
            f"{' from the features that finished' if partial else ''}{repeats}"
            f"{render_refuted(lint_refuted, lint_version)}, scope: {confinement}"
            f"{f'; {plan.summary()}' if plan is not None else ''}"
            f"{f'; {len(cached)} feature(s) served from the result cache' if cached else ''}."
        )
        if partial:
            return partial_result(partial[0], partial[1], header, findings)
        return f"{header}\n\n```json\n{json.dumps(findings, indent=2)}\n```"


def _telemetry(cfg: dict):
    """The plugin's telemetry sink, at the same home the dispatcher writes to (see __init__)."""
    from . import _state_home
    from .telemetry import Telemetry

    return Telemetry(_state_home(cfg or {}))


def get_tools(cfg: dict) -> list:
    """The plugin's tools — built against the live per-agent config."""
    from langchain_core.tools import tool

    runner = ProtoPatchRunner(cfg, telemetry=_telemetry(cfg))
    default_repo = str((cfg or {}).get("default_repo") or "")

    @tool
    async def protopatch_review(pr: int, repo: str = "") -> str:
        """Run the protoPatch structural analysis engine over a pull request and return its findings as the standard fenced findings JSON (each item carries source: "protopatch"). Head and base SHAs are resolved from the PR server-side. Expensive (an LLM-backed engine, minutes): call it at most ONCE per review. If it reports PROTOPATCH UNAVAILABLE, relay the Gap it describes and an empty findings array — never retry, never invent findings. Args: pr = the pull-request number; repo = owner/name (omit to use the configured default)."""
        # When this PR is being reviewed by a bound round, an omitted repo resolves to THAT
        # round's repo, never `default_repo` (#279): default_repo pointing at another repo
        # must not silently run the structural pass over the wrong PR. An explicit repo still
        # wins, and a direct call outside any round falls back to default_repo as before.
        target = (repo or "").strip() or bound_repo(int(pr)) or default_repo
        try:
            return await runner.review(int(pr), target)
        except Exception as exc:  # noqa: BLE001 — the panel must degrade, never crash
            log.exception("[pr-reviewer] protopatch_review failed unexpectedly")
            return unavailable(f"unexpected error: {type(exc).__name__}: {exc}")

    return [protopatch_review]
