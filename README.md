# pr-reviewer-plugin

A **protoAgent plugin** that reviews pull requests the way a careful second engineer would,
and can hold the merge button until it is satisfied. It is the deterministic half of
protoAgent's PR-review QA tier ([ADR 0078](https://github.com/protoLabsAI/protoAgent/blob/main/docs/adr/0078-fleet-pr-review-qa-tier.md),
findings contract [ADR 0077](https://github.com/protoLabsAI/protoAgent/blob/main/docs/adr/0077-adversarial-code-review-workflow.md)).

A GitHub App delivers PR events to this plugin. For each one it runs a **five-finder
review panel** (four LLM finders plus a non-LLM structural engine, [protoPatch](https://github.com/protoLabsAI/protoPatch)),
dedups and ranks the findings, **independently verifies** each one, checks the claims
against the actual code, and posts a verdict: `PASS`, `WARN` or `FAIL`. With approve-on-green
enabled, it approves when everything is green. Arming squash auto-merge is opt-in: the PR must
target `main` and either its repo is in `auto_merge_repos` or it carries the `auto_merge_label`
label (default `auto-merge`).

## What you get

- **A panel, not a prompt.** Four parallel LLM finders and a structural pass feed one
  dedup → verify → report pipeline. See [overview](docs/overview.md).
- **Findings that are checked, not trusted.** Quoted code must exist, "no test" claims are
  grepped, lint-rule claims are re-run, out-of-diff findings are dropped.
  See [verdicts and precision guards](docs/verdicts.md).
- **A review loop with an exit.** Prior requests are remembered and low-severity churn
  converges to a pass. See [verdicts](docs/verdicts.md#convergence).
- **Enforceable checks.** `QA panel` and `protoReview` check runs a ruleset can require, so
  an unreviewed merge shows up as red. See [checks](docs/checks.md).
- **Approve-on-green.** A complete, verified, current PASS with green CI and no open threads
  is approved. Squash auto-merge is opt-in, only for `main`-targeting PRs whose repo is in
  `auto_merge_repos` or which carry the `auto_merge_label` label (default `auto-merge`).
  See [promotion](docs/promotion.md).
- **Comment commands.** `@vera review`, `pause`, `resume`, `help`. See [usage](docs/usage.md).
- **Shadow mode by default.** It ships disabled, and when enabled it only comments until you
  say otherwise.

> **Undrafting a PR hands it to the panel.** On a watched repo, a current, complete PASS
> approves it once the promotion guards pass. Squash auto-merge is opt-in: it is armed only
> for `main`-targeting PRs whose repo is in `auto_merge_repos` or which carry the
> `auto_merge_label` label (default `auto-merge`).
> Keep a PR in draft until it is ready to land. Draft PRs are skipped and can never promote.
> The full contract, including every guard a PASS must clear, is in [promotion](docs/promotion.md).

## Quick start

You need protoAgent 0.186.0 or newer with a working model, `git`, an authenticated `gh`, and
Node.js 22 or newer for the structural engine.

**1. Install.** Run these from your protoAgent checkout. The `github` plugin is not built into
protoAgent, so install it too.

```bash
python -m server plugin install https://github.com/protoLabsAI/github-plugin
python -m server plugin install https://github.com/protoLabsAI/pr-reviewer-plugin --ref main
npm i -g @protolabsai/protopatch     # the structural engine (clawpatch)
```

**2. Create a GitHub App** and point its webhook at your agent. The permissions and events are
listed in [install](docs/install.md#create-the-github-app).

**3. Enable three plugins.** Installing does not enable them. **Workflows** ships with
protoAgent but is off by default, and no review runs without it.

```yaml
# config/langgraph-config.yaml
plugins:
  enabled: [workflows, github, pr-reviewer]

pr_reviewer:
  repos: [my-org/my-repo]     # empty = every repo the App installation covers
  shadow_mode: true           # verdicts post as comments only; flip to false to formally block
  viewer_login: "my-reviewer[bot]"
```

**4. Add the secrets.** In **Settings → Plugins → PR reviewer**, set the webhook secret, the
App ID and the App private key.

**5. Get a first review.** Open a pull request that is not a draft, on a watched repo. A review
posts when the panel finishes. The full [smoke test](docs/install.md#smoke-test) has more checks.

## Documentation

Everything lives in [`docs/`](docs/README.md):

| Start here | |
|---|---|
| [install](docs/install.md) | Requirements, the GitHub App, webhook, enabling, smoke test |
| [overview](docs/overview.md) | How a review happens, end to end |
| [usage](docs/usage.md) | Comment commands, disputing a FAIL, the sweep |
| [configuration](docs/configuration.md) | Every config key, default, env fallback |
| [tools](docs/tools.md) · [api](docs/api.md) | Agent tools and HTTP routes |

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check . && pytest -q
```

The suite is host-free: it stubs `graph.*` and never shells out. Conventions for agents and
contributors are in [PROTO.md](PROTO.md); layout and release notes in
[development](docs/development.md).

_Reviewed by its own machinery. See ADR 0078._
