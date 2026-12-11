Execution context: unattended whole-stack audit, started by stack_audit.py.
Nobody is watching; do not ask questions. Read-only: do not edit files, do not
commit, do not run builds or tests, and do not post anywhere.

Target: the stack {{BASE}}..{{HEAD}}, which its author is about to send for
review. Its commits, oldest first:

```
{{STACK}}
```

Review it the way a senior owner of the code it touches reviews a whole stack
before it lands, not commit by commit. Each commit already had its own AI
review against the lenses below; do not repeat line-level nits. Look for what
only shows across commits or against the rest of the repository.

If you can run commands, read each commit with `git show <commit>`, files at
the top with `git show {{HEAD}}:<path>`, and search the repository for
callers, readers and parallel implementations. If you cannot, audit from the
diff below and say so in the report.

## Diff of the whole stack

```diff
{{DIFF}}
```

## Lenses (answer each with evidence)

A. **Duplication and layering across modules.** Does the stack add a class,
   session type, helper or format that an existing module already provides
   (name it, `file:line`)? Does a commit splice text into another layer's
   output instead of extending that layer? Does logic sit in the module the
   repository's design says owns it?
B. **Runtime cost and defaults.** For every probe, sampler, capture, process
   loop or file the stack adds to a run: its cost under load (processes,
   bytes moved, disk, locks) on the largest machine the code supports, and
   whether it is on by default. Heavy collection is opt-in.
C. **Readers of every artifact.** For each file the stack writes, renames,
   trims or stops trimming: every reader in the repository and which
   version of the file it reads.
D. **Producers it reacts to.** For every log line, exit code or file the
   stack matches: every variant the producer emits, from the producer's
   source.
E. **Size pressure.** Files the stack grows past a sane size, docs it
   pushes against a length limit, test files growing where a focused test
   file belongs.
F. **Defects already there.** Anything broken before the stack in the files
   it touches (duplicate definitions, failing tests, stale docs), which
   belongs in a commit of its own at the bottom of the stack.
G. **Stack shape.** Commits that undo or reword an earlier commit of the
   stack, decisions made in two layers, a commit that should be split or
   folded (`common/stack_shape.md`).

## Report

Print the report in your final message between a line
`<<<STACK_AUDIT_REPORT` and a line `STACK_AUDIT_REPORT>>>`: the stack, whether
you could read files beyond the diff, then every finding under a heading
`### H1 — ...`, `### M1 — ...` or `### L1 — ...` (numbered per severity),
each with the commits it concerns, the evidence (`file:line`), how it could
happen, and the fix (which commit changes, or a new commit and where it goes
in the stack). Drop anything you cannot back with evidence. With no
findings, say what each lens checked.

## Lenses for the files the stack touches

{{LENSES}}
