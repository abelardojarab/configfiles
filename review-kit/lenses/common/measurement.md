# Measurement Lens

What a reviewer checks in code that measures a running system: probes, samplers, counters, profilers, log scrapers, benchmark harnesses, and the parsers and reports that read what they write. Skip this lens when the change measures nothing.

## 1. Verify against the real system once, before pushing

- A wrapper exercised only against a fake binary or a recorded output proves
  the wrapper, not the program it drives. Any change that adds a command, a
  profiler flag, a tracing program, a kernel, `/proc` or `/sys` read, or a
  hook into another program's output runs at least once against the real
  thing, on every platform and architecture it claims to support.
- The description records that run: the machine, the exact command and a
  summary of what came back ("412 queue buckets, 0 lost events"), not just
  "ran it". Where the tool has a verifier or dry-run mode, run that too.
- This is the only pass that finds the bugs of this class: an unsigned
  subtraction that underflows on clock skew between CPUs, a deprecated call
  form the local version still accepts, a default map or buffer size that
  fits the test machine and not the largest supported one, and an output
  file that is non-empty because the failure message landed in it.

## 2. Before-and-after snapshots

A pre/post probe reports `post - pre` per key, so it is right only when the key
means the same thing at both ends and the guard sees what the counters saw.
These are documented behaviors of the systems being measured (identifiers freed
and reallocated, process IDs reused, CPUs and devices going offline, an entity
exiting mid-window, a short or failed read), so a reviewer may not decline them
as hypothetical. Each one is answered in the description or by a test.

- Same entity at both points. Compare the identity, not a summary of it: the
  description or device beside a reused key (an identifier whose description
  changed was reallocated), the header tuple (`CPU0 CPU2` is not `CPU0 CPU1`),
  the key set (two rows for one name collapsing into one), and the row shape
  (fewer values than the header has columns). A counter that went backwards
  restarted: count it, never drop it silently. Each case gets a fixture that
  fails without the check.
- A success marker follows the success, not the attempt. `read f || true; echo
  END` prints END after a failed read; write `if read f; then echo END; fi`. A
  non-empty output file is not proof either. Test the failed-read path (a
  directory passes an "exists and is readable" test and fails the read).
- The guard brackets the data. A membership or churn snapshot is taken after
  the post read and before the pre read, so nothing can leave between the guard
  and the counters. Use the system's own record of what existed, not a process
  listing or a regex over one.
- The guard fires in each caller. For every caller, name when its pre read runs
  relative to the entities it guards. A "present at pre, gone at post" guard
  never fires in a caller whose pre read runs before those entities exist: say
  so in the comment and the description, and name what would close it, instead
  of calling the capture guarded.
- Order and cost are tested: assert the new read happens before the heavier
  walks it must not include, and that no section is written without a baseline.

## 3. Cost: measured, small by default, heavy only opt-in

- What is measured stays clean. For every probe, sampler or capture the change
  adds or turns on, the description states what it costs on the system under
  load: processes spawned per probe, bytes shipped, disk written, and locks
  taken that the workload also takes. Measure it on the largest configuration
  the runner supports, not only on the test machine.
- Anything past a cheap read (continuous samplers, profile recording, tracing,
  per-second walks of a large address space) is off unless a flag turns it on,
  and the flag's state is stamped into the result so a later reader can tell a
  measured run from a clean one.
- Reduce on the machine that produced the data instead of shipping raw
  snapshots to discard them later.

## 4. Every artifact is checked against every reader

- For each file the change adds, renames, trims or stops trimming, list its
  readers in the current tree with a code search, and say which version each
  one reads.
- A reader that would pick the untrimmed file over the windowed one, miss a new
  subdirectory or keep reading the old name is fixed or scoped in the same
  change.

## 5. Match what the producer prints, from its source

- A runner that reacts to a log banner, an exit code or a file name matches
  every variant the producer emits, read from the producer's source, not the
  one variant seen in a run. Cite the source line in a comment.
- The same holds for a parser: the producer's version, locale and options
  decide its output, so a format read off one sample is a guess.

## 6. Restore what the measurement changed

- A change that alters the system to measure it (tracing switches, kernel
  settings, service state, frequency or power limits) restores it on every exit
  path: success, error, signal, and the watchdog that fires when the process is
  killed outright.
- A measurement left switched on is a defect for whoever uses the machine next,
  and it quietly skews the run after it.
