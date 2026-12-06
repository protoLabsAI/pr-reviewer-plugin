"""Findings → verdict, and the posted comment body (ADR 0078 C).

The verdict mapping is a PURE function of the final findings list — the model never
"chooses" a verdict (Quinn's #748 lesson, generalized). The posted body carries a
machine-readable marker line so prior-review recall and per-head-SHA promotion dedup
read GitHub itself as the store (ADR 0078 D5 — no local review DB to drift).

In-diff confinement (open-swe's `add_finding` lesson, applied at our seam): the panel
prompts ask finders to stay inside the diff, but nothing enforced it — a finding on an
untouched file could gate a merge. `confine_findings` makes it a property: findings
whose `file` isn't one of the PR's changed paths never reach `verdict_for`. It fails
OPEN on an empty/unreadable changed-path list — an unreadable file list must never
launder a FAIL into a PASS.

Severity → verdict: any confirmed-or-unverdicted blocker/major ⇒ FAIL (real defects
gate); only minors, or majors the verify pass left "uncertain" ⇒ WARN (worth a human
glance, not a block); empty or nits-only ⇒ PASS. A finding the verifier REFUTED never
reaches this function (the report pass drops them).
"""

from __future__ import annotations

import difflib
import json
import re

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

# The per-finding status a mid-round push demotes `confirmed` to (issue #82). The round
# verified its findings against the head it pinned at dispatch; a commit pushed while
# the finders ran may have addressed them, so the finding keeps rendering and keeps
# being recalled — it just stops claiming an authority the verification no longer has.
POSSIBLY_ADDRESSED = "possibly addressed"

STALE_NOTE = (
    "the PR head advanced while this round ran and the new commits touch this finding's "
    "region — verified against the superseded head, so it may already be addressed"
)

# The marker must tolerate attributes it does not know about. It anchors on head +
# verdict, accepts `promoted`, and then allows ANY further `key=value` pairs before the
# close. v0.13.0 appended `findings=N` after `promoted=true` and this regex — which
# required `-->` right after `promoted` — stopped matching entirely. A marker that fails
# to parse is not read as ours, so `already-promoted` never fired and approve-on-green
# re-approved the same head every sweep tick, forever. An unparsed marker is silent and
# its consequences are not: extensibility here is a correctness property, not neatness.
_MARKER_RE = re.compile(
    r"<!--\s*protoagent-qa-review\s+head=(?P<head>[a-f0-9]{7,40})\s+verdict=(?P<verdict>PASS|WARN|FAIL)"
    r"(?:\s+promoted=(?P<promoted>true|false))?"
    r"(?:\s+[A-Za-z_][A-Za-z0-9_]*=[^\s>]*)*"
    r"\s*-->"
)


# ── reading the report step's output (protoAgent#2439) ───────────────────────
# The raw output is NOT the review, and this module never treats it as such. It arrives
# wrapped in the engine's delegation banner (`[review-synthesizer completed: …]`, meant
# for an agent reading a delegation result, not for a PR) and — when the serving lane's
# reasoning parser doesn't split deliberation onto the native `reasoning` channel
# (homelab-iac#219) — with the model's entire chain-of-thought in `content` ahead of the
# answer. #2439 is what that looked like published: a full "Actually, let me
# reconsider…" monologue, including a DRAFT dispositions block, on a public PR.
#
# The fix is not to cut the preamble off. A cut has to decide where the answer starts,
# so it fails OPEN the moment the model doesn't cooperate — and non-cooperation is the
# whole failure mode here. The body is instead BUILT from three parsed blocks (brief,
# dispositions, findings); text outside them is never published because no code path
# publishes it. That holds whatever the lane does with `content`.
_HARDSTOP_RE = re.compile(r"\A\[[^\]\n]*\bhard-stopped at max_turns:[^\]\n]*\]")

_BRIEF_OPEN_FALLBACK, _BRIEF_CLOSE_FALLBACK = "<!-- brief -->", "<!-- /brief -->"

# A brief is 3-6 lines. The cap is a backstop against a model that dumps its whole
# deliberation INSIDE the delimiters — bounded, so the failure is a truncated brief
# rather than an unbounded one.
_BRIEF_LIMIT = 4000


def _brief_delimiters() -> tuple[str, str]:
    """The host's delimiters, so the two can't drift; the literals when there's no host
    (this module is imported host-free by the test suite, like `_parse_findings`)."""
    try:
        from graph.review.findings import BRIEF_CLOSE, BRIEF_OPEN

        return str(BRIEF_OPEN), str(BRIEF_CLOSE)
    except Exception:  # noqa: BLE001 — host-free fallback
        return _BRIEF_OPEN_FALLBACK, _BRIEF_CLOSE_FALLBACK


def _clean_brief(text: str) -> str:
    """Bound what the one free-text field can do.

    The brief is the only model-authored prose the body carries, and finder reports
    quote untrusted PR content into the panel, so it is reachable by anything a PR
    author can write. Two things it must not be able to do:

    - **Carry a fenced JSON array.** `extract_findings_json` reads this round's
      findings back off the posted body for next-round recall; an array in the brief
      is a second candidate for that read.
    - **Carry an HTML comment.** The verdict marker IS an HTML comment, and promotion
      dedup/round history parse it off the body. Neutering `<!--` outright is one rule
      instead of a blocklist, and a real brief has no reason to contain one.
    """
    out = re.sub(r"```.*?```", "", text or "", flags=re.DOTALL).replace("```", "")
    out = out.replace("<!--", "&lt;!--").strip()
    return (out[: _BRIEF_LIMIT - 1] + "…") if len(out) > _BRIEF_LIMIT else out


def extract_brief(output: str) -> tuple[str, bool]:
    """`(brief, found)` — the prose brief from BETWEEN its delimiters.

    Takes the LAST opener: a model that drafts its answer inside its deliberation emits
    the block twice, and the final one is the real deliverable.

    An opener with no closer is bounded at the next fence rather than run to EOF — an
    unterminated brief must not swallow the findings JSON (or any thinking that follows
    it). No opener at all ⇒ `("", False)`, and the caller says so in the body: an
    unreadable brief is a visibly missing brief, never a silent fallback to raw text.
    """
    text = output or ""
    open_d, close_d = _brief_delimiters()
    start = text.rfind(open_d)
    if start == -1:
        return "", False
    start += len(open_d)
    end = text.find(close_d, start)
    if end == -1:
        fence = text.find("```", start)
        end = fence if fence != -1 else len(text)
    return _clean_brief(text[start:end]), True


def report_hard_stopped(output: str) -> bool:
    """Did the report step get cut off at max_turns? The engine says so in a banner it
    prepends to the output. Nothing else surfaces it — `degraded`/`complete` cover finder
    timeouts, not a truncated synthesis — and since the body no longer echoes any raw
    text, this would otherwise be lost silently. Anchored, because the engine prepends
    it: a model quoting the phrase mid-report cannot fake one."""
    return bool(_HARDSTOP_RE.match(output or ""))


# Scope classification (#300) — the ADR 0077 field every blocking finding carries. `in-diff`
# means the defect falls in (or is owned by) this PR's change and gates as before; `pre-existing`
# means it is positively shown to reproduce at the merge-base, so the PR did not cause it. An
# ABSENT scope reads as `in-diff` (the fail-closed default): relief is only ever the explicit
# `pre-existing` mark. `projectBoard-plugin#653` reads this field off the posted findings record.
IN_DIFF_SCOPE = "in-diff"
PRE_EXISTING_SCOPE = "pre-existing"


def is_pre_existing(finding: object) -> bool:
    """A finding positively classified `pre-existing` (#300): it reproduces at the merge-base,
    so it is excluded from the verdict, rendered apart, and never carried. Anything else —
    including a finding with no scope — reads as in-diff and gates as before."""
    return isinstance(finding, dict) and str(finding.get("scope") or "").strip().lower() == PRE_EXISTING_SCOPE


def verdict_for(findings: list[dict]) -> str:
    """The pure mapping. `findings` are ADR 0077 dicts (post-report: refuted already dropped).

    A `pre-existing` finding (#300) is excluded here, the same way a refuted one is: it was
    proven to exist at the merge-base, so this PR does not own it and it cannot gate the merge.
    The exclusion is pure — it reads the finding's own `scope` field and nothing else."""
    worst = PASS
    for f in findings:
        if is_pre_existing(f):
            continue
        sev = str(f.get("severity") or "").lower()
        verdict = str(f.get("verdict") or "").lower()
        if sev in ("blocker", "major"):
            if verdict in ("uncertain", POSSIBLY_ADDRESSED):
                # Unproven, or verified against a head the PR has since replaced —
                # worth a human glance, never a block.
                worst = WARN if worst != FAIL else worst
            else:  # confirmed, or no verify annotation — trust the panel
                return FAIL
        elif sev == "minor":
            worst = WARN if worst != FAIL else worst
        # nits never move the verdict
    return worst


def _norm_path(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.removeprefix("/")


def confine_findings(findings: list[dict], changed_paths: list[str]) -> tuple[list[dict], list[dict]]:
    """(kept, dropped). A finding must anchor to a file this PR actually changed —
    file-less findings are contract violations (gaps belong in prose, not the array)
    and drop too. Empty `changed_paths` means the file list was unreadable: skip
    confinement entirely (fail open) rather than dropping everything to PASS."""
    changed = {_norm_path(p) for p in changed_paths if p and p.strip()}
    if not changed:
        return list(findings), []
    kept: list[dict] = []
    dropped: list[dict] = []
    for finding in findings:
        file = _norm_path(str(finding.get("file") or ""))
        (kept if file and file in changed else dropped).append(finding)
    return kept, dropped


# Structural scoping (#232 ask 7) — confinement's line-level step, for the structural lane only.
# `confine_findings` keeps a finding on any file the PR touched; protoPatch reviews whole
# FEATURES (`--since <base>`), so on a touched file it also reports what was already there.
# protoAgent#4017 r3: seven findings in `operator_api/config_routes.py`, whose only hunk was a
# comment — and they made up the verdict.
NEARBY_NOTE = (
    "nearby: in code this PR did not change (outside its changed lines and the functions they sit "
    "in) — reported, not gated (#232)"
)
STRUCTURAL_SOURCE = "protopatch"
_PYTHON_SUFFIXES = (".py", ".pyi")


def _function_spans(source: str) -> list[tuple[int, int]] | None:
    """(first, last) line of every function in a Python file, decorators included — or None
    when it does not parse. `ast.parse` only parses; nothing in the file runs."""
    import ast

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    spans: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            spans.append((start, int(getattr(node, "end_lineno", None) or node.lineno)))
    return spans


def _in_changed_scope(file: str, line: object, spans: list[tuple[int, int]] | None, text: str | None) -> bool | None:
    """Is `line` inside the code this PR changed? `True` = inside a changed hunk, or (Python)
    inside a function the PR changed; `False` = provably outside; `None` = cannot be
    established (no hunks for the file, a non-positive-int line, a line past the end of the
    head text, or a Python file that could not be read or parsed). Callers fail CLOSED on
    `None` — the core of `nearby_structural` (#232). (#300's pre-existing classification maps the
    line to the merge-base through the raw hunks instead; see `base_reproduction_precondition`.)"""
    if not spans or isinstance(line, bool) or not isinstance(line, int) or line <= 0:
        return None
    if any(start <= line <= end for start, end in spans):
        return True
    if isinstance(text, str) and line > len(text.splitlines()):
        return None  # cites a line the head does not have — unmappable
    if file.endswith(_PYTHON_SUFFIXES):
        functions = _function_spans(text) if isinstance(text, str) else None
        if functions is None:
            return None
        changed = [f for f in functions if any(f[0] <= end and start <= f[1] for start, end in spans)]
        if any(start <= line <= end for start, end in changed):
            return True
    return False


def nearby_structural(
    findings: list[dict],
    ranges: dict[str, list[tuple[int, int]]] | None,
    sources: dict[str, str | None] | None = None,
) -> list[int]:
    """Indexes of the structural findings that sit in code this PR did not change.

    `ranges` are the PR's base→head changed lines per file, head-side and context-padded
    (`rounds.delta_ranges` over the PR's own `/files` patches). For a Python file a finding is
    also in scope anywhere inside a function the PR changed — a hunk-only rule would demote a
    defect the change caused a few lines further down its own function. `sources` is the file
    at the reviewed head (None = could not be read).

    Fails CLOSED — the finding keeps gating — whenever its place cannot be established: not
    a `source: protopatch` finding (the LLM lanes read the diff itself, so what they cite
    outside a hunk is usually the change's own consequence); no line; a file the read does
    not list, or lists without a patch (binary, too large); a line past the end of the file;
    a Python file that could not be read or parsed. None `ranges` (unreadable) scopes nothing.
    """
    if not ranges:
        return []
    out: list[int] = []
    for i, finding in enumerate(findings or []):
        if not isinstance(finding, dict) or str(finding.get("source") or "").strip().lower() != STRUCTURAL_SOURCE:
            continue
        file = _norm_path(str(finding.get("file") or ""))
        text = (sources or {}).get(file)
        if _in_changed_scope(file, finding.get("line"), ranges.get(file), text) is False:
            out.append(i)
    return out


def line_in_diff(
    finding: dict,
    ranges: dict[str, list[tuple[int, int]]] | None,
    sources: dict[str, str | None] | None,
) -> bool | None:
    """Does the finding's cited line fall inside the PR's changed hunks (or, in Python, a
    function the PR changed)? `True`/`False`/`None` as `_in_changed_scope` — `None` ranges
    (unreadable diff) is `None` (cannot say), which every caller fails closed on. #300."""
    if not ranges:
        return None
    file = _norm_path(str(finding.get("file") or ""))
    return _in_changed_scope(file, finding.get("line"), ranges.get(file), (sources or {}).get(file))


def claim_references_changed(finding: dict, changed_paths: object) -> bool:
    """Does the finding's claim/evidence/note name a file this PR changed? If so the defect
    plausibly DEPENDS on code the PR touched (a cross-file break, a removed behaviour), so it
    is not safe to call pre-existing — fail CLOSED. Matches a changed path or its basename as
    a substring: over-matching only ever DENIES relief, the safe direction (#300)."""
    hay = " ".join(str(finding.get(k) or "") for k in ("claim", "evidence", "note"))
    for p in changed_paths or []:
        norm = _norm_path(str(p or ""))
        if not norm:
            continue
        base = norm.rsplit("/", 1)[-1]
        if norm in hay or (base and base in hay):
            return True
    return False


# The hunk header carries BOTH sides — `@@ -oldstart,oldcount +newstart,newcount @@` — because
# #300 maps a head line to its merge-base counterpart line-for-line, which needs the old side
# too (`delta_ranges`'s `_HUNK_RE` keeps only the new side it cares about).
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def parse_hunks(patches: object) -> dict[str, list[tuple[int, int, int, int]]]:
    """`{normalized file: [(old_start, old_count, new_start, new_count), …]}` from a PR/compare
    `/files` payload's unified-diff `patch` hunks (#300). A file present with no readable patch
    (binary, truncated) maps to `[]` — changed, structure unknown. This is the raw hunk geometry
    `map_head_line_to_base` walks; `delta_ranges` derives its padded head-side ranges separately."""
    out: dict[str, list[tuple[int, int, int, int]]] = {}
    for entry in patches or []:
        if not isinstance(entry, dict):
            continue
        path = _norm_path(str(entry.get("filename") or ""))
        if not path:
            continue
        hunks = out.setdefault(path, [])
        for m in _HUNK_HEADER_RE.finditer(str(entry.get("patch") or "")):
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            new_start = int(m.group(3))
            new_count = int(m.group(4)) if m.group(4) is not None else 1
            hunks.append((old_start, old_count, new_start, new_count))
    return out


def _valid_line(line: object) -> bool:
    return isinstance(line, int) and not isinstance(line, bool) and line > 0


def map_head_line_to_base(line: object, hunks: list[tuple[int, int, int, int]] | None) -> int | None:
    """The merge-base (OLD-side) line a HEAD (new-side) line maps to through the PR's hunks,
    or None when the line falls INSIDE a changed hunk (unmappable — it IS the change). A file
    the PR never touched (`hunks` None/empty) maps identically. A line outside every hunk shifts
    by the cumulative net line delta of the hunks ABOVE it (#300)."""
    if not _valid_line(line):
        return None
    delta = 0
    for old_start, old_count, new_start, new_count in sorted(hunks or [], key=lambda h: h[2]):
        if new_count > 0:
            new_end = new_start + new_count - 1
            if new_start <= line <= new_end:
                return None  # inside a changed hunk — this line IS the change, not pre-existing
            before = new_end < line
        else:  # a pure deletion occupies no head line; GNU convention puts it after `new_start`
            before = new_start < line
        if before:
            delta += new_count - old_count
    return line - delta


def map_base_line_to_head(line: object, hunks: list[tuple[int, int, int, int]] | None) -> int | None:
    """The inverse of `map_head_line_to_base`: the HEAD (new-side) line an OLD-side line maps to,
    or None when that old line falls inside a changed hunk (it was touched). Used to re-anchor a
    prior finding's line from the head it was raised at to the current head (#300)."""
    if not _valid_line(line):
        return None
    delta = 0
    for old_start, old_count, new_start, new_count in sorted(hunks or [], key=lambda h: h[0]):
        if old_count > 0:
            old_end = old_start + old_count - 1
            if old_start <= line <= old_end:
                return None  # the push touched this line — it must not be classified (#300 step 2)
            before = old_end < line
        else:  # a pure insertion occupies no old line
            before = old_start < line
        if before:
            delta += new_count - old_count
    return line + delta


def base_reproduction_precondition(
    finding: dict,
    hunks: list[tuple[int, int, int, int]] | None,
    head_sources: dict[str, str | None] | None,
    base_sources: dict[str, str | None] | None,
    changed_paths: object,
) -> bool:
    """The DETERMINISTIC gate (#300): is this finding even ELIGIBLE for the base verifier?

    True only when the cited HEAD line maps to the merge-base through the PR's hunks line-for-line
    AND the mapped base line is BYTE-IDENTICAL to the head line AND the claim names no file the PR
    changed. This is never a text search (`x in base_text.splitlines()` matched a line that merely
    happens to recur): the mapping pins the exact base line. A line it cannot map (inside a changed
    hunk), a mismatch, a blank line, an unreadable head/base, or a claim leaning on changed code all
    return False ⇒ IN-DIFF. The verifier then makes the actual reproduces-at-base call — this only
    decides whom it is even worth asking, and fails CLOSED like #232's `nearby_structural`."""
    file = _norm_path(str(finding.get("file") or ""))
    head_text = (head_sources or {}).get(file)
    base_text = (base_sources or {}).get(file)
    if not isinstance(head_text, str) or not isinstance(base_text, str):
        return False  # head or merge-base unreadable ⇒ ambiguous ⇒ keep gating
    line = finding.get("line")
    base_line = map_head_line_to_base(line, hunks)
    if base_line is None:
        return False  # in a changed hunk, or no valid line ⇒ in-diff
    head_lines = head_text.splitlines()
    base_lines = base_text.splitlines()
    if not (1 <= line <= len(head_lines)) or not (1 <= base_line <= len(base_lines)):
        return False  # a line past the end of either side cannot be proven pre-existing
    cited = head_lines[line - 1]
    if not cited.strip():
        return False  # a blank line proves nothing
    if cited != base_lines[base_line - 1]:
        return False  # not byte-identical at the mapped base line ⇒ the PR owns it
    if claim_references_changed(finding, changed_paths):
        return False  # plausibly depends on code the PR changed ⇒ keep gating
    return True


def mark_nearby(finding: dict) -> dict:
    """A NEW dict for a nearby finding: flagged, and noted so the reader sees why it did not gate."""
    item = dict(finding)
    item["nearby"] = True
    note = str(item.get("note") or "").strip()
    if NEARBY_NOTE not in note:
        item["note"] = f"{note} — {NEARBY_NOTE}" if note else NEARBY_NOTE
    return item


def render_nearby_footnote(nearby: list[dict]) -> str:
    """The trailer section for findings scoped out of the verdict — "" when there are none."""
    if not nearby:
        return ""
    lines = "\n".join(
        f"- `{f.get('file') or '(no file)'}:{f.get('line')}` ({f.get('severity') or '?'}) — "
        f"{str(f.get('claim') or '')[:160]}"
        for f in nearby
    )
    return (
        f"\n\n---\n_{len(nearby)} structural finding(s) are **nearby notes**, not part of the verdict: "
        f"they sit in code this PR did not change (outside its changed lines and the functions "
        f"those lines are in). Worth a look; not a request for this PR._\n{lines}"
    )


PRE_EXISTING_SECTION_TITLE = "Pre-existing, not blocking"


def pre_existing_dedup_key(finding: dict) -> str:
    """The key an operator (or `projectBoard-plugin#653`) dedups a pre-existing finding on:
    its normalized file plus its normalized claim (#300). Two reviews that surface the same
    merge-base defect produce the same key, so it is filed once."""
    file = _norm_path(str(finding.get("file") or "")) or "(no file)"
    claim = " ".join(str(finding.get("claim") or "").lower().split())
    return f"{file}::{claim}"


def suggested_issue_title(finding: dict) -> str:
    """A ready-to-file title for a pre-existing finding (#300) — tracked, not dropped."""
    file = _norm_path(str(finding.get("file") or "")) or "(no file)"
    claim = " ".join(str(finding.get("claim") or "").split())
    claim = (claim[:79] + "…") if len(claim) > 80 else (claim or "pre-existing defect")
    return f"Pre-existing: {claim} ({file})"


def render_pre_existing_section(pre_existing: list[dict]) -> str:
    """The "Pre-existing, not blocking" body section (#300) — "" when there are none.

    Each row carries a dedup key and a suggested issue title so the defect is TRACKED
    (filed against the default branch), not silently dropped. Auto-filing is out of scope
    (projectBoard-plugin#653); this is what an operator, or the board, files from."""
    rows = [f for f in pre_existing or [] if isinstance(f, dict)]
    if not rows:
        return ""
    lines = []
    for f in rows:
        loc = str(f.get("file") or "(no file)")
        line = f.get("line")
        if isinstance(line, int) and not isinstance(line, bool) and line > 0:
            loc = f"{loc}:{line}"
        sev = str(f.get("severity") or "?").lower()
        claim = str(f.get("claim") or "")[:160]
        lines.append(
            f"- `{loc}` ({sev}) — {claim}\n"
            f"  - dedup key: `{pre_existing_dedup_key(f)}`\n"
            f"  - suggested issue: {suggested_issue_title(f)}"
        )
    return (
        f"\n\n---\n### {PRE_EXISTING_SECTION_TITLE}\n"
        f"_{len(rows)} finding(s) reproduce at the merge-base — the defect predates this PR, so it does "
        f"not gate the merge and is not carried. Worth filing against the default branch (#300)._\n" + "\n".join(lines)
    )


_SEV_MARK = {"blocker": "🔴", "major": "🟠", "minor": "🟡", "nit": "⚪"}
_VERDICT_MARK = {
    "confirmed": "confirmed",
    "uncertain": "⚠️ uncertain",
    "refuted": "~~refuted~~",
    POSSIBLY_ADDRESSED: "⏳ possibly addressed",
}


def _cell(text: object, limit: int = 160) -> str:
    """One markdown table cell: no pipes, no newlines, bounded — so a claim quoting a
    diff (which contains both) can't break the table."""
    s = re.sub(r"\s+", " ", str(text or "")).replace("|", "\\|").strip()
    return (s[: limit - 1] + "…") if len(s) > limit else s


def render_findings_table(findings: list[dict]) -> str:
    """The findings as a scannable markdown table instead of a raw JSON dump. The JSON
    stays in the body too (collapsed) — prior-round recall reads it back, so it can't go.

    `verdict` here is the verifier's per-finding annotation (confirmed/uncertain/refuted),
    not the review verdict."""
    rows = [f for f in findings if isinstance(f, dict)]
    if not rows:
        return ""
    order = {"blocker": 0, "major": 1, "minor": 2, "nit": 3}
    rows.sort(key=lambda f: order.get(str(f.get("severity") or "").lower(), 4))
    out = ["| | Severity | Location | Finding | Verified |", "|---|---|---|---|---|"]
    for f in rows:
        sev = str(f.get("severity") or "?").lower()
        loc = str(f.get("file") or "(no file)")
        line = f.get("line")
        if isinstance(line, int) and line > 0:
            loc = f"{loc}:{line}"
        vmark = _VERDICT_MARK.get(str(f.get("verdict") or "").lower(), str(f.get("verdict") or ""))
        if f.get("nearby"):
            vmark = f"{vmark} · nearby, not gating" if vmark else "nearby, not gating"
        out.append(f"| {_SEV_MARK.get(sev, '•')} | {sev} | `{_cell(loc, 80)}` | {_cell(f.get('claim'))} | {vmark} |")
    return "\n".join(out)


_DISPOSITION_MARK = {"fixed": "✅", "open": "🔴", "refuted": "🚫"}


def render_dispositions_table(rows: list[dict]) -> str:
    """What the panel says happened to each prior blocker/major. Rendered from the parsed
    rows rather than by echoing the model's fenced block — nothing reads this table back
    off a posted body (`parse_dispositions` runs on the raw output), so the body carries
    the human form only, and the findings array stays the one JSON block in it. What the
    gate reads back is the marker's `disp=` record (#234), which the CODE derives."""
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return ""
    out = ["| | Prior finding | Disposition | Why |", "|---|---|---|---|"]
    for r in rows:
        disp = str(r.get("disposition") or "").lower()
        prior = r.get("prior") or r.get("file") or "(unanchored)"
        mark, label = _DISPOSITION_MARK.get(disp, "•"), disp or "?"
        # `shown` (#260): what the GATE did with the prior, when that differs from the report's
        # word — "refutation not honoured", "fixed — not proven" — so the table never says
        # 🚫 refuted beside a Findings row that still carries the prior.
        shown = r.get("shown")
        if isinstance(shown, (tuple, list)) and len(shown) == 2:
            mark, label = str(shown[0]), str(shown[1])
        out.append(f"| {mark} | `{_cell(prior, 80)}` | {_cell(label, 120)} | {_cell(r.get('why'))} |")
    return "\n".join(out)


def render_findings_block(findings: list[dict], *, covered: bool = True) -> str:
    """The findings as a table plus the machine-readable array in a collapsed <details>.

    The array is not decoration: `extract_findings_json` reads it back off the posted
    body, which is how prior-round recall and `panel_rounds` reconstruct what a round
    found (ADR 0078 D5 — GitHub is the store). It is emitted even when empty, so a clean
    round records an explicit `[]` rather than an absence the next round has to guess at.

    `covered=False` (a lane did not deliver a full pass, #117) withholds the "came back
    clean" line: zero findings from part of the panel is not a clean review.
    """
    payload = json.dumps(findings, indent=2)
    collapsed = f"<details>\n<summary>{_RECORD_SUMMARY}</summary>\n\n```json\n{payload}\n```\n</details>"
    if not findings:
        if not covered:
            return (
                "_No findings from the lanes that ran — coverage was incomplete (see above), so "
                f"this is not a clean review._\n\n{collapsed}"
            )
        return f"_No findings — the review came back clean._\n\n{collapsed}"
    return f"### Findings\n\n{render_findings_table(findings)}\n\n{collapsed}"


CARRIED_NOTE = (
    "carried from a prior round — a confirmed blocker/major this round neither fixed nor "
    "refuted (protoAgent#2283); it keeps gating until positively cleared"
)


SAME_DEFECT_RATIO = 0.8  # claim similarity (SequenceMatcher) that reads as the same defect …
SAME_DEFECT_LINES = 25  # … at a line that MOVED, not anywhere in the file


_IDENTIFIER_TOKEN = re.compile(r"[A-Za-z_][\w.]*\(\)|[\w.-]*[_./:\[\]][\w.\-/:\[\]()]*|\b\d+\b|\b[a-z]+[A-Z]\w*")


# Characters trimmed off a token's ends: sentence punctuation AND parentheses. The path
# alternative of `_IDENTIFIER_TOKEN` may swallow a closing paren of the surrounding prose —
# "(see foo_bar)" yields `foo_bar)` — and the call alternative yields `foo_bar()`; both name
# the same thing as a bare `foo_bar`. Without the parens a claim's punctuation, not its
# identifiers, decided whether two claims matched (#251: this module trimmed ".,;:" while
# refutations.py trimmed ".,;:()", so the verdict readers and the refutation stores
# disagreed about the same pair of claims). Interior characters are never touched, so
# `items[0]` and `a.b` keep their shape.
_TOKEN_STRIP = ".,;:()"


def identifier_tokens(claim: str) -> frozenset[str]:
    """The tokens in a claim that name a THING — `list_users()`, `scripts/x.sh`, `foo_bar`,
    `Cargo.lock`, `v1`, `camelCase`, a bare number — as opposed to its prose. Two claims
    about different sites differ exactly here, however much boilerplate they share.

    The ONE tokenizer: the verdict readers (`_same_defect`) and the refutation stores
    (`refutations.py`) both use it, so they can never disagree about a pair of claims (#251).
    Pass the RAW claim — camelCase is only recognisable before lower-casing."""
    return frozenset(
        t.strip(_TOKEN_STRIP).lower() for t in _IDENTIFIER_TOKEN.findall(str(claim or "")) if t.strip(_TOKEN_STRIP)
    )


def _same_defect(a: dict, b: dict) -> bool:
    """Same file, a line within a few dozen of the original, a near-identical claim — and
    the same things named. The same defect in other words at a moved line passes all
    four; two sibling defects with template claims ("SQL built by concatenation in
    list_users()" / "… in delete_user()") share the boilerplate but name different
    things, and stay distinct however close they sit. Accepted residual: two aspects of
    ONE identifier at the same spot, worded alike, merge — the fresh row (with its own
    verdict) supersedes the carried one; a real defect is never invented, at worst one
    carried row hides behind a fresh row about the same thing. Fails closed on an empty
    claim or a missing line on either side."""
    if _norm_path(str(a.get("file") or "")) != _norm_path(str(b.get("file") or "")):
        return False
    try:
        la, lb = int(a.get("line")), int(b.get("line"))
    except (TypeError, ValueError):
        return False
    if abs(la - lb) > SAME_DEFECT_LINES:
        return False
    ra, rb = str(a.get("claim") or ""), str(b.get("claim") or "")
    ca, cb = " ".join(ra.lower().split()), " ".join(rb.lower().split())
    if not ca or not cb:
        return False
    # Tokens come from the RAW claims: camelCase is only recognisable before lower-casing
    # (review on #193, round 4 — the alternative was unreachable on lowered text).
    if identifier_tokens(ra) != identifier_tokens(rb):
        return False
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= SAME_DEFECT_RATIO


def _carry_key(finding: dict) -> tuple[str, object]:
    """The (file, line) a carried finding dedups on — so a round that DOES re-report the
    bug doesn't record it twice."""
    return (_norm_path(str(finding.get("file") or "")), finding.get("line"))


CARRIED_UNVERIFIED_NOTE = (
    "carried from a prior round — a blocker/major no verifier has confirmed (its own record says "
    "so); it holds the gate until a round verifies, fixes or refutes it"
)
CARRIED_UNCERTAIN_NOTE = (
    "carried from a prior round — graded uncertain, never confirmed; it does not gate, but a "
    "round must still account for it"
)
CARRIED_DEFERRED_NOTE = (
    "carried as debt — re-listed on code changed since it was raised, and not re-verified at this "
    "head (#232); it holds approve-on-green until a round verifies, fixes or refutes it"
)
# Why a CONFIRMED prior is still owed, in the words of the ledger's outcome (#260) — so the
# carry's note agrees with the Prior requests table instead of saying "neither fixed nor
# refuted" about a prior the report did refute.
_OWED_NOTES = {
    "open": "carried from a prior round — the panel says it is still open; it keeps gating until fixed",
    "fixed-unproven": (
        "carried from a prior round — reported fixed, but the cited line did not change since it was "
        "raised; it keeps gating until a fix shows in the delta"
    ),
    "refutation-not-honoured": (
        "carried from a prior round — reported refuted, but a verifier confirmed it on code that has not "
        "changed (#38); it keeps gating until fixed or re-verified away"
    ),
    "conflict": "carried from a prior round — the report's dispositions of it disagree; it keeps gating",
}
REPORT_LOST_NOTE = (
    "synthesized this round but dropped by the report step without a refutation (#306); recorded "
    "unverified so it carries as debt until a round verifies, fixes or refutes it"
)
_CARRY_NOTES = (
    CARRIED_NOTE,
    CARRIED_UNVERIFIED_NOTE,
    CARRIED_UNCERTAIN_NOTE,
    CARRIED_DEFERRED_NOTE,
    REPORT_LOST_NOTE,
    *_OWED_NOTES.values(),
)


def merge_carried_findings(findings: list[dict], carried: list[dict], *, deferred: bool = False) -> list[dict]:
    """Add recovered prior blocker/major findings to the RECORDED findings list, so the
    debt survives into the posted body — the store the next round recalls from (ADR 0078
    D5). Returns the list unchanged when there's nothing to carry.

    `unaccounted_priors` recovers a still-open prior blocker/major every round, but it only
    rendered a PROSE note; the machine record (the findings array) kept whatever severity
    THIS round used. A round that de-escalated a major to a minor therefore laundered it out
    of history: `panel_rounds` rebuilds each round's findings from this array, and the
    guards consult only the last substantive round — so the original major was never seen
    again (protoAgent#2283 r3: a clean PASS emitted on two live bugs, two rounds after they
    were confirmed). Injecting the carried findings makes the block durable — it re-appears
    every round until a delta-verified `fixed` or a `refuted` disposition removes it from
    `unaccounted_priors`, at which point it stops being carried and ages out.

    Deduped against findings this round already reports — the same prior by
    `rounds.same_prior` (file, plus the same claim or quote within a line window), so a
    re-anchored re-report does not sit beside its own carry (#260) — and among the carries.

    The carry keeps the verdict the prior EARNED, never more (#260): `confirmed` only when a
    verifier confirmed it and nothing in its own record says the code went unread
    (`rounds.evidence_unverified`); `uncertain` stays `uncertain` (it never gated); anything
    else is carried verdict-less with `raised_unverified`, still debt (it gated its own round
    as a verdict-less blocker/major) but re-checkable. An unproven downgrade still does not
    un-confirm a confirmed finding. `deferred` (#232 ask 5) marks re-listings carried because
    nobody re-verified them on changed code."""
    from .rounds import evidence_unverified, same_prior

    existing = [f for f in (findings or []) if isinstance(f, dict)]
    if not carried:
        return existing
    additions: list[dict] = []
    for finding in carried:
        if not isinstance(finding, dict):
            continue
        if any(same_prior(finding, f) for f in (*existing, *additions)):
            continue
        # `since` rides along so the next round can prove a fix against the head this was
        # raised at, not merely against the round that carried it (issue #131). `evidence`
        # rides along too (#218): it is the quote the next round's evidence-gone check and a
        # re-verification read, and a carry that dropped it left later rounds nothing to test.
        item = {
            k: finding.get(k) for k in ("file", "line", "severity", "claim", "evidence") if finding.get(k) is not None
        }
        if finding.get("since"):
            item["since"] = str(finding["since"])
        item.setdefault("severity", "major")
        earned = str(finding.get("verdict") or "").strip().lower()
        if earned == "uncertain":
            item["verdict"] = "uncertain"
            note = CARRIED_UNCERTAIN_NOTE
        elif earned == "confirmed" and not finding.get("raised_unverified") and not evidence_unverified(finding):
            item["verdict"] = "confirmed"
            note = _OWED_NOTES.get(str(finding.get("owed") or ""), CARRIED_NOTE)
        else:
            item["raised_unverified"] = True
            note = CARRIED_UNVERIFIED_NOTE
        if deferred:
            note = CARRIED_DEFERRED_NOTE
        item["carried"] = True
        item["note"] = _with_carried_note(finding.get("note"), note)
        additions.append(item)
    return existing + additions


def merge_lost_findings(findings: list[dict], lost: list[dict]) -> list[dict]:
    """Add synthesized findings the report step DROPPED un-refuted (#306) to the RECORDED
    findings list, so they become carried debt rather than vanishing. Returns the list
    unchanged when there is nothing to add.

    Each row is stamped `raised_unverified: True` — the existing carry contract
    (`merge_carried_findings`): a later round carries such a row verdict-less as unverified
    debt, never as a confirmed prior, until a round verifies, fixes or refutes it. The rows
    land in the RECORD only, never in this round's verdict input — the round's verdict is
    already capped by the `report_lost_findings` coverage gap, and injecting them into
    `findings` would re-decide it (a verdict-less major would FAIL a round whose loss is a
    coverage problem, not a confirmed defect). Deduped against rows the record already
    carries, so a lost row that is also a carried prior does not sit beside its own carry —
    but NOT by `rounds.same_prior` alone: its same-file:line shortcut exists for disposition
    rows that carry only an anchor, and here it collapsed two DISTINCT dropped findings on
    one line into one recorded debt row while the `report_lost_findings` gap counted both.
    Synthesized rows carry their own claims, so two rows are one finding only when the
    claims also agree (equal once normalized, `_same_defect`, or the `rounds` similar-claims
    test); a row missing its claim on either side keeps the plain anchor matching — nothing
    left to tell them apart, and one debt row beats a duplicate."""
    from .rounds import _similar_claims, same_prior

    def same_lost(a: dict, b: dict) -> bool:
        if not same_prior(a, b):
            return False
        ra, rb = str(a.get("claim") or ""), str(b.get("claim") or "")
        ca, cb = " ".join(ra.lower().split()), " ".join(rb.lower().split())
        if not ca or not cb:
            return True
        return ca == cb or _same_defect(a, b) or _similar_claims(ra, rb)

    existing = [f for f in (findings or []) if isinstance(f, dict)]
    additions: list[dict] = []
    for finding in lost or []:
        if not isinstance(finding, dict):
            continue
        if any(same_lost(finding, f) for f in (*existing, *additions)):
            continue
        item = {
            k: finding.get(k)
            for k in ("file", "line", "severity", "category", "claim", "evidence")
            if finding.get(k) is not None
        }
        item["raised_unverified"] = True
        item["note"] = _with_carried_note(finding.get("note"), REPORT_LOST_NOTE)
        additions.append(item)
    return existing + additions


def _with_carried_note(note: object, suffix: str = CARRIED_NOTE) -> str:
    """`note` with exactly ONE carry suffix. A finding carried round after round used to
    gain one more "— carried from a prior round …" per round (#218: the same note twice on
    protoAgent#3811, three times on protoContent#565)."""
    text = str(note or "").strip()
    while True:
        stripped = text
        for known in _CARRY_NOTES:
            stripped = stripped.removesuffix(known).rstrip()
        if stripped == text:
            break
        text = stripped.removesuffix("—").rstrip()
    return f"{text} — {suffix}" if text else suffix


def demote_stale_findings(findings: list[dict], ranges: dict[str, list[tuple[int, int]]]) -> tuple[list[dict], int]:
    """(findings, demoted). Strip `confirmed` authority from findings whose region the
    PR rewrote while the panel was still running (issue #82).

    The round verified against the head it pinned at dispatch; a fix pushed mid-round
    makes those findings claims about code the PR no longer has, and posting them as
    `confirmed` misleads the human reader (protoAgent#2854 r2 and #2868 r2 — one of
    them on an already-merged PR). Only findings the delta actually touches are demoted
    — a finding on untouched code is exactly as true at the new head as the old — and a
    `refuted` row is left alone (no authority left to strip). `ranges` comes from the
    pinned→current compare, same `in_delta` semantics as convergence: a file-level
    finding (no line) on a touched file counts as touched.

    Returns NEW dicts, never mutating the caller's (the `merge_carried_findings`
    contract). The demoted status lands in the recorded findings array, so the next
    round's recall re-verifies it rather than trusting it.
    """
    from .rounds import in_delta  # lazy — rounds imports this module at import time

    out: list[dict] = []
    demoted = 0
    for finding in findings or []:
        if not isinstance(finding, dict):
            out.append(finding)
            continue
        verdict = str(finding.get("verdict") or "").lower()
        if verdict == "refuted" or not in_delta(finding, ranges):
            out.append(finding)
            continue
        item = dict(finding)
        item["verdict"] = POSSIBLY_ADDRESSED
        note = str(item.get("note") or "").strip()
        item["note"] = f"{note} — {STALE_NOTE}" if note else STALE_NOTE
        out.append(item)
        demoted += 1
    return out, demoted


NOTHING_TO_VERIFY = "VERIFY_STATUS: nothing-to-verify"
VERIFY_GAP_PREFIX = "VERIFY_GAP:"

FINDER_REVIEWED = "FINDER_STATUS: reviewed"
FINDER_BLOCKED_PREFIX = "FINDER_STATUS: blocked"
_FINDER_STATUS_LINE = re.compile(r"^\s*FINDER_STATUS:\s*\S", re.MULTILINE)

# ── reading fenced blocks ─────────────────────────────────────────────────────
# A fence does NOT close at the first ``` anywhere. The old pattern (`.*?```) ended the
# block at the first triple backtick it met, including one INSIDE a JSON string: a finding
# quoting a reST-style docstring (``tests/x.py`` wrapped in a markdown code span) puts three
# backticks in a row mid-string, the block was cut there, the JSON failed to parse, and the
# stage read as "undelivered". A complete, correctly verified round was discarded and
# retried (protoPatch#13) — and because the text is deterministic, such a PR could never
# get a verdict however often it was summoned.
#
# So the close is chosen PER FENCE, by what it yields: the first ``` after the opener whose
# body is valid JSON ends the block. A ``` inside a string leaves a body that cannot parse
# and is passed over; a fence closed on the payload's own line still parses at its first
# ```, as it always did — and the two shapes can share a text, in either order (one pattern
# for the whole text, with the other as an all-or-nothing fallback, lost a block there).
# A fence holding no JSON at all closes at its first ```, as before.
_FENCE_CLOSE_TRIES = 32  # bounds the scan of a fence that never parses


def fenced_blocks(text: str, *, json_only: bool = False) -> list[str]:
    """The bodies of the fenced code blocks in `text`, in order.

    `json_only` takes ```json fences alone; otherwise an untagged ``` fence counts too.
    """
    text = text or ""
    # The separate current-run accounting payload is not a findings block.
    # Skip its closing fence too, which otherwise looks like an untagged opener.
    text = re.sub(r"(?m)^```accounting[^\n]*\n.*?^```[ \t]*(?:\n|$)", "", text, flags=re.DOTALL)
    opener_re = re.compile(r"```json\s*\n" if json_only else r"```(?:json)?\s*\n")
    out: list[str] = []
    pos = 0
    while (opener := opener_re.search(text, pos)) is not None:
        start = opener.end()
        first = close = text.find("```", start)
        if first == -1:
            break  # an unclosed fence is not a block
        for _ in range(_FENCE_CLOSE_TRIES):
            try:
                json.loads(text[start:close])
                break
            except json.JSONDecodeError:
                close = text.find("```", close + 3)
                if close == -1:
                    break
        else:
            close = -1
        if close == -1:
            close = first
        out.append(re.sub(r"\n[ \t]*\Z", "", text[start:close]))
        pos = close + 3
    return out


def finder_completed(output: str) -> bool:
    """Did this LLM finder step actually complete a real pass over the code?

    Issue #117: a finder that hits a wall partway through — every file read
    404ing, an early crash, exhausting its turn budget without a real answer —
    used to look IDENTICAL to one that looked and genuinely found nothing: both
    emit an empty findings array, and the engine's own `failed`/`degraded`
    tracking only catches a step the engine itself cut off (a timeout), not one
    that ran to a normal-looking finish on garbage input. Every finder's prompt
    now requires an explicit `FINDER_STATUS: reviewed` marker on completion, so
    its absence — an old-format reply, a crash mid-response, a truncated
    turn-limit exit — or an explicit `FINDER_STATUS: blocked` both mean the pass
    did not happen, the same way `verification_ran` reads the verify step's own
    status line rather than trusting an empty result at face value.
    """
    text = output or ""
    if FINDER_BLOCKED_PREFIX in text:
        return False
    if FINDER_REVIEWED in text:
        return True
    # A status line the recipe did not spell — `FINDER_STATUS: clean` on a full review
    # with an explicit `[]` (#186: two rounds capped WARN complete=false for a coverage gap
    # that did not exist). The marker tells a real pass from a garbage exit; a garbage exit
    # produces neither a status line nor an array, so the pair is the pass, whatever the
    # word. `blocked` above stays the one status that means "did not happen".
    return bool(_FINDER_STATUS_LINE.search(text)) and any(b.lstrip().startswith("[") for b in fenced_blocks(text))


# ── which files a lane read (#385) ─────────────────────────────────────────────
# `FINDER_STATUS: reviewed` says a lane finished; it does not say it read the whole PR.
# Each LLM finder also names the files it read in a `REVIEWED_FILES:` line, so a lane that
# skipped half of a 40-file PR can be told from one that covered it. The line is a
# coverage REPORT only — `finder_completed` never reads it, so its absence voids nothing.

REVIEWED_FILES_PREFIX = "REVIEWED_FILES:"
# Tolerates a line the model wrapped in a code span, bulleted or quoted.
_REVIEWED_FILES_LINE = re.compile(r"^[\s`*>-]*REVIEWED_FILES:(.*)$", re.MULTILINE)
_NO_FILES = frozenset({"none", "(none)", "n/a", "-"})


def _norm_reviewed_path(path: str) -> str:
    path = path.strip().strip("`'\"").strip()
    while True:
        stripped = path.removeprefix("./").removeprefix("a/").removeprefix("b/")
        if stripped == path:
            break
        path = stripped
    return path.removeprefix("/")


def parse_reviewed_files(output: str) -> set[str] | None:
    """The paths a finder's `REVIEWED_FILES:` line names, or None when it emitted no such line.

    Paths are comma-separated; whitespace and backticks around each are dropped, and a
    leading `./` or diff-style `a/` / `b/` is removed. Several lines are unioned. A line
    present but naming nothing (or `none`) is an empty set — the lane said it read
    nothing — which is distinct from None, the lane said nothing at all.
    """
    found: set[str] | None = None
    for match in _REVIEWED_FILES_LINE.finditer(output or ""):
        found = set() if found is None else found
        for token in match.group(1).split(","):
            path = _norm_reviewed_path(token)
            if path and path.lower() not in _NO_FILES:
                found.add(path)
    return found


def unreviewed_selected(selected: object, lanes: object) -> tuple[list[str], bool]:
    """The selected paths no lane reported reading, and whether that is known.

    `lanes` is each lane's `parse_reviewed_files` result (a dict of them, or any
    iterable). A file is covered when ANY lane names it — the union across lanes. Returns
    `(gaps, known)`: `gaps` is the sorted list of uncovered selected paths. When NO lane
    emitted the line (an older recipe, a model that dropped it) coverage is unknown —
    `([], False)` — rather than every file a gap, the same rule by which a missing status
    line alone never voids a lane.
    """
    values = lanes.values() if isinstance(lanes, dict) else (lanes or ())
    reported = [s for s in values if s is not None]
    if not reported:
        return [], False
    covered = {_norm_reviewed_path(str(p)) for s in reported for p in s}
    wanted = {_norm_path(str(p)) for p in (selected or ()) if str(p).strip()}
    # Both sides go through the same normaliser, so a real `a/...` path still matches.
    return sorted(p for p in wanted if p and _norm_reviewed_path(p) not in covered), True


def mentions_any(text: str, markers: str | tuple[str, ...]) -> bool:
    """Is any of `markers` in `text`? A bare string is one marker; empty markers never match."""
    options = (markers,) if isinstance(markers, str) else tuple(markers or ())
    return any(m and m in (text or "") for m in options)


def structural_relay_ok(output: str, unavailable_prefix: str | tuple[str, ...]) -> bool:
    """Did the structural finder actually relay a findings block or a proper Gap?

    Its contract (subagents.py) is narrower than the four LLM finders' — call
    `protopatch_review` once, relay verbatim — so a genuine `PROTOPATCH
    UNAVAILABLE` Gap is a CLEAN degrade (the panel proceeds on four finders, and
    `structural_unavailable` already flags it). But a reply that is neither a
    fenced findings array nor that Gap line — e.g. the relay subagent exhausting
    its turn budget mid-relay on a large findings payload — is a coverage hole
    that the exact-prefix check alone let through (issue #117): it isn't the
    UNAVAILABLE text, so it read as a normal, complete, empty-ish pass.
    """
    text = output or ""
    if mentions_any(text, unavailable_prefix):
        return True
    return bool(fenced_blocks(text, json_only=True))


# ── absent is not empty (issue #113) ───────────────────────────────────────────
# Every panel step is contracted to END with a fenced findings array — `[]` on a clean
# pass. An explicit `[]` and NO array are different facts: the first is "looked, found
# nothing", the second is "nothing reached this boundary" — a finder that died after its
# opening line, a synthesizer that ran out of turns, a report cut off before its JSON.
# `_parse_findings` reads both as `[]`, so an undelivered payload rendered as "came back
# clean" and posted PASS beneath a verify note saying the findings may have been lost
# (#113). This is replay's `looks_truncated` rule, applied at every stage boundary.

# A recipe's review lanes are its `find_*` steps — true of the core four-finder
# `code-review` recipe and of `code-review-structural` alike.
FINDER_STEP_PREFIX = "find_"


def _finding_shaped(item: object) -> bool:
    return isinstance(item, dict) and ("claim" in item or "severity" in item)


def findings_payload_present(output: str) -> bool:
    """Did this step deliver a findings array at all? An empty one counts; none does not.

    A fenced JSON array that is empty or holds at least one finding-shaped object. A
    dispositions block (`prior`/`disposition` rows) is not a findings payload, and nor is
    a stray `[404]` — a step whose only array is one of those delivered no findings.
    Fenced only, as the contract (and replay's `looks_truncated`) has it: a bare `[...]`
    in prose is too easy to hit by accident to count as delivery.
    """
    for block in fenced_blocks(output):
        body = block.strip()
        if not body.startswith("["):
            continue
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list) and (not data or any(_finding_shaped(item) for item in data)):
            return True
    return False


def _lane_delivered(output: str, timed_out: bool, unavailable_prefix: str | tuple[str, ...]) -> bool:
    """Did this lane hand the synthesizer a findings payload it stands behind? The
    engine's timeout Gap and the structural relay's UNAVAILABLE Gap both carry a synthetic
    `[]` for a pass that never happened, and a lane that declares `FINDER_STATUS: blocked`
    has said its array covers nothing — none of those is a delivery."""
    if timed_out or FINDER_BLOCKED_PREFIX in output or mentions_any(output, unavailable_prefix):
        return False
    return findings_payload_present(output)


def undelivered_stages(
    output: str, steps: dict | None, degraded: list[str] | None, unavailable_prefix: str | tuple[str, ...]
) -> list[str]:
    """The stage boundaries at which this round's findings payload never arrived, in
    pipeline order — empty when every boundary delivered (an explicit `[]` included).

    - `finders`: NO lane delivered a payload — nothing was reviewed at all. One blind or
      blocked lane among live ones is a coverage gap (WARN, below), not an absent round.
      A missing FINDER_STATUS line alone never makes a lane undelivered: an array without
      the line is still an array, and a model that drops the line must not void reviews.
    - `synthesize`: the merge step emitted no array, so the verifier had nothing to
      annotate — #113 exactly: "the findings were lost before reaching the verifier".
    - `report`: the deliverable carries no array; parsing that as `[]` posts a clean PASS.

    Any of these makes the round incomplete: the dispatcher retries it, then concludes
    with no verdict — it is never rendered as a review that "came back clean". The
    verify boundary needs no rule here: findings it failed to annotate already surface as
    unverified (`verification_ran`), and an un-annotated blocker/major already FAILs. A
    result with no `steps` (an older host) is judged on the report alone.
    """
    steps = steps or {}
    timed_out = {str(s) for s in (degraded or [])}
    stages: list[str] = []
    lanes = [str(s) for s in steps if str(s).startswith(FINDER_STEP_PREFIX)]
    if lanes and not any(_lane_delivered(str(steps.get(s) or ""), s in timed_out, unavailable_prefix) for s in lanes):
        stages.append("finders")
    if "synthesize" in steps and not findings_payload_present(str(steps.get("synthesize") or "")):
        stages.append("synthesize")
    if not findings_payload_present(output):
        stages.append("report")
    return stages


# ── why a round carried no verdict (#289 ask 3) ─────────────────────────────────
#
# `undelivered_stages`/`failed` say WHICH boundaries a round died at; this says WHY, so an
# exhausted or incomplete round is legible from the PR instead of an opaque "no verdict".
# The critical panel steps a timed-out degradation is promoted INTO a FAILED step at
# (dispatch's `panel_step_timeout`): the engine degrades such a step to empty output, so a
# critical step that is failed-and-empty reads as the timeout it was, not a bare "empty".

_CRITICAL_PANEL_STEPS = ("synthesize", "verify", "report")


def _blank(text: object) -> bool:
    return not str(text or "").strip()


def _stage_order(stage: str) -> tuple[int, str]:
    """Pipeline position, so causes read in the order the panel runs them: the finder
    lanes (the `finders` aggregate first), then synthesize, verify, report, then anything
    unrecognized last."""
    if stage == "finders":
        return (0, "")
    if stage.startswith(FINDER_STEP_PREFIX):
        return (1, stage)
    return ({"synthesize": 2, "verify": 3, "report": 4}.get(stage, 5), stage)


def _finders_cause(steps: dict, degraded: set[str]) -> str:
    """The cause for an undelivered `finders` aggregate — no lane delivered a payload. A
    timed-out (degraded) lane makes it a timeout; otherwise every lane blank is empty, and
    a lane that said something but no array is no-array."""
    lanes = [str(s) for s in steps if str(s).startswith(FINDER_STEP_PREFIX)]
    if any(s in degraded for s in lanes):
        return "timeout"
    if all(_blank(steps.get(s)) for s in lanes):
        return "empty"
    return "no-array"


def _cause_for(stage: str, text: str, failed: set[str], degraded: set[str]) -> str:
    """Classify one stage, timeout first (it outranks the empty output a promoted timeout
    leaves behind), then empty, then a delivered-but-arrayless output, then the catch-all."""
    if stage in degraded:
        return "timeout"
    if stage in _CRITICAL_PANEL_STEPS and stage in failed and _blank(text):
        return "timeout"
    if _blank(text):
        return "empty"
    if not findings_payload_present(text):
        return "no-array"
    return "failed"


def stage_causes(
    steps: dict | None,
    output: str,
    failed: list[str] | None,
    degraded: list[str] | None,
    timings: dict | None,
    *,
    unavailable_prefix: str | tuple[str, ...] = (),
) -> list[dict]:
    """Why each failed or undelivered stage carried no payload, in pipeline order.

    For every stage that `failed` OR that `undelivered_stages` reports absent, a
    `{"stage", "cause", "seconds"}` row. The cause is one of:

    - `timeout`: the stage is in `degraded`, or it is a critical panel step the dispatcher
      promoted out of a degradation (synthesize/verify/report, now failed with empty output
      — the engine degrades a timed-out critical step to empty, see dispatch);
    - `empty`: the stage output is blank or whitespace only;
    - `no-array`: the output is non-empty but delivered no findings array
      (`findings_payload_present` is false);
    - `failed`: any other failed step.

    `report` is judged on `output`; `synthesize`/`verify`/finders read `steps`. `seconds`
    is `timings[stage]` when present and None otherwise (a `{}` or missing `timings`, and
    the `finders` aggregate, which has no single timing). Pure — no I/O; the undelivered
    set lines up with `undelivered_stages` for the same input.
    """
    steps = steps or {}
    failed_set = {str(s) for s in (failed or [])}
    degraded_set = {str(s) for s in (degraded or [])}
    timings = timings if isinstance(timings, dict) else {}
    undelivered = undelivered_stages(output, steps, degraded, unavailable_prefix)

    stages = sorted({*failed_set, *undelivered}, key=_stage_order)
    rows: list[dict] = []
    for stage in stages:
        if stage == "finders":
            cause = _finders_cause(steps, degraded_set)
        elif stage == "report":
            cause = _cause_for(stage, output, failed_set, degraded_set)
        else:
            cause = _cause_for(stage, str(steps.get(stage) or ""), failed_set, degraded_set)
        rows.append({"stage": stage, "cause": cause, "seconds": timings.get(stage)})
    return rows


def _render_cause(row: dict) -> str:
    base = f"{row['stage']} {row['cause']}"
    seconds = row.get("seconds")
    if seconds is None:
        return base
    return f"{base} ({seconds:g}s)"


def format_stage_causes(per_attempt: list[list[dict]], max_chars: int = 500) -> str:
    """Render each attempt's `stage_causes` rows into one line for the PR, e.g.
    "attempt 1: synthesize no-array (212s), report empty (4s); attempt 2: …".

    Seconds are omitted when None. The whole string stays within `max_chars`, truncated
    with a trailing ellipsis when it would overflow."""
    segments: list[str] = []
    for i, attempt in enumerate(per_attempt or [], start=1):
        parts = ", ".join(_render_cause(row) for row in (attempt or []))
        segments.append(f"attempt {i}: {parts or 'none'}")
    rendered = "; ".join(segments)
    if len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 1)].rstrip() + "…"
    return rendered


# ── a lane must read the repo it is BOUND to (#279) ─────────────────────────────
#
# A review round is pinned to one server-resolved `owner/repo` (the PR's). A finder that
# reads a DIFFERENT repo — or that omits the repo on a repo-scoped call while the agent's
# default repo is not the bound one, so the call silently resolves to whatever the agent
# defaults to — reviewed the wrong codebase. On protoContent#596 (repos: [], default_repo:
# ''), every `find_conventions` github call omitted `repo`, resolved to the agent's default
# (protoAgent), came back with no findings, and counted as coverage: a clean PASS on the
# wrong tree. The lane's reply looked identical to an honest clean pass, so nothing but its
# recorded tool calls can tell the two apart — the same shape as `finder_completed`.


def _norm_repo(repo: object) -> str:
    """`owner/name` normalized for comparison — GitHub is case-insensitive, and a trailing
    slash is noise. Empty/non-string ⇒ `""` (an omitted or malformed repo)."""
    return str(repo or "").strip().rstrip("/").lower() if isinstance(repo, str) else ""


def _call_tool_name(call: dict) -> str:
    for key in ("tool", "name", "tool_name"):
        value = call.get(key)
        if value:
            return str(value)
    return ""


def _call_args(call: dict) -> dict:
    for key in ("args", "arguments", "input"):
        value = call.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _call_repo(call: dict) -> str:
    """The repo the model passed on this call, or `""` when it omitted one. A top-level
    `repo` wins; otherwise it rides inside the call's argument dict."""
    if isinstance(call.get("repo"), str):
        return call["repo"]
    value = _call_args(call).get("repo")
    return value if isinstance(value, str) else ""


def _is_repo_scoped(call: object) -> bool:
    """Does this recorded call read a repo? The host records the calls each lane made; a
    `repo` argument (even an empty one) or a `github_*` tool name marks a repo-scoped one.
    A call carrying neither is some non-repo tool and is left alone."""
    if not isinstance(call, dict):
        return False
    if "repo" in call or "repo" in _call_args(call):
        return True
    return "github" in _call_tool_name(call).lower()


def lane_repo_violation(calls: object, bound_repo: str, agent_default_repo: str = "") -> str | None:
    """Did a finder lane's repo-scoped tool calls read a repo other than the bound one?

    `calls` is the lane's recorded tool calls (each a dict carrying the tool name and the
    args the model passed; absent on a host that records none — then there is nothing to
    check). Returns a short reason NAMING the offending repo, for the coverage Gap, or None
    when every repo-scoped call targeted `bound_repo`.

    Fail-closed, two ways a call can be a violation:

      - it named a repo OTHER than the bound one — it read the wrong codebase outright; or
      - it OMITTED the repo while `agent_default_repo` is not provably the bound repo, so
        the call resolved to the agent default (a different repo, or an unknown/empty one).
        We required an explicit repo precisely so this can never silently pass.
    """
    bound = _norm_repo(bound_repo)
    if not bound:
        return None  # no bound repo to check against — never happens on a real round
    default = _norm_repo(agent_default_repo)
    for call in calls or []:
        if not _is_repo_scoped(call):
            continue
        named = _norm_repo(_call_repo(call))
        if named:
            if named != bound:
                return f"read repo `{_call_repo(call)}`, not the bound `{bound_repo}`"
        elif default != bound:
            where = f"the agent default `{agent_default_repo}`" if agent_default_repo else "the agent default"
            return f"omitted the repo on a repo-scoped call — it resolved to {where}, not the bound `{bound_repo}`"
    return None


# ── coverage gaps cap a clean PASS (issue #117) ─────────────────────────────────


# A finder that overran the model's context window (pr-reviewer-plugin#176): the provider
# refused the call, the engine recorded a failed step, and the dispatcher retried the
# whole five-finder panel — 7 of 8 panels on one PR died this way, in three different
# lanes. It is the same shape as a lane the engine timed out: ONE lane's coverage is
# missing and the other four delivered. Read as a Gap, not a failed round.
CONTEXT_OVERRUN_MARKERS = ("ContextWindowExceeded", "context_length_exceeded", "maximum context length")


def context_overrun(step_output: str) -> bool:
    """Did this failed step die on the model's context window, not on a real crash?"""
    return mentions_any(str(step_output or ""), CONTEXT_OVERRUN_MARKERS)


def overrun_lanes(failed: list[str] | None, steps: dict | None) -> list[str]:
    """The finder lanes among `failed` whose error is a context overrun — a coverage gap
    the round can carry (like a timed-out lane), not a reason to discard it."""
    steps = steps or {}
    return [
        str(s)
        for s in (failed or [])
        if str(s).startswith(FINDER_STEP_PREFIX) and context_overrun(str(steps.get(s) or ""))
    ]


def coverage_gaps(
    degraded: list[str] | None,
    incomplete_finders: list[str] | None,
    structural_gap: bool,
    structural_reason: str = "",
    verify_undelivered: bool = False,
    overran: list[str] | None = None,
    structural_partial: bool = False,
    lane_reasons: dict[str, str] | None = None,
    failed_lanes: list[str] | None = None,
    uncovered_files: list[str] | None = None,
    stage_timeouts: dict[str, str] | None = None,
) -> dict[str, str]:
    """{lane: why} for every lane that did not deliver a full pass — the signals the
    dispatcher already records (`degraded`, `incomplete_finders`, the structural lane
    unavailable or cut short, and a verify step that returned nothing on a clean round),
    as the one record the coverage cap and note read.

    `lane_reasons` overrides the generic "did not complete a real pass" wording for a named
    lane (#279): a lane marked incomplete because it read the WRONG repo gets a Gap naming
    that repo, not the blanket reason, so the coverage note says which codebase it read.

    `failed_lanes` (#357) are finder lanes that still errored after the retry while the
    other lanes delivered — carried as a coverage Gap, not an exhausted round.
    `uncovered_files` names selected files no LLM finder reported reviewing; these
    cap coverage too, but are not counted as missing lanes.

    `stage_timeouts` (#400) are lanes the dispatcher's stage watchdog cut while the other
    lanes answered; their reason names the stage, its budget and the suspected dependency,
    replacing the generic "hit its time budget" those `degraded` lanes would otherwise read."""
    lane_reasons = lane_reasons or {}
    gaps = {str(s): "hit its time budget" for s in (degraded or [])}
    for s, why in (stage_timeouts or {}).items():
        gaps[str(s)] = str(why)
    for s in overran or []:
        gaps[str(s)] = "overran the model's context window — read more than it could hold"
    for s in failed_lanes or []:
        gaps[str(s)] = "failed after the retry"
    for s in incomplete_finders or []:
        gaps.setdefault(str(s), lane_reasons.get(str(s), "did not complete a real pass"))
    if structural_gap:
        # Name which gap it was (#274): "unavailable or cut short" on a feature-cap partial read
        # as a protoPatch outage to anyone skimming the banner.
        why = "structural pass cut short" if structural_partial else "structural pass unavailable"
        # The lane's own reason, when it gave one (#140): without it the synthesizer guessed
        # a cause per round — "auth error", "provider error" — for what was one fault, and a
        # reader could not tell a wrong gateway key from an unusable model reply.
        gaps.setdefault("find_structural", f"{why}: {structural_reason}" if structural_reason else why)
    if verify_undelivered:
        gaps.setdefault("verify", "returned no findings array and no status line — the verify pass did not run")
    if uncovered_files:
        gaps["files"] = "no finder reported reviewing: " + ", ".join(f"`{p}`" for p in uncovered_files)
    return gaps


def coverage_verdict(verdict: str, gaps: dict[str, str] | None) -> str:
    """Cap a clean PASS at WARN when any lane did not deliver a full pass (#117).

    Deliberately NOT a FAIL or a withheld verdict: a lane gap says the review covered
    less, not that the code is bad — and the structural lane gaps on most large
    protoAgent reviews today (#119), so blocking on it would block nearly every merge
    there. WARN is the tier the gates already read as "non-blocking, look closer", and
    the coverage note says what to look closer at. Applied by the caller AFTER the pure
    mapping and every history rule, so `verdict_for` stays a function of findings alone
    (ADR 0078 C) and convergence can never relieve the cap back to PASS.
    """
    return WARN if verdict == PASS and gaps else verdict


def render_coverage_note(gaps: dict[str, str] | None, lanes: int = 0) -> str:
    """The code-authored coverage line. The brief is model-written and cannot see the
    lanes — on protoAgent#3494 it said the structural pass completed with no coverage
    gaps while four lanes were blind — so this line, not the brief, is the record."""
    if not gaps:
        return ""
    if "finding_accounting" in gaps:
        lanes_only = {k: v for k, v in gaps.items() if k != "finding_accounting"}
        prefix = (
            render_coverage_note(lanes_only, lanes)
            if lanes_only
            else "**Coverage incomplete — this is not a clean pass.**"
        )
        return (
            prefix
            + " Raw finding accounting has gaps; PASS is capped at WARN and promotion is held. See the accounting record below."
        )
    if "report_lost_findings" in gaps:
        # Not a lane (#306 review r1): every lane RAN; the loss sits at the report
        # boundary. Rendering it through the lane sentence below told the author a lane
        # did not complete and lane-only defects may be missed — neither is true here.
        others = {k: v for k, v in gaps.items() if k != "report_lost_findings"}
        prefix = (
            render_coverage_note(others, lanes) if others else "**Coverage incomplete — this is not a clean pass.**"
        )
        return prefix + (
            f" `report_lost_findings` ({gaps['report_lost_findings']}): every lane ran, but the "
            "report step dropped the round's synthesized findings without the verifier refuting "
            "them, so the loss is at the report boundary, not in coverage of the code. The dropped "
            "findings are recorded below as unverified carried debt; a PASS is capped at WARN and "
            "promotion is held."
        )
    if "files" in gaps:
        others = {sid: why for sid, why in gaps.items() if sid != "files"}
        prefix = (
            render_coverage_note(others, lanes) if others else "**Coverage incomplete — this is not a clean pass.**"
        )
        return prefix + f" Selected files {gaps['files']}. A PASS is capped at WARN."
    context = {sid: why for sid, why in gaps.items() if sid.startswith("context:")}
    if context:
        lanes_note = render_coverage_note({sid: why for sid, why in gaps.items() if sid not in context}, lanes)
        listed = "; ".join(f"`{sid.removeprefix('context:')}`: {why}" for sid, why in context.items())
        return (lanes_note + " " if lanes_note else "") + (
            "**Runner independence unverified — coverage incomplete.** " + listed + ". "
            "Findings stand; a PASS is capped at WARN and promotion remains held. "
            "This code-authored context record supersedes independence claims in the brief."
        )
    listed = ", ".join(f"`{sid}` ({why})" for sid, why in gaps.items())
    of = f" of {lanes}" if lanes >= len(gaps) else ""
    return (
        f"**Coverage incomplete — this is not a clean pass.** {len(gaps)}{of} review lane(s) "
        f"did not complete a full pass this round: {listed}. Findings from the lanes that ran "
        "stand, but a defect only the missing lanes would catch may be missed, so a PASS is "
        "capped at WARN. Where the brief below implies full coverage, this line supersedes "
        "it. The next push re-runs the full panel."
    )


def _selection_label(decision: object) -> str:
    from .selection import DELETED, EXCLUDED_GENERATED, LOCKFILE_NAMES, TOO_LARGE

    reason = getattr(decision, "reason", "")
    rule = getattr(decision, "rule", "")
    if reason == DELETED:
        return "deleted"
    if reason == EXCLUDED_GENERATED:
        return "generated"
    if reason == TOO_LARGE:
        return "too large"
    if rule in LOCKFILE_NAMES:
        return "lockfile"
    if rule == "*.min.js":
        return "minified"
    return f"excluded path `{rule}`" if rule else "excluded path"


def render_selection_note(decisions: list | None) -> str:
    """The code-authored coverage line for files the panel set aside (#385).

    "N file(s) excluded from review", grouped by reason in precedence order, every path
    named — each `too-large` file individually with its patch size, so a file is never
    silently dropped. Empty when every file was selected. Not a coverage gap: this note
    never feeds `coverage_gaps` / `coverage_verdict`."""
    from .selection import REASONS, SELECTED, TOO_LARGE

    skipped = [d for d in decisions or () if getattr(d, "reason", SELECTED) != SELECTED]
    if not skipped:
        return ""
    groups: dict[str, list[str]] = {}
    order = {reason: i for i, reason in enumerate(REASONS)}
    for d in sorted(skipped, key=lambda d: order.get(d.reason, len(order))):
        name = f"`{d.path}`"
        if d.reason == TOO_LARGE:
            name += f" {d.patch_size:,}-char patch"
        groups.setdefault(_selection_label(d), []).append(name)
    listed = "; ".join(f"{label} ({', '.join(names)})" for label, names in groups.items())
    noun = "file" if len(skipped) == 1 else "files"
    return f"{len(skipped)} {noun} excluded from review: {listed}."


def selection_record(decisions: list | None) -> list[dict]:
    """The hidden-record form of the selection: one `{file, reason}` row per file that
    was not selected, in input order."""
    from .selection import SELECTED

    return [{"file": d.path, "reason": d.reason} for d in decisions or () if getattr(d, "reason", SELECTED) != SELECTED]


def verify_delivered(verify_output: str) -> bool:
    """Did the verify step hand anything back? The one question `verification_ran` cannot
    ask on a clean round (#151).

    With findings, a dead verifier shows: nothing is annotated, so `verification_ran` is
    False. With none, `verification_ran` returns True before it looks at the output — so
    "the verifier had nothing to check" and "the verifier announced its intent and
    stopped" were the same state, and on protoAgent#3564 the second one posted a clean
    PASS above a report body saying the verifier's input never arrived.

    Lenient on purpose: a fenced block that OPENS an array counts even when it is not
    valid JSON (verifier notes carry stray `\'` escapes often enough that strict parsing
    would flag working rounds), and so does either status line. Measured over 112 saved
    zero-finding runs this flags 4 — three verifiers that stopped at a preamble or asked
    to be sent the findings, and one that did the work in prose but returned no array.
    """
    out = verify_output or ""
    if NOTHING_TO_VERIFY in out or VERIFY_GAP_PREFIX in out or re.search(r"VERIFY_STATUS:\s*annotated", out):
        return True
    return any(block.lstrip().startswith("[") for block in fenced_blocks(out))


def restate_findings(findings: list[dict]) -> str:
    """The synthesizer's findings as a verify re-run hands them over (#182): the same
    array, byte-for-byte in substance, preceded by an explicit count and stripped of the
    delegation banner and prose brief. A verifier that answered `nothing-to-verify` over
    the original shape is not shown that shape again."""
    n = len(findings)
    return (
        f"FINDINGS_COUNT: {n}\n"
        f"`nothing-to-verify` is wrong here: {n} finding(s) follow — annotate every one.\n\n"
        "```json\n" + json.dumps(findings, indent=2) + "\n```"
    )


def verifier_contradicts_synthesis(verify_output: str, synthesized: list[dict] | None) -> bool:
    """The verifier says it received NOTHING while the synthesizer handed it findings (#167).

    Mechanical, no judgment: `nothing-to-verify` is defined by the recipe as "the array was
    literally `[]`", so over a non-empty synthesis it is a contradiction — the verifier did
    not read its input (5 of 29 rounds with findings; deterministic enough to hit one PR
    twice). Such a round is not wrong, it is unfinished: the verify step is the one to
    re-run, not the panel.
    """
    return bool(synthesized) and NOTHING_TO_VERIFY in (verify_output or "")


def verifier_ignored_synthesis(verify_output: str, synthesized: list[dict] | None) -> bool:
    """The synthesizer handed the verifier findings and the verify output annotated NONE
    of them (#306): no `VERIFY_STATUS: annotated` line and no fenced findings array with a
    verdict-bearing row.

    `verification_ran` judges the verify step against what the REPORT kept, so a report
    that dropped every finding made a dead verifier invisible (careercoach-archetype#2:
    the verifier answered "the annotated findings list (n=7) … were not included in the
    input", the report emitted `[]`, and the round posted PASS). This judges it against
    what the verifier was HANDED instead. A superset of `verifier_contradicts_synthesis`
    (`nothing-to-verify` over real findings annotates none of them), and lenient the same
    way `verify_delivered` is: either annotation signal — the status line, or any fenced
    array row carrying a `verdict` — counts as the verifier having answered, so only a
    reply with neither (a prose refusal, an empty or verdict-less array) reads as ignored.
    """
    if not synthesized:
        return False
    out = verify_output or ""
    if re.search(r"VERIFY_STATUS:\s*annotated", out):
        return False
    for block in fenced_blocks(out):
        body = block.strip()
        if not body.startswith("["):
            continue
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list) and any(
            isinstance(row, dict) and str(row.get("verdict") or "").strip() for row in data
        ):
            return False
    return True


def verification_ran(verify_output: str, findings: list[dict] | None) -> bool:
    """Did the verify pass actually check the findings the panel is reporting?

    The distinction this exists to draw: an empty verify pass on a clean PR is the
    NORMAL result — there was nothing to check — while an empty verify pass over real
    findings means the verdict rests on claims nobody grounded. Those two looked
    identical downstream, so every clean review carried an alarming "no structural
    invariants were independently confirmed" note, which trains a reader to ignore the
    one case where it matters.

    Conservative by construction: unparseable output over real findings reads as
    unverified, because wrongly trusting an unverified PASS merges a defect behind a
    green badge, while wrongly withholding costs one human glance.
    """
    # Only what THIS round's verifier was handed. A prior the dispatcher carried forward
    # (`merge_carried_findings`) or normalized out of a re-listing never reached the verify
    # step, so it cannot be a finding the verifier missed — yet counting it read "nothing to
    # verify" over a clean round, or `annotated n=1` beside two carried rows, as a verifier
    # gap: every round that carried a prior posted `verified=false` and held at
    # `hold:unverified` for good (#220, protoContent#565). Carried debt holds the gate on
    # its own terms (`rounds.carried_debt`), not by impersonating a verifier failure. A
    # carried row WITHOUT a verdict still counts — nothing vouched for it.
    # A dispatcher carry is debt the gate holds on its own terms (`rounds.carried_debt`),
    # with or without a verdict (#260 carries an unverified prior verdict-less); only a
    # synthesizer re-listing nobody ruled on is a finding this round's verifier missed.
    findings = [
        f
        for f in findings or []
        if not (f.get("carried") and (str(f.get("verdict") or "").strip() or f.get("carried_by") != "synthesizer"))
    ]
    if not findings:
        return True  # nothing to verify is not a failure to verify
    if VERIFY_GAP_PREFIX in verify_output or NOTHING_TO_VERIFY in verify_output:
        # The verifier says it saw nothing while the panel is reporting findings.
        return False
    # EVERY finding, not merely one. A round that annotates some and silently drops the
    # rest reads as verified while carrying unchecked claims beside checked ones — which
    # is how a stale finding survived a round on protoAgent#3113, sitting verdict-less
    # next to a verified peer. Findings carried forward from a prior round are stamped
    # `verdict: confirmed` by `merge_carried_findings`, so legitimate debt does not trip
    # this; only a finding this round's verifier failed to reach does.
    unverified = [f for f in findings if not str(f.get("verdict") or "").strip()]
    if unverified:
        return False
    # And when the verifier states its own coverage, believe it over the annotations: a
    # count short of the findings it was handed is the verifier telling us it ran out.
    m = re.search(r"VERIFY_STATUS:\s*annotated\s+n=(\d+)", verify_output)
    return not (m and int(m.group(1)) < len(findings))


def render_verdict_body(
    *,
    repo: str,
    pr: int,
    head_sha: str,
    verdict: str,
    findings: list[dict],
    shadow: bool,
    recipe: str,
    brief: str = "",
    brief_found: bool = True,
    dispositions: list[dict] | None = None,
    truncated: bool = False,
    confined: list[dict] | None = None,
    notes: str = "",
    carried_lead: str = "",
    complete: bool = True,
    verified: bool = True,
    stale_note: str = "",
    diff_id: str = "",
    coverage_gaps: dict[str, str] | None = None,
    lanes: int = 0,
    reaffirmed_from: str = "",
    disposition_token: str = "",
    file_selection: list | None = None,
) -> str:
    """The comment body, ASSEMBLED — marker line (machine), header (human), the brief,
    the dispositions table, the findings table + machine-readable array, then the
    footnotes. Plus a confinement footnote when findings were excluded: the recorded
    array still shows them, so the reader needs to see why the verdict ignored them.

    Nothing here interpolates raw model output. `brief` is the one model-authored field
    and it arrives already extracted and bounded (`extract_brief`), which is what makes
    a leaked chain-of-thought unpublishable rather than merely trimmed (protoAgent#2439).
    `brief_found=False` renders that absence explicitly — a review whose brief could not
    be read says so, instead of quietly shipping less than it looks like it shipped.

    `notes` is a pre-rendered trailing section (the convergence checklist, issue #23);
    it arrives as text so this module stays free of the round machinery that builds it.

    `stale_note` is the stale-head synthesis header (issue #82) — the PR moved while
    the panel ran, or its current head could not be checked. It leads the human-readable
    body: everything below it was verified against the head the MARKER names, and the
    reader must know that before reading a single finding.

    `coverage_gaps` names the lanes that did not deliver a full pass (#117). Its note sits
    ABOVE the brief for the same reason: the brief cannot see the lanes and has claimed
    full coverage over blind ones, so the reader meets the code-authored record first.

    `carried_lead` is the pre-rendered carried-findings lead of a scoped round (#325,
    `incremental.render_carried_lead`); it arrives as text, like `notes`, so this module
    stays free of the incremental machinery. It sits above the brief with the coverage
    note: the brief cannot see the carries and has called a round with standing carried
    findings clean."""
    mode = "shadow — comment-only" if shadow else "formal"
    footnote = ""
    if confined:
        lines = "\n".join(
            f"- `{f.get('file') or '(no file)'}` ({f.get('severity') or '?'}) — {str(f.get('claim') or '')[:160]}"
            for f in confined
        )
        footnote = (
            f"\n\n---\n_{len(confined)} finding(s) excluded from the verdict by in-diff "
            f"confinement (file not among this PR's changed paths):_\n{lines}"
        )
    # `complete=false` records that a finder meant to run didn't (protoPatch down, a
    # finder timeout) — the promotion gate reads it to refuse auto-approve on a clean
    # verdict over incomplete coverage (#49). Emitted only when incomplete, so a normal
    # marker is unchanged and an older marker parses as complete by default.
    # `verified=false` records that findings existed but the verify pass annotated none
    # of them — the panel's evidence step did not actually run. Distinct from
    # `complete=false` (a FINDER didn't run): coverage was fine, the checking wasn't.
    # Both withhold auto-approve for the same reason — a clean verdict nobody checked is
    # not a clean verdict. Emitted only when true, so a normal marker is unchanged and an
    # older one parses as verified by default.
    # `diff=<id>` records the identity of the base↔head content this round reviewed
    # (issue #91). A later event whose PR diff hashes to the same id is byte-identical to
    # what this verdict already judged — even across a rebased/reworded head SHA — so it
    # reaffirms rather than re-spends the panel. A tolerated trailing attribute, so an
    # older marker (no `diff=`) simply parses as "no stored identity" and reaffirm fails
    # closed for it. Emitted only when known, so a normal marker is otherwise unchanged.
    marker = f"<!-- protoagent-qa-review head={head_sha} verdict={verdict} promoted=false"
    if not complete:
        marker += " complete=false"
    if not verified:
        marker += " verified=false"
    if diff_id:
        marker += f" diff={diff_id}"
    # `reaffirmed=<head>` marks a verdict CARRIED to this head from the round that judged
    # it (issue #135): the base↔head content is byte-identical, so no panel was spent. It
    # is a verdict for the gate and NOT a round — `panel_rounds` records the flag and the
    # round machinery (cap, convergence, request history) skips it.
    if reaffirmed_from:
        marker += f" reaffirmed={reaffirmed_from}"
    # `disp=<token>` is what this round did with the previous round's blocker/majors (#234):
    # `rounds.encode_disposition_record`, read back by `rounds.supersedes` on BOTH checks. It
    # lives in the marker — the code-written first line — so no model-authored text in the
    # body can forge it, and the findings record stays the body's one JSON block.
    if disposition_token and re.fullmatch(r"[A-Za-z0-9_-]+", disposition_token):
        marker += f" disp={disposition_token}"
    marker += " -->"
    sections = [
        f"{marker}\n## QA panel review — **{verdict}**\n_{recipe} · head `{head_sha[:12]}` · {mode}_",
    ]
    if stale_note:
        sections.append(f"> ⚠️ {stale_note}")
    if truncated:
        sections.append("> ⚠️ The report pass was cut off at its turn limit — this round's findings may be incomplete.")
    if coverage_gaps:
        sections.append(f"> ⚠️ {render_coverage_note(coverage_gaps, lanes)}")
    if selection_note := render_selection_note(file_selection):
        sections.append(selection_note)
    if carried_lead:
        sections.append(f"> ⚠️ {carried_lead}")
    if brief:
        sections.append(brief)
    elif not brief_found:
        sections.append(
            "_The panel's brief could not be read from this round's report (no delimited brief "
            "block). The findings below are unaffected._"
        )
    if dispositions:
        sections.append(f"### Prior requests\n\n{render_dispositions_table(dispositions)}")
    sections.append(render_findings_block(findings, covered=not coverage_gaps))
    if file_selection:
        record = json.dumps(selection_record(file_selection)).replace("<", r"\u003c").replace(">", r"\u003e")
        sections.append(f"<!-- protoagent-qa-selection {record} -->")
    return "\n\n".join(s for s in sections if s) + f"{footnote}{notes}"


def parse_verdict_marker(body: str) -> dict | None:
    """{'head', 'verdict', 'promoted', 'complete', 'verified', 'diff_id', 'reaffirmed', 'disp'} from
    a posted body, or None if it isn't ours. `reaffirmed` is the head a verdict was carried
    FROM by an identical-diff reaffirm (issue #135), or "" for a round the panel ran."""
    m = _MARKER_RE.search(body or "")
    if not m:
        return None
    # `complete` is a trailing attribute (absorbed by the marker's key=value tail); read
    # it out of the matched marker text. Absent ⇒ True (markers predate the attribute and
    # a plain review IS complete) — only an explicit `complete=false` withholds promotion.
    complete = "complete=false" not in m.group(0)
    verified = "verified=false" not in m.group(0)
    # `diff=<id>` is the base↔head diff identity this round reviewed (issue #91). Absent on
    # any marker written before the feature ⇒ None ⇒ the reaffirm short-circuit fails closed
    # and the normal review runs.
    diff_m = re.search(r"\bdiff=([0-9a-f]+)", m.group(0))
    reaffirmed_m = re.search(r"\breaffirmed=([0-9a-f]{7,40})", m.group(0))
    disp_m = re.search(r"\sdisp=([A-Za-z0-9_-]+)", m.group(0))
    return {
        "head": m.group("head"),
        "verdict": m.group("verdict"),
        "promoted": m.group("promoted") == "true",
        "complete": complete,
        "verified": verified,
        "diff_id": diff_m.group(1) if diff_m else None,
        # The head this verdict was carried FROM, or "" for a round the panel actually ran.
        "reaffirmed": reaffirmed_m.group(1) if reaffirmed_m else "",
        # The round's disposition record (#234), still encoded — `rounds.panel_rounds`
        # decodes it. "" when absent.
        "disp": disp_m.group(1) if disp_m else "",
    }


# The findings RECORD exactly as `render_findings_block` writes it: one collapsed
# `<details>` block under this summary. The payload is `json.dumps` output, so it holds no
# raw newline inside a string, and the record ends at the first "\n```\n</details>".
_RECORD_SUMMARY = "findings JSON (machine-readable)"
_RECORD_RE = re.compile(
    r"<details>[ \t]*\r?\n<summary>" + re.escape(_RECORD_SUMMARY) + r"</summary>[ \t]*(?:\r?\n[ \t]*)+"
    r"```json[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?\n</details>",
    re.DOTALL,
)


def extract_findings_json(body: str) -> str:
    """The findings JSON block from a posted verdict body (for `prior_findings` on a
    delta re-review). Returns the fenced block text, or '' when absent."""
    blocks = fenced_blocks(body, json_only=True)
    for block in reversed(blocks):  # the findings array is the report's FINAL block
        text = block.strip()
        if text.startswith("["):
            try:
                json.loads(text)
            except json.JSONDecodeError:
                continue
            return text
    return ""


def _json_list(text: str) -> list | None:
    """`text` parsed as a JSON array, or None when it is empty, invalid, or not an array."""
    try:
        parsed = json.loads(text) if text and text.strip() else None
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, list) else None


def read_findings_record(body: str) -> tuple[list[dict], bool]:
    """A POSTED verdict body's findings → `(findings, recorded)`.

    Reads the findings record `render_findings_block` wrote — the collapsed block under
    `_RECORD_SUMMARY` — and nothing else. `extract_findings_json` takes the LAST fenced
    array anywhere, which suits raw model output but not a posted body: claim text is
    printed AFTER the record (the confinement footnote, convergence notes, the held and
    unaccounted notes), so an array quoted inside a claim would stand in for the record.

    `recorded` is True only when the body holds exactly ONE record block and it parses to
    a JSON list of finding objects — the one shape in which an empty list means "this
    round raised nothing". Every other shape reads False (fails closed) yet still recalls
    what it can, so no history is lost:
      - no record block — a body from before the collapsed block (v0.19.0), which also
        predates `complete=false` — falls back to `extract_findings_json`, unchanged;
      - more than one — claim text printed after the record reproduced the block — is not
        trusted, and recalls only the FIRST block, the renderer's own record (nothing
        printed before the record can form one), so a quoted block adds nothing to recall;
      - one block that does not parse, or holds a non-object entry, is not recorded.
    """
    text = body or ""
    blocks = _RECORD_RE.findall(text)
    if not blocks:
        legacy = _json_list(extract_findings_json(text)) or []
        return [f for f in legacy if isinstance(f, dict)], False
    if len(blocks) == 1:
        parsed = _json_list(blocks[0])
        if parsed is None:
            return [], False
        findings = [f for f in parsed if isinstance(f, dict)]
        return findings, len(findings) == len(parsed)
    # Several blocks: the FIRST is the renderer's own record — nothing this renderer
    # prints before it can form one (`_clean_brief` strips every fence from the brief,
    # and table cells collapse newlines) — so any later block is quoted claim text.
    # Recall the first block only, and never trust the body as a record.
    first = _json_list(blocks[0]) or []
    return [f for f in first if isinstance(f, dict)], False
