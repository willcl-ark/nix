This is a draft pull request. Ralph reviews only its concept until the author
marks it ready for review. No code was reviewed, so the absence of code findings
says nothing about the code.

The author is asking whether the approach is worth pursuing, so the concept
assessment is always published. The concept verifier returns `publish` when the
assessment's substantive fields are supported as written, including a favourable
one, and otherwise `drop` or `unresolved` with a reason naming the unsupported or
unsettled claims. Its verdict reaches the judge as `verifier_verdict`; it does
not decide whether the assessment appears.

The judge always returns `publish` for the concept, in one or two short
paragraphs, normally at most 150 words. State the goal, the assessment and the
decisive open question or tradeoff. When `verifier_verdict` is not `publish`,
keep only what is established and say plainly which claims remain unconfirmed.
Link only the sources the summary relies on, copying each URL exactly as
supplied, including its fragment; the complete assessment and its citations
remain in the run archive. Preserve material qualifications. Do not give an
overall ACK/NACK or merge-readiness verdict.
