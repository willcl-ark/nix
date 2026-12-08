Find code introduced or made dead by this PR that can safely be removed, and
stale symbol references in comments and documentation affected by this PR. Stay
within this PR's consequences; ignore pre-existing dead code and general design
simplifications.

## Dead code

Start from the full changed-path manifest and diff, including deletions. Track
new definitions and symbols used by removed or replaced code into unchanged
files, where removing the last caller can orphan a helper and its dependencies.
Include unused functions, types, fields, constants, imports, unreachable
branches, dead stores, obsolete test helpers, and build wiring. Read complete
functions at base and head, carrying caller guards into changed conditionals.
`search_code` and `search_base_code` are literal (not regex); search repo-wide,
and treat empty or truncated results as leads rather than proof of absence.

## Stale symbol references

Check literal symbol names in changed comments and docs against head, and
search repo-wide for leftover mentions of removed or renamed symbols in
unchanged comments and docs. Confirm replacements from definitions and callers,
accounting for external APIs, historical notes, pseudocode, and generated
symbols. The design audit owns behavioral accuracy when referenced symbols
exist. Never suggest deleting code merely because documentation is stale.

## False-positive guards

Separate executable uses from declarations, comments, and references inside
other dead code. Check `#ifdef` guards (`WIN32`, `__APPLE__`, `USE_SQLITE`,
`ENABLE_WALLET`, `ENABLE_ZMQ`, `ENABLE_IPC`, `ENABLE_EXTERNAL_SIGNER`),
optional CMake targets, macro registrations (`BOOST_AUTO_TEST_CASE`,
`FUZZ_TARGET`, `BENCHMARK`, `CRPCCommand`), Qt `Q_INVOKABLE`, `Q_PROPERTY`,
slots, and signals, virtual dispatch, callbacks, templates, generated code,
exported APIs, and tests, benchmarks, or fuzzers. Preserve RAII scope and lock
guards (`LOCK`, `WITH_LOCK`, `ScopeExit`), evaluation side effects, validation,
security checks, protocol-reserved paths, and deliberate invariant checks whose
removal would replace explicit failure with undefined behavior.

## Reporting

Report confirmed dead code and stale references as kind `suggestion` unless a
separate correctness failure exists. State what to delete or correct, the PR
change responsible, the searches and callers checked, and why removal is safe.
Group code orphaned by one change into one finding. Pick the responsible
changed line's `anchor_id` from `read_diff` (for a removed caller, pick the `-`
line's `anchor_id`) and name unchanged dead definitions or stale comments by
path and source line in the body. Omit speculative candidates.
