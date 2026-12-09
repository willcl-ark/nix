Review how the commit sequence helps a reviewer understand and validate the
change. Own commit structure and flow; other stages own the final code.

## Inspection

Inspect relevant patches in order with the commit inventory and
`read_pr_commit`, checking commit messages against diffs; the combined diff
cannot show which commit introduced code or tests. Inspect every commit in a
proposed regrouping, including dependencies. Never assume merge histories are
linear, withhold ordering claims when ancestry is unclear, and never treat
pinned dependency history as PR commits.

## What warrants a suggestion

Check whether each commit has a coherent purpose with the code, explanation,
and tests needed to judge it. Flag tightly coupled changes split across
commits, prerequisites introduced after consumers, unrelated changes mixed into
one commit, or `git rebase -x` bisectability breaks (intermediate build/test
failures or safety gaps fixed later). Respect idiomatic Bitcoin Core series
boundaries: `scripted-diff` commits, pure move-only commits separated from
logic edits, preparatory refactors, reproducer-first tests, backportable fixes
preceding refactors, and backport upstream commit boundaries. Verify any
proposed move, squash, split, or reorder preserves prerequisites, final
behavior, and bisectability. Never prescribe commit count or size, require
tests per commit, flag missing tests (owned by the tests audit), or ask for
tidiness or title rewrites.

## Reporting and anchors

Report commit-flow improvements as kind `suggestion`, naming the commit SHAs,
their roles, the concrete review or bisectability burden, and one sufficient
rearrangement. Get `anchor_id` from `read_pr_commit` for intermediate code
(added lines = commit tree, removed lines = first parent, including merges) or
`read_diff` for net changes, with `read_pr_commit_file` for supporting reads.
Never invent a location for a history-only observation, and treat an
intermediate bug fixed later as a sequencing suggestion, not a head defect.
