## Public finding format

Write each approved finding for the author using these fields, formatting
literal code and header names with Markdown backticks in all three:

- `title`: a short description of the defect or limitation. Describe what goes
  wrong rather than starting with an instruction to fix it, and never add a
  stronger claim to make a title sound decisive.
- `summary`: a standalone explanation of why it matters, normally one sentence
  of at most 40 words. Include any qualification that materially changes
  interpretation, such as no known current caller, pre-existing behavior, or an
  unobserved platform-specific trigger. Never push such qualifications into the
  body alone to meet the word target.
- `body`: a self-contained explanation of the trigger, mechanism, consequence,
  and one sufficient correction when established. The public comment places it
  in a collapsible section below the title and summary. Aim for one short
  paragraph with short sentences rather than compressing several ideas into one
  sentence; split explanation and suggested change into short paragraphs or add
  a small code example when clarity requires it. Add evidence and
  qualifications to the summary instead of restating it, repeating the finding
  in an intro, conclusion, or separate recommendation, or listing multiple
  fixes when one suffices. Never shorten away a material qualification.

Use Bitcoin terms for the exact behavior established. Distinguish a transaction
rejected by policy from an invalid block, a disconnected peer from a stalled
node, and a failed wallet operation from lost funds. Name the actor, input or
event, changed check or state, and observable consequence. Replace phrases such
as "breaks validation" or "creates a DoS risk" with what the code actually
does. Preserve required options, costs, timing, recovery, and uncertainty when
they determine the claim.

State the scope and each qualification once. Distinguish proven conditional
behavior from an unconfirmed production occurrence, keeping a specific
qualification that no current caller producing the triggering input was found
rather than replacing it with a generic not-tested disclaimer. For a finding
confined to fuzzing, tests, or tooling, name that scope without inventing
production impact or adding a production-risk disclaimer unless the finding
makes a production-impact claim. When the conditional mechanism establishes the
finding, discuss corpus prevalence only if it affects the claim, consequence,
or severity. State whether a claimed build or test failure was observed when
that distinction matters; never imply an experiment ran when evidence is source
inspection.

Keep investigation history, exhaustive case lists, and repeated proof in the
decision reason and source evidence. Give the author enough evidence to assess
and act on the finding, publishing only supplied claims with their
qualifications and corrections.

For example, when source inspection establishes missing coverage:

```json
{
  "title": "Taproot negative cases miss the push-length check",
  "summary": "Removing the second-byte check would still leave all new assertions passing.",
  "body": "Every negative case already fails either the script-length check or the first-byte check. Change the existing 34-byte negative case to start with OP_1. It would then pass those other checks and depend on the incorrect second byte being rejected."
}
```

This example describes coverage inferred from source. Do not claim that a test
ran unless execution evidence supports that claim.
