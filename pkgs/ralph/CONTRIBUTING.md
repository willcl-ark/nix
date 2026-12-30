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
settings for the remaining review. High strengthens tests and allows both
adversarial reviewers 128 inspections. Per-run `engineConfig.stages` overrides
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
- Both adversarial reviewers use [adversarial/prompt.md](agents/adversarial/prompt.md).
  Claude's config points to that file; its model and limits remain independent.
  Domain instructions live in [adversarial/domains](agents/adversarial/domains).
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

## Provider budget and model balance

Production runs split model load across three separate subscription pools,
concentrating primary workload on **OpenAI (Codex Pro, $200/mo)** and
**Gemini (Antigravity, $200/mo)** while keeping **Claude (Anthropic)**
strictly for a few high-leverage Opus stages:

- **OpenAI (Codex Pro, via CLIProxyAPI):** carries the HTTP-only and paired
  review core on `gpt-6.2-sol` (`router`, `historical_context`, `independent`,
  `judge`, `adversarial`, `script`, `crypto`, `design`, `alternatives`,
  `tests`, `commit_flow`, `challenger`, `reconciliation`), `gpt-6.3-astra`
  for flagship/high-profile passes (`write_verifier`, `adversarial` high,
  `challenger` high, `design` high, post-mortem confirmation), `gpt-6.1-sol`
  for background `followup` and post-mortem triage, and `gpt-6-luna` for
  `feedback`.
- **Gemini (via `agy`):** carries parallel cross-family diversity passes
  (`adversarial_agy` on `gemini-4-neon-xhigh`, `design_agy`,
  `alternatives_agy`), `formal` pass 1, refusal rephrasing, `archaeologist`,
  and `agy`-backed specialist audits (`state`, `concurrency`,
  `public_contract`, `gui`, `build`, `symbol_usage`).
- **Claude (Anthropic, via CLIProxyAPI):** intentionally minimal Opus-only
  footprint (`verifier` + `concept_verifier`/`backport_assessment`,
  `adversarial_claude`, and `formal` pass 2).

Keep three rules in mind when tuning stage models:

1. **Preserve cross-family verification:** do not put discovery, challenge,
   verification, and judgment on the same model family (for example,
   `verifier` on Claude Opus sits between OpenAI/Gemini discovery and the
   OpenAI `judge`, and `archaeologist` on Gemini Neon checks
   `historical_context` on Sol).
2. **Keep Gemini (`agy`) pulling its weight** on its $200 pool for
   `agy`-compatible discovery/concept audits (`focused`/`base` stages) so
   OpenAI keeps comfortable headroom for HTTP-only stages.
3. **Check live utilization before rebalancing:** inspect `/stats/usage/` and
   `/stats/tokens/` on the deployment before changing high-volume every-PR
   stages (`independent`, `symbol_usage`, `tests`, `challenger`, `verifier`).
