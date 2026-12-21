Execution context: unattended pre-push review, started by local_review.py.
Nobody is watching; do not ask questions. Read-only: do not edit files, do not
commit, do not run builds or tests, and do not post anywhere.

Target: commit {{SHORT}} ({{COMMIT}}), which its author is about to push for
review. Review it the way a careful senior reviewer would, so the author can
fix everything before anyone else reads it.

The stack this commit belongs to, oldest first (merge base {{BASE}}):

```
{{STACK}}
```

If you can run commands, read file context with
`git show {{COMMIT}}:<path>` and the parent with `git show {{COMMIT}}~1:<path>`.
If you cannot, review from the message and diff below and say so in the
report.

## Commit message

```
{{MESSAGE}}
```

## Diff

```diff
{{DIFF}}
```

## Review passes

Each pass records findings as: location (`file:line` at {{SHORT}}), severity
(High / Medium / Low), how it could happen (trigger, mechanism, failure), the
fix, and the pass that found it.

A. **Correctness.** Does the code do what the message says, for every caller?
   Is behavior outside the stated scope preserved? Bugs and edge cases (empty
   input, zero, missing data, boundaries on both sides). Dead code, dead
   fields, dead parameters. Does a test fail when each new check is removed?
B. **Senior reviewer lens.** Every numbered check under "Senior reviewer
   lens" in the lenses below.
C. **Independent reviewer lens.** Every numbered check under "Independent
   reviewer lens" in the lenses below.
D. **Lenses.** The lenses below (the common ones and the ones for the
   languages in the diff), plus any contributor or style rules the repository
   itself carries (AGENTS.md, CONTRIBUTING, linter configuration). A violation on an added or edited
   line counts even when older lines of the file do the same. A rule a lens
   or the repository states, broken on such a line, is Medium, so it blocks
   the push like a defect; a point the lens words as a preference ("prefer",
   "consider") and style no rule states are Low.
E. **Truth.** Every comment the diff adds and every sentence of the message
   is true of the code at {{SHORT}} and at this position in the stack. A
   sentence about a later commit's behavior, or about something not merged
   yet, says so.
F. **Independent verifier.** The claims below came from a separate reviewer
   that saw only the message and the diff. Fact-check each one at the line it
   cites and keep only the ones you confirm.
G. **Recurring findings.** Every item of the checklist below.
H. **Risk.** Rate the change Low / Mid / High risk in one sentence.

## Verify and merge

Drop any finding you cannot confirm at the cited line. Merge duplicates across
passes and keep every pass name. When a finding is one case of a kind (a
check no test fails without, a stale count, a docstring missing what it
raises), search the whole commit for every other case of that kind and list
them all in that one finding, so the next review does not find the rest one
at a time. Leave out cases still validly declined. In a local-delta review,
list the cases on unchanged lines that would not ship wrong behavior
together as one Low finding instead. Order High, then Medium, then Low. A
suggested fix is a claim too: carry every condition your evidence states into
the suggested wording.

## Report

Print the report in your final message between a line
`<<<LOCAL_REVIEW_REPORT` and a line `LOCAL_REVIEW_REPORT>>>`. It contains: the
commit, the risk, whether you could read files beyond the diff, then every
finding under a heading `### H1 — ...`, `### M1 — ...` or `### L1 — ...`
(numbered per severity), each with its location, how it could happen, the fix
and the passes that found it. With no findings, list what each pass checked.

## Independent verifier's claims

{{CLAIMS}}

## Previous review of this commit

{{PREVIOUS}}

When a previous review is shown above, it reviewed an earlier version of this
commit (same subject), or this version in a local-delta pass that FULL=1 now
repeats whole. Converge with it:
for each of its High and Medium findings, say in your report whether it is
fixed at {{SHORT}}. Copy each entry it lists under `## Declined` into your
report's `## Declined` section with its reason, and do not raise it again,
unless the decline's reason is false at {{SHORT}}. In a local-delta review,
raise a new High or Medium finding only on lines changed since that review,
or for a defect it missed that would ship wrong behavior; report anything
else as Low. In a full review, review every line at its real severity, but
do not ask to undo what the previous review asked for and the author did:
if you disagree with it, say so as a Low finding that names both. If the
previous review is about a different change, ignore it.

## Changes since the previous review ({{MODE}})

```diff
{{DELTA}}
```

In a local-delta review, the diff above is what changed since the version
the previous review read: review those lines closely, and the rest of the
commit only for what the change could break.

## Lenses

{{LENSES}}

## Recurring findings checklist

{{CHECKS}}
