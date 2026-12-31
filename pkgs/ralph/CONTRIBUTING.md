# Contributing to Ralph

Start with the [agent flow](agents/README.md) for a short explanation of selection
and verification. Each agent has a `config.toml` that names its Markdown prompt.
Start with the agent you want to change. You do not need to edit the review runner to tune a
prompt, model, reasoning effort or tool limit.

| Change | File |
| --- | --- |
| General first-pass review | [independent/prompt.md](agents/independent/prompt.md) |
| Instructions shared by discovery agents | [shared/discovery.md](agents/shared/discovery.md) |
| What counts as a limitation for the challenger, verifier and judge | [shared/limitations.md](agents/shared/limitations.md) |
| Tool-call batching and limits for every agent with tools | [shared/tool-use.md](agents/shared/tool-use.md) |
| A specialist's review | `<agent>/prompt.md`, such as [design/prompt.md](agents/design/prompt.md) |
| Attempt to refute candidate findings | [challenger/prompt.md](agents/challenger/prompt.md) |
| Assess which claims source supports | [verifier/prompt.md](agents/verifier/prompt.md) |
| Public finding structure and writing guidance | [shared/finding-format.md](agents/shared/finding-format.md) |
| Decide publication and final wording | [judge/prompt.md](agents/judge/prompt.md) |
| Comment headings, order and finding layout | [final_comment](final_comment/README.md) |
| An agent's model, reasoning or limits | `<agent>/config.toml` |

From the repository root, check your changes with Python 3.11 or later:

```sh
python3 pkgs/ralph/review.py check-agents
PYTHONPATH=pkgs/ralph python3 -m unittest discover -s pkgs/ralph/tests -p 'test_*.py'
```

These commands need no credentials and make no model requests. The first checks
both profiles, every prompt and the comment templates. The tests check the
review workflow; they do not measure whether a new prompt produces better
reviews. In your PR, explain what behavior you want to improve and give an
example when you have one. Prompt wording does not need a matching text assertion.

PRs run these checks and save rendered comment previews automatically. A
maintainer can also approve a [live BASE/HEAD comparison](CI.md) on a Bitcoin PR
to see how a prompt, model or tool-limit change affects a real review.

## Settings

The root of `config.toml` defines the default settings. A `[profiles.high]`
table overrides individual settings when the high profile is selected. Omit
that table when both profiles use the same settings. For example:

```toml
prompt = "prompt.md"
tool_set = "focused"
model = "gpt-6-luna"
reasoning_effort = "low"
max_output_tokens = 4000
max_tool_calls = { routine = 12, standard = 24, sensitive = 48 }

[profiles.high]
model = "gpt-6.2-sol"
reasoning_effort = "high"
max_output_tokens = 16000
```

The existing files also spell out discussion, history and web-search allowances
and request timeouts. `max_tool_calls` must name all three review tiers. Profile
overrides replace a whole setting, including that table. Output tokens are per
response; timeouts are in seconds. When a provider refuses a stage and `agy` is
configured, Ralph asks `agy` to rephrase the stage prompt and retries once on
the same model. The web-search allowance is advisory because
the provider may return more searches than requested.

The supported tool sets are:

| Tool set | Access requested |
| --- | --- |
| `none` | No tools, used by the feedback mapper |
| `focused` | Find paths, read files and diffs, search current code |
| `full` | Code, comparison-base history and other discussion lookup |
| `base` | Find, read and search files at the comparison base |
| `research` | Full tools plus current discussion and hosted web search |

The runtime still applies evidence availability, operator web permission and
stage restrictions. Blind alternatives can only inspect the comparison base.
Source tools read immutable repository snapshots. Only `write_verifier` receives
experiment commands for an isolated disposable copy. A new tool implementation
or a new pipeline stage requires Python changes. Model IDs must be nonempty;
model availability and supported parameters are checked by the provider.

Consensus-domain routing and conservative fallback automatically select high
settings for the remaining review. High strengthens tests and escalates
adversarial passes to the `ultra` tier. Per-run `engineConfig.stages` overrides
apply after agent settings, including automatic promotion.
Resolved prompts, both profile settings and comment templates are saved with
each review.
Frozen evaluations keep those saved values until explicitly given new settings.

## Shared prompts and special cases

- [shared/finding-format.md](agents/shared/finding-format.md) is automatically
  appended to the judge prompt when loading an agent directory. Saved reviews
  retain the loaded text for replay.
- [shared/limitations.md](agents/shared/limitations.md) is automatically appended
  to the challenger, verifier and judge prompts. A recorded limitation makes an
  empty review inconclusive.
- [shared/tool-use.md](agents/shared/tool-use.md) is automatically appended to
  [shared/discovery.md](agents/shared/discovery.md) (`common`, for discovery
  stages) and to every other stage with tools (`router`, `historical_context`,
  `archaeologist`, `alternatives`, `challenger`, `verifier`, `reconciliation`,
  `concept_verifier`, `write_verifier`, `judge`).
- All adversarial passes (`passes = 3`) share
  [adversarial/prompt.md](agents/adversarial/prompt.md) across distinct
  providers. Domain instructions live in [adversarial/domains](agents/adversarial/domains).
- [shared/backport.md](agents/shared/backport.md) supplements stages reviewing backports.
- [reconciliation/prompt.md](agents/reconciliation/prompt.md) covers earlier findings.
- [feedback](agents/feedback) maps earlier findings to author replies before verification.
- [challenger](agents/challenger) returns attempted refutations of supplied
  candidates. It cannot add or suppress findings. Every original candidate and
  its challenge evidence go to the verifier.
- `tests_followup` reuses the tests prompt and resolved settings once when
  required coverage remains omitted or deferred. It has no agent directory.
- [judge](agents/judge) makes publication decisions and writes final wording
  after source verification and optional Major reproduction. It cannot change
  supplied metadata or publish without exact source evidence.
- The service's later addressed-finding checks remain in the companion package's
  [follow-up prompt](../ralph-service/audits/addressed_findings.md).

To try a complete copied agent directory, pass `--agents-dir DIR` to
`check-agents` or `review`. The service uses `services.ralph.agentsDir` or
`engineConfig.agents_dir`. Supply every configured
agent, including specialists, challenger, write-verifier and judge.
`check-agents` validates the tree before a review. Frozen evaluations retain
their captured configuration; recapture when a schema change makes that
configuration incompatible.

For per-run overrides without copying the agent tree, see
[profiles and overrides](docs/usage.md#profiles-and-overrides).

## Tier-based model router and provider balance

All capability tiers, provider base weights, and quota-throttling thresholds
live in one central file: [agents/tiers.toml](agents/tiers.toml).

- **5 capability tiers** (`low`, `medium`, `high`, `xhigh`, `ultra`)
  each map up to one `(model, reasoning_effort, max_output_tokens)` entry per
  provider (`openai`, `gemini`, `claude`), using `medium`..`xhigh` thinking
  effort everywhere. Claude is omitted below `high`.
- **Stage configs** (`agents/<role>/config.toml`) specify a `tier` (plus
  optional `passes = N`, `allowed_providers`, and `distinct_from` cross-family
  constraints) instead of hardcoding vendor model IDs or separate `*_agy` /
  `*_claude` runner blocks. Setting `passes = N` runs `N` parallel passes
  (`role`, `role_2`, ..., `role_N`) automatically choosing distinct providers
  without replacement (e.g. `adversarial` `passes = 3`, `design` `passes = 2`,
  `alternatives` `passes = 2`). Explicit `model = "..."` overrides remain
  supported for pinned stages and `engineConfig.stages`.
- **Backend dispatch** (`ralph/dispatch.py`) handles OpenAI Responses, Claude
  Messages, and Antigravity CLI (`agy`) in one place for both tool-using and
  no-tool (`audit`) stages. Stages declare `agy_compatible` in `ralph/stages.py`
  so HTTP-only stages (citation tools, git commits, experiments) never route to
  `agy`.
- **Weighted randomization & quota load-balancing:** live review jobs pass a
  per-attempt `routing_seed` and the latest `${stateDir}/stats/subscriptions.json`
  snapshot (written every 5 minutes by `ralph-stats`). Providers start at their
  configured `base_weight` (**OpenAI 50 / Gemini 40 / Claude 10**) and ramp
  linearly from `1.0` to `0.0` as `max(5-hour, weekly)` utilization climbs from
  **65% to 95%** (or drop to `0` immediately on login/status failure). Offline
  `engine.load()` and `ci_compare` omit `routing_seed` and stay deterministic.

Keep three rules in mind when tuning [agents/tiers.toml](agents/tiers.toml) or
stage configs:

1. **Upgrade models in one place:** edit [agents/tiers.toml](agents/tiers.toml)
   when a new model drops; `python3 pkgs/ralph/review.py check-agents` validates
   nominal resolution, `agy`-disabled resolution, and every single-provider
   outage scenario.
2. **Preserve cross-family constraints:** keep `passes > 1` on multi-pass roles
   (`adversarial` `passes = 3`, `design` `passes = 2`, `alternatives` `passes = 2`)
   and `distinct_from` on `archaeologist` (`distinct_from = ["historical_context"]`)
   and `judge` (`distinct_from = ["verifier"]`).
3. **Check live utilization before changing base weights:** inspect
   `/stats/usage/` and `/stats/tokens/` on the deployment before adjusting
   `[providers.*]` weights or `[policy]` thresholds.
