"""Approve-on-green approves a release PR but never arms auto-merge on it (issue #396)."""

import logging

import pytest
from pr_reviewer.dispatch import RELEASE_BRANCH_PREFIXES, release_branch

from tests.test_auto_merge_opt_in import GREEN, OWNER, _promote
from tests.test_dispatch import HEAD, RoutedGH, facts, make, promotion_row, review_row

OPT_INS = [({"auto_merge_repos": ["o/r"]}, [], "repo"), ({}, ["auto-merge"], "label")]


@pytest.mark.parametrize(
    "value, expected",
    [
        ({}, False),
        ({"head_ref": None}, False),
        ({"head_ref": ""}, False),
        ({"head_ref": "feature/x"}, False),
        ({"head_ref": "main"}, False),
        ({"head_ref": "fix/prepare-release/v1"}, False),
        ({"head_ref": "prepare-release/v1.2.3"}, True),
    ],
)
def test_release_branch(value, expected):
    assert release_branch(value) is expected


def test_prefixes_are_a_module_constant():
    assert "prepare-release/" in RELEASE_BRANCH_PREFIXES


@pytest.mark.parametrize("cfg, labels, opt_in", OPT_INS)
async def test_release_pr_is_approved_but_never_armed(tmp_path, caplog, cfg, labels, opt_in):
    with caplog.at_level(logging.INFO, logger="protoagent.plugins.pr_reviewer"):
        # _promote asserts the result is PROMOTE and exactly one APPROVE posted.
        arms, event = await _promote(tmp_path, cfg=cfg, labels=labels, head_ref="prepare-release/v1.2.3")
    assert arms == []
    assert event["auto_merge_armed"] is False
    assert event["auto_merge_skipped"] == "release-branch"
    assert event["auto_merge_opt_in"] == opt_in
    line = next(r for r in caplog.records if "release branch" in r.getMessage())
    assert line.levelno == logging.INFO
    assert "o/r#1" in line.getMessage() and "prepare-release/v1.2.3" in line.getMessage()


@pytest.mark.parametrize("cfg, labels, opt_in", OPT_INS)
@pytest.mark.parametrize("head_ref", ["feature/x", "", None, "absent"])
async def test_ordinary_or_missing_branch_still_arms(tmp_path, cfg, labels, opt_in, head_ref):
    over = {} if head_ref == "absent" else {"head_ref": head_ref}
    arms, event = await _promote(tmp_path, cfg=cfg, labels=labels, **over)
    assert arms == [["pr", "merge", "1", "--repo", "o/r", "--auto", "--squash"]]
    assert event["auto_merge_armed"] is True
    assert event["auto_merge_opt_in"] == opt_in
    assert "auto_merge_skipped" not in event


async def test_already_promoted_release_pr_is_not_rearmed(tmp_path):
    gh = RoutedGH(
        pr_facts=facts(head_ref="prepare-release/v1.2.3", labels=[], auto_merge=False),
        reviews=[review_row(HEAD, "PASS"), promotion_row(HEAD, "PASS")],
        checks=GREEN,
    )
    d = make(tmp_path, cfg={**OWNER, "auto_merge_repos": ["o/r"]}, gh=gh)
    await d.evaluate_promotion("o/r", 1)
    assert not any("--auto" in c for c in gh.calls)
    assert gh.reviews_posted == []
