# Instructions for coding agents

The review kit lives in `review-kit/` in this repository; every path below
is relative to the repository root.

## Before writing code

1. Read `review-kit/lenses/common/pattern_scan.md` and post the
   pattern-scan note it asks for. No code before that note exists.
2. Read the lenses that match the work. A lens is a reviewer's checklist for
   one concern; the common ones apply to every change, a language lens only
   when the diff touches that language. All are under `review-kit/lenses/`:

- Every change: `common/change_hygiene.md`, `common/stack_shape.md`,
  `common/design.md`, `common/code_quality.md`
- Tests: `common/testing.md`
- Code that measures a running system (probes, samplers, counters,
  profilers, log scrapers, benchmark harnesses, and the parsers and reports
  that read what they write): `common/measurement.md`
- C: `c/c.md`
- C++: `cpp/cpp.md`
- CUDA (`.cu`, `.cuh`): `cpp/cpp.md` and `cuda/cuda.md`
- Go: `go/go.md`
- Linux kernel tree: `c/c.md` and `kernel/kernel.md`
- Protobuf schemas or their readers: `protobuf/protobuf.md`
- Python: `python/python.md`
- TypeScript: `typescript/typescript.md`
- Before every push: `common/gates.md`, `common/review_lens.md`

Where a lens conflicts with the repository's own contributor rules or an
explicit reviewer comment, those win. If two lenses still conflict, say so
instead of picking one silently.

## While writing code

- One problem per commit, each commit a final state that no later commit of
  the stack undoes. Aim to stay under `reviewkit.maxLines` changed lines (150
  unless the repository sets otherwise): a soft ceiling. Over
  `reviewkit.hardMaxLines` (300) the gate fails unless the subject says pure
  move or golden or the message has a `Size:` line saying why the commit
  stays whole.
- Run `review-kit/scripts/cq_sweep.py` on each commit and fix what it
  prints.
- Before a commit's first review, check it as the reviewer will: try
  removing or changing each new check, branch, guard and constant, and
  add a test for each one that survives; write the message last and
  check each number and claim in it with a command against the commit;
  fix in the same commit any comment or doc the change makes stale.
- When fixing a finding, fix every case of its kind in the commit, and
  re-read the comments and docs beside what you changed.
- When a request conflicts with these rules or a lens, say so and
  propose an alternative that fits, instead of doing it silently or
  refusing without one.

## Working style

- Finish the whole task without stopping to ask for confirmation between
  steps. Make the routine judgment calls yourself, take the reasonable
  default when a detail is unspecified, and say what you did and assumed
  at the end.
- Stop to ask only when the next step needs information you cannot find,
  when it is irreversible or visible to others and the request did not
  cover it (a push, a request for review, deleting data), or when a rule
  says the user decides.
- A defect you find in the code while working (a duplicate definition, a
  failing test, a stale doc) is fixed in its own commit at the bottom of
  the stack, not left as a recommendation. Pushing it still waits for the
  user.
- Propose changes to the kit's gate, hooks and lenses; never apply them
  unasked.

## Before pushing

```
review-kit/scripts/local_review.py   # only when an AI reviewer is configured
review-kit/scripts/gate.py
```

- Push only when the gate exits 0, and only when asked to.
- Never pass `--no-verify`. Never write a review report or a gate stamp by
  hand. If `local_review.py` cannot run, stop and tell the user rather
  than fixing the runner: it is part of the gate.
- `local_review.py` prints each review's round: the commit's reviews since
  the pre-push hook last accepted it (since its first review, before its
  first push). With a High or Medium finding still open after round 8, stop
  fixing: show the user each open finding with the fix or decline you
  propose, and go on only as the user decides. A decline the user chose
  says so in its reason ("user decided: ..."). The next push starts the
  count again.
- Run fix rounds with plain `local_review.py`: each re-review is then a
  local-delta review, which raises new High or Medium findings only on
  changed lines or for a defect that would ship wrong behavior. Before
  asking for review of a stack of more than one commit, run
  `FULL=1 review-kit/scripts/local_review.py` once, at the end, and then
  `review-kit/scripts/stack_audit.py`, and fix or decline what the audit reports
  (`common/stack_shape.md` §4).
- Verify every sentence of the checklist the truth audit prints, then run
  the two checklists in `review-kit/lenses/common/review_lens.md` on the
  final diff and answer each check in one line in your reply.

## After pushing

- A pushed change is not done until the review tool's checks (CI, linters,
  analyzers) are clean on the latest push and every automated reviewer the
  repository runs has finished on that push with no unresolved finding.
  Results read right after a push may belong to the previous one: wait for
  results newer than the push before replying "Done".
- Where an automated reviewer runs only on request, request it again after
  every push, so it reviews what is there now.

## Small changes

A change is small when it is one commit of at most 20 changed lines that
adds no branch, function, test, file or dependency: a typo, a comment, doc
wording, a version or configuration value, a rename within one file. For
a small change:

- The pattern-scan note is one line: the closest precedent and why the
  change follows it.
- Read `review-kit/lenses/common/change_hygiene.md` and the lens of the
  language the diff touches, not the whole list. When the change edits an
  existing comment or doc, also read section 1 of
  `review-kit/lenses/common/code_quality.md`.
- After the truth audit, say in one line which checks of
  `review-kit/lenses/common/review_lens.md` apply, instead of answering
  each.

Everything else stays: `cq_sweep.py`, the AI review, the gate, the commit
message rules. When the change outgrows these limits, or the reviewer or
the gate flags anything, switch to the full path.

## Known agent mistakes

Mistakes agents have made in this repository, each with what to do
instead. Add one when an agent makes a mistake that the rules and
lenses do not already prevent.

- The kit's tests use unittest, not pytest, which is not installed on
  the host or in code-server: run
  `python3 -m unittest review-kit/tests/test_kit.py` from the
  repository root.
- The litellm proxy is `http://127.0.0.1:4001/v1` on the host and
  `http://litellm-claude-proxy:4000/v1` inside a container on the
  stack's network. A `reviewkit.reviewCmd` written for one fails in the
  other, so the host's and code-server's git configs each have their
  own.
- The AI reviewer is a fallback chain set in `reviewkit.reviewCmd` in
  the host's and code-server's global git configs (`~/.gitconfig` on the
  host, `/config/.gitconfig` in code-server), not in this repository;
  each entry runs when the one before it fails. Read it with
  `git config --global --get reviewkit.reviewCmd` before saying which
  model reviews or in what order, and update both git configs together.
- An agent ran every fix round with `FULL=1`, which then reviewed each
  commit afresh, without the previous report: rounds kept finding new
  nits in unchanged lines and reversed earlier advice, and commits ran
  past round 10. Fix rounds run plain `local_review.py`; `FULL=1` runs
  once, before asking for review of a stack of more than one commit.
- A truth-audit override repeats the whole flag line exactly as the
  gate prints it, then ` :: ` and a reason of 20 or more characters.
  The flagged name alone, or a shortened line, does not match.
- An aider MCP tool that runs past two minutes moves to the background.
  Wait for its task notification, which arrives when the run ends or
  fails, and never start another aider call meanwhile. TaskStop cancels
  it: aider-mcp then stops aider's whole process group before it frees
  the account lock, and files may be left half edited. A session that
  is not an orchestrator may not list TaskStop; then wait.

## Commit messages

- Say why the change exists, what it does not do, and how it was tested.
- No authorship attribution to an AI or a tool, in any form, unless the
  project's process asks for disclosure (a Linux kernel tree does: see
  `review-kit/lenses/kernel/kernel.md`). An agent never adds a
  `Signed-off-by`.
