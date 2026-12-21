#!/usr/bin/env python3
"""Runs the configured AI reviewer on each commit of the stack and saves
stamped reports for gate.py.

Usage:
  local_review.py [--base B]

For each commit of merge-base(B, HEAD)..HEAD without a trustworthy report
for its fingerprint, it builds a prompt from <home>/prompts/review.md, runs
reviewCmd from the repository root with the prompt on stdin, takes the text
between a line `<<<LOCAL_REVIEW_REPORT` and a line `LOCAL_REVIEW_REPORT>>>`,
and saves it to <stateDir>/reviews/<fingerprint>.md behind a provenance line.
<home> is REVIEWKIT_HOME when it names a directory, else this kit; {{KIT}}
is always the kit that holds these scripts.

When verifyCmd is set, it first runs on <home>/prompts/verify.md (a neutral
brief: message and diff only), and its raw output reaches the main prompt as
{{CLAIMS}}. A command containing {prompt_file} gets the path of a temporary
file holding the prompt instead of stdin.

Placeholders in review.md: {{COMMIT}} {{SHORT}} {{BASE}} {{KIT}} {{STACK}}
{{MESSAGE}} {{DIFF}} {{CLAIMS}} {{LENSES}} {{CHECKS}} {{PREVIOUS}} {{MODE}}
{{DELTA}}. verify.md takes the same set except {{LENSES}}, {{CHECKS}},
{{CLAIMS}}, {{PREVIOUS}}, {{MODE}} and {{DELTA}}. Every placeholder is
replaced in one pass, so text inside a diff or a lens file that looks like a
placeholder stays as it is. {{RULES}} is an older name for {{LENSES}}.

{{LENSES}} holds <home>/lenses/common/*.md plus the language lenses the
commit needs: the ones reviewkit.lenses names, or, when it is `auto`, the
languages of the files the commit touches (c, cpp, protobuf, python,
typescript).

{{PREVIOUS}} holds the newest saved report for an earlier version of the
same commit, so a re-review after an amend can converge instead of starting
over: a report whose saved subject matches this commit's subject, skipping
the reports of the stack's current commits. Each report's subject is saved
next to it in <stateDir>/reviews/<fingerprint>.subject, outside the report,
so the gate judges the report text as before.

{{DELTA}} holds what changed since the commit the previous report reviewed
(named in its provenance line): a diff when both versions sit on the same
parent, else a range-diff. The review is then a local-delta review, else a
full one ({{MODE}}). FULL=1 reviews every commit whole, still with
{{PREVIOUS}} (a merge excepted), and replaces a saved report that was not a
full review.

Each new report's second line and status line give its mode and round: 1 +
the commit's earlier reviews since the last version the pre-push hook
accepted (since its first review, before its first push). A review after a
rebase that left the commit's message and patch unchanged (range-diff "=")
is marked "(same patch)", keeps the previous round and is recorded in
<stateDir>/same_patch/<fingerprint>, so later rounds do not count it. With
High or Medium findings open at round ROUND_CAP or later, the status line
says the user decides what happens next.

Environment:
  PARALLEL   concurrent reviews (default 2)
  TIMEOUT_S  seconds per reviewer run (default 3600)
  FULL       1 to review every commit whole

Exit codes:
  0  every commit has a report
  1  a run failed, timed out or printed no report
  2  reviewCmd is not configured, the stack is empty or could not be read
"""
import argparse
import concurrent.futures
import glob
import os
import re
import shlex
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kit  # noqa: E402

MAX_DIFF_CHARS = 200000
NO_VERIFIER = "(no independent verifier configured)"
NO_LENSES = "(no lenses directory)"
NO_CHECKS = "(no checks file)"
NO_PREVIOUS = "(no earlier review of this commit)"
NO_DELTA = "(full review: no earlier reviewed version of this commit to diff)"
_NO_DELTA_FULL = ("(full review, FULL=1: the whole commit is reviewed again; "
                  "the previous review above still applies)")
# Past this many reviews of a commit since its last push, the user decides on
# the findings still open: more rounds of fixing rarely close them.
ROUND_CAP = 8
# range-diff's line for a commit whose message and patch, context included,
# are unchanged ("="): only its base moved.
_SAME_PATCH = re.compile(r"^\s*1:\s+[0-9a-f]+ = 1:")
REPORT = re.compile(r"^<<<LOCAL_REVIEW_REPORT[ \t]*\n(.*?)\n"
                    r"LOCAL_REVIEW_REPORT>>>[ \t]*$", re.S | re.M)
PLACEHOLDER = re.compile(r"\{\{([A-Z]+)\}\}")


def report_path(state, fp):
    return os.path.join(state, "reviews", fp + ".md")


def fill(template, values):
    """Replaces every {{NAME}} that `values` knows in one pass."""
    return PLACEHOLDER.sub(
        lambda match: values.get(match.group(1), match.group(0)), template)


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def lenses_text(home, names):
    """Every lenses/<name>/*.md for the given lens names, in that order and
    sorted by file name within a lens, each behind a `### name/file` line."""
    parts = []
    for name in names:
        for path in sorted(glob.glob(os.path.join(home, "lenses", name,
                                                  "*.md"))):
            parts.append("### %s/%s\n%s" % (name, os.path.basename(path),
                                            read_text(path).strip()))
    if not parts:
        return NO_LENSES
    return "\n\n".join(parts)


def subject_path(report):
    return report[:-len(".md")] + ".subject"


def earlier_reports(state, subject, skip_fps):
    """Returns the saved reports for earlier versions of a commit, oldest
    first, as (report path, fingerprint): those whose .subject file holds
    `subject` and whose fingerprint is not in `skip_fps` (the stack's
    current commits).
    """
    found = []
    for side in glob.glob(os.path.join(state, "reviews", "*.subject")):
        report = side[:-len(".subject")] + ".md"
        fp = os.path.basename(report)[:-len(".md")]
        if (fp in skip_fps or not os.path.isfile(report)
                or read_text(side).strip() != subject):
            continue
        found.append((os.path.getmtime(report), report, fp))
    return [(report, fp) for _, report, fp in sorted(found)]


def round_number(state, reports):
    """Returns the round of the next review of a commit.

    The round is 1 + its `reports` (from earlier_reports) newer than the
    last version the pre-push hook accepted, or 1 + all of them when none
    was accepted. Same-patch reviews are not counted.
    """
    pushed_dir = os.path.join(state, "pushed")
    pushed = set(os.listdir(pushed_dir)) if os.path.isdir(pushed_dir) else ()
    same_dir = os.path.join(state, "same_patch")
    same = set(os.listdir(same_dir)) if os.path.isdir(same_dir) else ()
    last = max((i for i, (_, fp) in enumerate(reports) if fp in pushed),
               default=-1)
    return 1 + sum(1 for _, fp in reports[last + 1:] if fp not in same)


def delta_since(reviewed, commit):
    """Returns what changed from the reviewed commit to `commit`: a diff when
    both have the same parent, else a range-diff; None when git no longer has
    the reviewed commit or either has no parent."""
    try:
        if kit.rev_parse(reviewed + "~1") == kit.rev_parse(commit + "~1"):
            return kit.range_diff(reviewed, commit)
        # Both ranges hold one commit, so pair them however much changed.
        return kit.git("range-diff", "--no-color", "--creation-factor=1000",
                       "%s~1..%s" % (reviewed, reviewed),
                       "%s~1..%s" % (commit, commit))
    except kit.KitError:
        return None


def checks_text(home):
    path = os.path.join(home, "prompts", "checks.md")
    return read_text(path) if os.path.isfile(path) else NO_CHECKS


def cut_diff(diff, commit):
    if len(diff) <= MAX_DIFF_CHARS:
        return diff
    return (diff[:MAX_DIFF_CHARS]
            + "\n[diff cut at %d characters; read the whole diff with "
              "git show %s]\n" % (MAX_DIFF_CHARS, commit))


def run_reviewer(command, prompt, cwd, timeout):
    """Runs a reviewer command on `prompt`; returns (exit code, output)."""
    if "{prompt_file}" not in command:
        code, out, err = kit.run_shell(command, cwd, input_text=prompt,
                                       timeout=timeout)
        return code, out, err
    fd, path = tempfile.mkstemp(prefix="review-kit-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt)
        code, out, err = kit.run_shell(
            command.replace("{prompt_file}", shlex.quote(path)), cwd,
            timeout=timeout)
        return code, out, err
    finally:
        os.remove(path)


def review(commit, ctx):
    """Reviews one commit if needed; returns a status line."""
    short = commit[:12]
    fp = kit.fingerprint_of(commit)
    path = report_path(ctx["state"], fp)
    problem = kit.saved_report_problem(path, fp)
    if (problem is None and ctx["full"]
            and "\n**Mode:** full," not in read_text(path)):
        problem = "not a full review"
    if problem is None:
        return "up to date (%s)" % path
    replaced = None
    if problem == "not a full review":
        # FULL=1 over this version's delta report: that report holds the
        # newest declines, so the full pass reads it as the previous one.
        # It stays on disk until the new report replaces it, so a failed
        # run loses nothing.
        replaced = read_text(path).strip()
    elif problem != "missing":
        # Hand-written or truncated: review for real.
        os.remove(path)
    msg = kit.message(commit)
    diff, vendored = kit.split_vendored(kit.commit_diff(commit))
    if vendored:
        print("  (%d third-party or generated file(s) left out of the review: "
              "%s)" % (len(vendored), ", ".join(vendored[:3])
                       + (" and more" if len(vendored) > 3 else "")))
    if not diff.strip():
        return "nothing to review: every file is third-party or generated"
    touched = [new or old for old, new, _ in kit.sections(diff)
               if new or old]
    lenses = lenses_text(ctx["home"], kit.lenses_for(touched))
    values = {
        "COMMIT": commit,
        "SHORT": short,
        "BASE": ctx["base"],
        "KIT": kit.KIT_DIR,
        "STACK": ctx["stack"],
        "MESSAGE": msg,
        "DIFF": cut_diff(diff, commit),
    }
    reports = earlier_reports(ctx["state"], kit.subject(msg),
                              ctx["stack_fps"])
    round_no = round_number(ctx["state"], reports)
    previous, delta, no_delta = NO_PREVIOUS, None, NO_DELTA
    # A range-diff skips merges, so a merge's delta would hide the resolution.
    # FULL=1 still shows the previous review, so its declines hold and the
    # whole-commit pass does not reverse what it asked for.
    if (replaced or reports) and kit.parent_count(commit) < 2:
        previous = replaced or read_text(reports[-1][0]).strip()
        reviewed = kit.PROVENANCE_RE.match(previous.splitlines()[0])
        if ctx["full"]:
            no_delta = _NO_DELTA_FULL
        elif reviewed:
            delta = delta_since(reviewed.group(1), commit)
    mode = "full" if delta is None else "local-delta"
    # Only the base moved: the commit is reviewed again, since the lines
    # around it may have changed, but no round is charged.
    same_patch = delta is not None and bool(_SAME_PATCH.match(delta))
    if same_patch:
        round_no = max(1, round_no - 1)
    claims = NO_VERIFIER
    try:
        if ctx["verify_cmd"]:
            code, out, err = run_reviewer(
                ctx["verify_cmd"], fill(ctx["verify_template"], values),
                ctx["root"], ctx["timeout"])
            if code != 0:
                return ("FAILED: verifyCmd exited %d: %s; re-run"
                        % (code, err.strip()[-200:]))
            claims = out
        prompt = fill(ctx["review_template"],
                      dict(values, CLAIMS=claims, LENSES=lenses, RULES=lenses,
                           CHECKS=ctx["checks"], PREVIOUS=previous,
                           MODE=mode, DELTA=(no_delta if delta is None
                                             else cut_diff(delta, commit))))
        code, out, err = run_reviewer(ctx["review_cmd"], prompt, ctx["root"],
                                      ctx["timeout"])
    except subprocess.TimeoutExpired:
        return "TIMED OUT after %ds; re-run" % ctx["timeout"]
    except OSError as exc:
        return "FAILED: could not run the reviewer (%s)" % exc
    # The last block wins: a reviewer that echoes its prompt also echoes the
    # format example the prompt gives.
    found = REPORT.findall(out)
    if not found:
        # The reviewer's own last stderr line usually says why (a timeout,
        # a cut-off reply); without it only the exit code is left. Its
        # start names the model and the failure, so a long line keeps that.
        lines = err.strip().splitlines()
        why = ": %s" % lines[-1][:200] if lines else ""
        return ("FAILED: no report in the reviewer's output (exit %d%s); "
                "re-run, never write a report by hand" % (code, why))
    report = found[-1].strip()
    # The marker follows this version's newest review: a later full review
    # of it charges its round.
    marker = os.path.join(ctx["state"], "same_patch", fp)
    if same_patch:
        mode += " (same patch)"
        kit.write_atomic(marker, "")
    elif os.path.exists(marker):
        os.remove(marker)
    kit.write_atomic(path, "%s\n**Mode:** %s, round %d/%d\n%s\n" % (
        kit.provenance_line(short, fp), mode, round_no, ROUND_CAP, report))
    kit.write_atomic(subject_path(path), kit.subject(msg) + "\n")
    open_ids = kit.open_findings(report)
    status = "round %d/%d, %s" % (round_no, ROUND_CAP, mode)
    if not open_ids:
        return "%s: clean -> %s" % (status, path)
    status += ": %d open High/Medium (%s) -> %s" % (
        len(open_ids), ", ".join(open_ids), path)
    if round_no >= ROUND_CAP:
        status += ("; round cap reached: show the user each open finding with "
                   "the fix or decline you propose, and let them decide")
    return status


def main(argv):
    parser = argparse.ArgumentParser(
        description="Run the configured AI reviewer on each stack commit.")
    parser.add_argument("--base",
                        help="mainline ref (default: reviewkit.base)")
    args = parser.parse_args(argv)
    try:
        review_cmd = kit.config("reviewCmd").strip()
        if not review_cmd:
            print("local_review: reviewCmd is not configured; set it with "
                  "git config reviewkit.reviewCmd '<command>'")
            return 2
        parallel = max(1, int(os.environ.get("PARALLEL", "2")))
        timeout = int(os.environ.get("TIMEOUT_S", "3600"))
        full = os.environ.get("FULL") == "1"
        top = kit.root()
        base_commit = kit.merge_base(kit.resolve_base(args.base))
        commits = kit.stack_commits(base_commit)
        if not commits:
            print("local_review: no commits in %s..HEAD" % base_commit[:12])
            return 2
        home = kit.home_dir()
        verify_cmd = kit.config("verifyCmd").strip()
        ctx = {
            "root": top,
            "home": home,
            "base": base_commit,
            "state": kit.state_dir(),
            "timeout": timeout,
            "full": full,
            "review_cmd": review_cmd,
            "verify_cmd": verify_cmd,
            "review_template": read_text(
                os.path.join(home, "prompts", "review.md")),
            "verify_template": (read_text(os.path.join(home, "prompts",
                                                       "verify.md"))
                                if verify_cmd else ""),
            "checks": checks_text(home),
            "stack": "\n".join("%s %s" % (c[:12], kit.subject(kit.message(c)))
                               for c in commits),
            "stack_fps": {kit.fingerprint_of(commit) for commit in commits},
        }
    except (kit.KitError, OSError, ValueError) as exc:
        print("local_review: %s" % exc)
        return 2
    failed = False
    with concurrent.futures.ThreadPoolExecutor(parallel) as pool:
        futures = [pool.submit(review, commit, ctx) for commit in commits]
        for commit, future in zip(commits, futures):
            try:
                status = future.result()
            except (kit.KitError, OSError) as exc:
                status = "FAILED: %s" % exc
            print("%s: %s" % (commit[:12], status), flush=True)
            failed |= status.startswith(("FAILED", "TIMED OUT"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
