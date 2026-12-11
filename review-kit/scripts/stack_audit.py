#!/usr/bin/env python3
"""Runs one AI audit of the whole stack before it is sent for review.

Usage:
  stack_audit.py [--base B]

local_review.py reviews each commit of merge-base(B, HEAD)..HEAD on its own;
this reviews the stack as one piece, for what only shows across commits:
duplication across modules, runtime cost and defaults, readers of every file
the stack writes, producers it parses, size pressure, defects already in the
touched files, and stack shape. It fills <home>/prompts/stack_audit.md
(placeholders {{BASE}} {{HEAD}} {{KIT}} {{STACK}} {{DIFF}} {{LENSES}}), runs
reviewCmd from the repository root with the prompt on stdin (or in
{prompt_file}), takes the text between a line `<<<STACK_AUDIT_REPORT` and a
line `STACK_AUDIT_REPORT>>>`, and saves it to
<stateDir>/stack_audits/<base>-<head>.md behind a provenance line. <home> is
REVIEWKIT_HOME when it names a directory, else this kit.

Environment:
  TIMEOUT_S  seconds for the reviewer run (default 3600)

Exit codes:
  0  the report has no open High or Medium finding
  1  it has, or the run failed, timed out or printed no report
  2  reviewCmd is not configured, the stack is empty or could not be read
"""
import argparse
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kit  # noqa: E402
import local_review  # noqa: E402

REPORT = re.compile(r"^<<<STACK_AUDIT_REPORT[ \t]*\n(.*?)\n"
                    r"STACK_AUDIT_REPORT>>>[ \t]*$", re.S | re.M)


def main(argv):
    parser = argparse.ArgumentParser(
        description="Run one AI audit of the whole stack.")
    parser.add_argument("--base",
                        help="mainline ref (default: reviewkit.base)")
    args = parser.parse_args(argv)
    try:
        review_cmd = kit.config("reviewCmd").strip()
        if not review_cmd:
            print("stack_audit: reviewCmd is not configured; set it with "
                  "git config reviewkit.reviewCmd '<command>'")
            return 2
        timeout = int(os.environ.get("TIMEOUT_S", "3600"))
        top = kit.root()
        base = kit.merge_base(kit.resolve_base(args.base))
        head = kit.rev_parse("HEAD")
        commits = kit.stack_commits(base, head)
        if not commits:
            print("stack_audit: no commits in %s..HEAD" % base[:12])
            return 2
        home = kit.home_dir()
        prompt = local_review.fill(local_review.read_text(
            os.path.join(home, "prompts", "stack_audit.md")), {
                "BASE": base,
                "HEAD": head,
                "KIT": kit.KIT_DIR,
                "STACK": "\n".join(
                    "%s %s" % (commit[:12], kit.subject(kit.message(commit)))
                    for commit in commits),
                "DIFF": local_review.cut_diff(kit.range_diff(base, head),
                                              "%s..%s" % (base[:12],
                                                          head[:12])),
                "LENSES": local_review.lenses_text(
                    home, kit.lenses_for(kit.changed_files(base, head), top)),
            })
    except (kit.KitError, OSError, ValueError) as exc:
        print("stack_audit: %s" % exc)
        return 2
    try:
        code, out, err = local_review.run_reviewer(review_cmd, prompt, top,
                                                   timeout)
    except subprocess.TimeoutExpired:
        print("stack_audit: TIMED OUT after %ds; re-run" % timeout)
        return 1
    except OSError as exc:
        print("stack_audit: FAILED: could not run the reviewer (%s)" % exc)
        return 1
    # The last block wins, as in local_review.py: an echoed prompt carries
    # the format example too.
    found = REPORT.findall(out)
    if not found:
        lines = err.strip().splitlines()
        print("stack_audit: FAILED: no report in the reviewer's output (exit "
              "%d%s); re-run, never write a report by hand"
              % (code, ": %s" % lines[-1][:200] if lines else ""))
        return 1
    report = found[-1].strip()
    path = os.path.join(kit.state_dir(), "stack_audits",
                        "%s-%s.md" % (base[:12], head[:12]))
    kit.write_atomic(path, "<!-- stack_audit.py base=%s head=%s -->\n%s\n"
                     % (base[:12], head[:12], report))
    open_ids = kit.open_findings(report)
    if open_ids:
        print("stack_audit: %d open High/Medium (%s) -> %s"
              % (len(open_ids), ", ".join(open_ids), path))
        return 1
    print("stack_audit: clean -> %s" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
