#!/usr/bin/env python3
"""The pre-push gate: every check that must pass before a stack is pushed.

Usage:
  gate.py [--base B]
  gate.py --check-push REMOTE_NAME REMOTE_URL   (git's pre-push hook)

Without --check-push it checks the stack merge-base(B, HEAD)..HEAD (B
defaults to reviewkit.base) and prints one `######## <name>` section per
check: a clean work tree, the commit message rules, top-level Python names
defined twice in a touched file, the truth audit (flags
may be overridden in <stateDir>/truth_overrides/<fingerprint>.txt with lines
`<exact flag line> :: <reason of 20+ characters>`), unused
proto enum values, stack churn (only a warning for a commit a remote has),
reads through a C++ map's operator[],
lintCmd and tidyCmd, default linters for touched Python and shell files
(ruff or pylint, shellcheck, when installed and no lintCmd or tidyCmd
covers them; reviewkit.defaultLinters=false turns them off), when
reviewCmd is set the saved AI review reports, and
a commit over reviewkit.hardMaxLines changed lines (off when it is 0) whose
subject does not say pure move or golden and whose message has no `Size:`
line, or whose test lines exceed reviewkit.maxTestRatio times its other
non-Markdown lines (off when it is 0). The code-quality sweep, a warning
for each commit over reviewkit.maxLines changed lines (a soft ceiling; off
when it is 0), a warning for each commit
whose message has more than reviewkit.maxWords words above its first
<details> block (off when it is 0), and a warning for each commit that
touches reviewkit.impactPaths without a collapsed Production impact block,
are printed without failing. On a
pass it writes a stamp to <stateDir>/gate_pass/ that the pre-push check
accepts for 7 days for those exact commits.

With --check-push it reads git's pre-push lines on stdin and accepts the
push only when one stamp younger than 7 days holds the full object ID of every
commit being pushed, and every such commit's message still passes the
commit message rules; it then records each fingerprint in
<stateDir>/pushed/, where local_review.py starts counting review rounds.
The commits being pushed are the ones no remote has yet, so history
fetched from one remote can be pushed to another. In a
repository with no remote-tracking branch at all, the base branch's own
commits are not checked: before the first push there is nothing to measure
a stack from.

Exit codes:
  0  every check passed (the push is covered, with --check-push)
  1  at least one check failed (the push is not covered)
  2  the stack is empty or could not be read
"""
import argparse
import ast
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cq_sweep  # noqa: E402
import kit  # noqa: E402
import stack_churn  # noqa: E402
import truth_audit  # noqa: E402

STAMP_MAX_AGE_S = 7 * 24 * 3600
ZERO_HASH = re.compile(r"^0+$")
TIDY_FINDING = re.compile(r"^(.+?):(\d+):(\d+):", re.M)
# Linters for touched Python and shell files: the first one installed runs
# when no lintCmd or tidyCmd names that file type, and its findings count
# only on lines the stack adds, as a tidyCmd's do. pylint skips its
# convention and refactoring messages, which a project without its own
# configuration has not agreed to. reviewkit.defaultLinters=false turns
# these off.
DEFAULT_LINTERS = (
    (("*.py",), (("ruff", "ruff check --output-format=concise --no-cache"),
                 ("pylint", "pylint --score=n --disable=C,R"))),
    (("*.sh", "*.bash"), (("shellcheck", "shellcheck -f gcc"),)),
)
QUALIFIED = re.compile(r"\b([A-Z]\w*::[A-Za-z_]\w+)\b")
SIZE_LINE = re.compile(r"^[ \t]*Size:[ \t]*\S", re.M)


def section(name, body):
    print("\n######## %s" % name)
    if body:
        print(body.rstrip("\n"))


def flag_lines(audit_out):
    """The flag lines truth_audit printed under `== Flags`."""
    part = audit_out.partition("\n== Flags\n")[2]
    part = part.partition("\n== Manual checklist")[0]
    return [line.strip() for line in part.splitlines()
            if line.strip() and line.strip() != "(none)"]


def override_reasons(path):
    """{flag line: reason} from a truth-audit override file."""
    reasons = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                flag, sep, reason = line.strip().partition(" :: ")
                if sep and len(reason.strip()) >= kit.MIN_REASON_CHARS:
                    reasons[flag.strip()] = reason.strip()
    return reasons


def added_proto_enums(diff):
    """[(path, enum name, value name)] for enum values a diff adds to .proto
    files, value 0 and *_UNSPECIFIED left out."""
    out = []
    for _, new, hunks in kit.sections(diff):
        if not new or not new.endswith(".proto"):
            continue
        for hunk in hunks:
            enum_name = None
            for line in hunk[4]:
                text = line[1:] if line[:1] in "+- " else line
                code = text.split("//", 1)[0]
                opened = re.match(r"\s*enum\s+([A-Za-z_]\w*)\s*\{", code)
                if opened and not line.startswith("-"):
                    enum_name = opened.group(1)
                    continue
                if re.match(r"\s*\}", code) and not line.startswith("-"):
                    enum_name = None
                    continue
                if line.startswith("+"):
                    value = re.match(r"\s*([A-Z][A-Z0-9_]+)\s*=\s*(\d+)\s*"
                                     r"(?:\[[^\]]*\]\s*)?;", code)
                    if (value and value.group(2) != "0"
                            and not value.group(1).endswith("_UNSPECIFIED")):
                        out.append((new, enum_name or "", value.group(1)))
    return out


def duplicate_definitions(text):
    """Returns (name, [line, ...]) for each top-level def, class or ALL_CAPS
    constant a Python module defines more than once. Python keeps the last
    binding, so an edit to an earlier copy silently does nothing."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    seen = {}
    for node in tree.body:
        names = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            names = [target.id for target in targets
                     if isinstance(target, ast.Name)
                     and re.fullmatch(r"_?[A-Z][A-Z0-9_]*", target.id)]
        for name in names:
            seen.setdefault(name, []).append(node.lineno)
    return [(name, lines) for name, lines in seen.items() if len(lines) > 1]


def has_real_use(value_name, files_text):
    """Whether `value_name` appears in code other than an ==/!= comparison or
    a case label. files_text: {path: text}."""
    word = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(value_name)
                      + r"(?![A-Za-z0-9_])")
    skip = re.compile(
        r"(?:==|!=)\s*(?:[\w:.]*(?:::|\.))?" + re.escape(value_name)
        + r"(?![A-Za-z0-9_])"
        r"|(?<![A-Za-z0-9_])" + re.escape(value_name) + r"\s*(?:==|!=)"
        r"|\bcase\s+(?:[\w:.]*(?:::|\.))?" + re.escape(value_name)
        + r"\s*:(?!:)")
    for path, text in files_text.items():
        for line in text.splitlines():
            code = kit.split_comment(path, line)[0]
            if word.search(skip.sub("", code)):
                return True
    return False


def declined_problems(report_text, corpus):
    """Problems with a report's `## Declined` reasons: too short, or citing
    a Class::member that exists neither in the stack's code nor at HEAD."""
    problems = []
    for fid, reason in sorted(kit.declined_reasons(report_text).items()):
        if len(reason) < kit.MIN_REASON_CHARS:
            problems.append("%s under '## Declined' has a reason shorter "
                            "than %d characters" % (fid, kit.MIN_REASON_CHARS))
            continue
        for qual in sorted(set(QUALIFIED.findall(reason))):
            cls, member = qual.split("::", 1)
            if kit.has_word(cls, corpus) and kit.has_word(member, corpus):
                continue
            code, _, _ = kit.run_git(["grep", "-q", "-I", "--no-color", "-F",
                                      "-e", qual, "HEAD", "--"])
            if code != 0:
                problems.append("%s decline cites `%s`, which exists neither "
                                "in the stack's code nor at HEAD"
                                % (fid, qual))
    return problems


def parse_command_spec(value):
    """(globs, command) from a `[globs::]command` setting."""
    prefix, sep, rest = value.partition("::")
    if sep and prefix and not re.search(r"\s", prefix):
        return [g for g in prefix.split(",") if g], rest.strip()
    return [], value.strip()


def matching(files, globs):
    if not globs:
        return list(files)
    return [path for path in files
            if any(fnmatch.fnmatch(os.path.basename(path), g) for g in globs)]


def normalize_finding_path(path, top):
    path = path.strip()
    if os.path.isabs(path):
        real = os.path.realpath(path)
        path = os.path.relpath(real, os.path.realpath(top))
    while path.startswith("./"):
        path = path[2:]
    return path


def run_tidy(top, label, command, targets, added, failures):
    """Runs an analyzer over `targets`; a finding on a line the stack adds
    fails the gate, one elsewhere is printed as out of scope."""
    line = command + " " + " ".join(shlex.quote(path) for path in targets)
    try:
        code, out, err = kit.run_shell(line, top)
    except OSError as exc:
        code, out, err = 127, "", str(exc)
    section("%s (%s)" % (label, command), out + err)
    on_change, elsewhere = [], []
    for path, line_no, _ in TIDY_FINDING.findall(out + "\n" + err):
        rel = normalize_finding_path(path, top)
        spot = "%s:%s" % (rel, line_no)
        bucket = (on_change if int(line_no) in added.get(rel, {})
                  else elsewhere)
        if spot not in bucket:
            bucket.append(spot)
    if on_change:
        failures.append("%s '%s' findings on lines the stack adds: %s"
                        % (label, command, ", ".join(on_change)))
    if elsewhere:
        print("(%s findings on lines the stack does not add, out of scope: "
              "%s)" % (label, ", ".join(elsewhere)))
    if code != 0 and not on_change and not elsewhere:
        failures.append("%s '%s' failed: command failed with exit %d and "
                        "printed no finding" % (label, command, code))


def run_default_linters(top, files, added, failures):
    """DEFAULT_LINTERS over the touched files no configured command covers."""
    if kit.config("defaultLinters").strip().lower() in ("false", "0", "no",
                                                         "off"):
        return
    configured = [glob_ for key in ("lintCmd", "tidyCmd")
                  for value in kit.config_all(key)
                  for glob_ in parse_command_spec(value)[0]]
    for globs, tools in DEFAULT_LINTERS:
        name = "default linter (%s)" % ",".join(globs)
        targets = [path for path in matching(files, list(globs))
                   if os.path.isfile(os.path.join(top, path))]
        if not targets:
            continue
        samples = ["x" + pattern[1:] for pattern in globs]
        if any(fnmatch.fnmatch(sample, glob_) for sample in samples
               for glob_ in configured):
            section(name, "skipped: a configured lintCmd or tidyCmd covers it")
            continue
        tool = next(((exe, command) for exe, command in tools
                     if shutil.which(exe)), None)
        if tool is None:
            section(name, "skipped, not blocking: none of %s is installed; "
                    "install one or set reviewkit.tidyCmd"
                    % ", ".join(exe for exe, _ in tools))
            continue
        run_tidy(top, "default linter %s" % tool[0], tool[1], targets, added,
                 failures)


def run_commands(top, files, added, failures):
    """lintCmd and tidyCmd over the files the stack touches, then the default
    linters for the file types neither covers."""
    for key in ("lintCmd", "tidyCmd"):
        for value in kit.config_all(key):
            globs, command = parse_command_spec(value)
            targets = [f for f in matching(files, globs)
                       if os.path.isfile(os.path.join(top, f))]
            if not command or not targets:
                section("%s (%s)" % (key, command or value),
                        "skipped: no touched file matches")
                continue
            if key == "tidyCmd":
                run_tidy(top, key, command, targets, added, failures)
                continue
            line = command + " " + " ".join(shlex.quote(f) for f in targets)
            try:
                code, out, err = kit.run_shell(line, top)
            except OSError as exc:
                code, out, err = 127, "", str(exc)
            section("%s (%s)" % (key, command), out + err)
            if code != 0:
                failures.append("lintCmd '%s' exited %d" % (command, code))
    run_default_linters(top, files, added, failures)


_IMPACT_BLOCK = re.compile(r"<summary>\s*Production impact\s*</summary>",
                           re.I)


def _missing_impact(commits):
    """Returns (commit, matching files) for each commit lacking an impact note.

    A commit lacks one when it touches a file whose name matches a glob of
    reviewkit.impactPaths and its message has no Production impact block. A
    one-line "Production impact: none" does not count: a change with none
    says why in the block. An empty setting lists none.
    """
    globs = [pattern.strip()
             for pattern in kit.config("impactPaths").split(",")
             if pattern.strip()]
    if not globs:
        return []
    lacking = []
    for commit in commits:
        touched = matching(kit.commit_files(commit), globs)
        if touched and not _IMPACT_BLOCK.search(kit.message(commit)):
            lacking.append((commit, touched))
    return lacking


def test_and_code_lines(diff):
    """Returns (test lines, code lines) a diff changes, added plus deleted:
    lines of test files, and lines of every other file but Markdown."""
    tests = code = 0
    for old, new, hunks in kit.sections(diff):
        count = sum(1 for hunk in hunks for line in hunk[4]
                    if line.startswith(("+", "-")))
        if kit.is_test_path(new or old or ""):
            tests += count
        elif not kit.is_markdown(new or old or ""):
            code += count
    return tests, code


def _prose_words(message):
    """Returns the words of a commit message above its first <details> block,
    trailers left out: what a reviewer reads before the collapsed evidence."""
    body, _ = kit.split_message(message)
    words = 0
    for line in body.splitlines():
        if line.lstrip().startswith("<details"):
            break
        words += len(line.split())
    return words


def stamp_key(commits):
    return hashlib.sha256("\n".join(sorted(commits)).encode()).hexdigest()[:16]


def load_stamps(state):
    """Stamps younger than STAMP_MAX_AGE_S."""
    directory = os.path.join(state, "gate_pass")
    if not os.path.isdir(directory):
        return []
    stamps, now = [], time.time()
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as fh:
                stamp = json.load(fh)
        except (OSError, ValueError):
            continue
        if (isinstance(stamp, dict)
                and now - stamp.get("time", 0) < STAMP_MAX_AGE_S):
            stamps.append(stamp)
    return stamps


def run_gate(base_arg):
    try:
        top = kit.root()
        state = kit.state_dir()
        base_ref = kit.resolve_base(base_arg)
        base_commit = kit.merge_base(base_ref)
        head_start = kit.rev_parse("HEAD")
        commits = kit.stack_commits(base_commit, head_start)
        max_lines = kit.config_int("maxLines")
        hard_max_lines = kit.config_int("hardMaxLines")
        max_test_ratio = kit.config_int("maxTestRatio")
        max_words = kit.config_int("maxWords")
        max_cols = kit.config_int("maxCols")
        churn_limit = kit.config_int("churnLimit")
    except kit.KitError as exc:
        print("gate: cannot read the stack: %s" % exc)
        return 2
    if not commits:
        print("gate: no commits in %s..HEAD (base %s)"
              % (base_commit[:12], base_ref))
        return 2

    failures = []
    fingerprints = {}
    overrides_used = {}
    try:
        section("Stack", "base %s (%s), %d commit(s):\n%s" % (
            base_ref, base_commit[:12], len(commits),
            "\n".join("%s %s" % (c[:12], kit.subject(kit.message(c)))
                      for c in commits)))

        status = kit.git("status", "--porcelain=v1", "-z",
                         "--untracked-files=no", "--ignore-submodules=dirty")
        dirty, entries = [], status.split("\0")
        while entries:
            entry = entries.pop(0)
            if len(entry) > 3:
                dirty.append(entry[3:])
                if entry[0] in "RC":
                    # -z prints a rename's source as its own entry.
                    entries = entries[1:]
        section("Work tree", "\n".join(dirty) or "clean")
        if dirty:
            failures.append("tracked files differ from HEAD (%s): commit or "
                            "stash them, so the checks see what is pushed"
                            % ", ".join(dirty[:10]))

        size_warnings, word_warnings = [], []
        for commit in commits:
            short = commit[:12]
            msg = kit.message(commit)
            fp = kit.fingerprint_of(commit)
            fingerprints[commit] = fp
            problems = kit.message_problems(msg)
            section("Commit message %s" % short,
                    "\n".join(problems) or "ok")
            failures += ["%s: %s" % (short, p) for p in problems]

            flags, issues, sources = truth_audit.audit(commit, base_commit)
            audit_out = truth_audit.render(flags, issues, sources)
            section("Truth audit %s" % short, audit_out)
            flags = flag_lines(audit_out)
            if flags:
                path = os.path.join(state, "truth_overrides", fp + ".txt")
                reasons = override_reasons(path)
                for flag in flags:
                    if flag in reasons:
                        print("OVERRIDDEN %s :: %s" % (flag, reasons[flag]))
                        overrides_used.setdefault(commit, []).append(
                            "%s :: %s" % (flag, reasons[flag]))
                open_flags = [f for f in flags if f not in reasons]
                if open_flags:
                    failures.append(
                        "%s: truth audit flags %s: fix each; for a false "
                        "positive add the exact flag line, ' :: ' and a "
                        "reason of %d+ characters to %s"
                        % (short, " | ".join(open_flags),
                           kit.MIN_REASON_CHARS, path))

            # Third-party and generated files are out of the size limits
            # too: a re-vendor is one decision, not thousands of lines a
            # reviewer reads, and counting them would force a `Size:` line
            # on every dependency bump.
            diff, vendored_files = kit.split_vendored(kit.commit_diff(commit))
            if vendored_files:
                print("%s: %d third-party or generated file(s) not counted or "
                      "reviewed: %s" % (short, len(vendored_files),
                                        ", ".join(vendored_files[:3])))
            size = kit.changed_line_count(diff)
            if (max_lines > 0 and size > max_lines
                    and not kit.MOVE_ONLY.search(kit.subject(msg))):
                size_warnings.append(
                    "WARNING (not blocking): %s: %d changed lines (soft "
                    "ceiling %d): check it is one problem "
                    "(lenses/common/change_hygiene.md section 1)"
                    % (short, size, max_lines))
            if (hard_max_lines > 0 and size > hard_max_lines
                    and not kit.MOVE_ONLY.search(kit.subject(msg))
                    and not SIZE_LINE.search(msg)):
                failures.append(
                    "%s: %d changed lines (limit %d): split it, or add a "
                    "'Size:' line to the message telling the reviewer why it "
                    "stays whole (lenses/common/change_hygiene.md section 1)"
                    % (short, size, hard_max_lines))
            tests, code = test_and_code_lines(diff)
            if (max_test_ratio > 0 and code and tests > max_test_ratio * code
                    and not kit.MOVE_ONLY.search(kit.subject(msg))):
                failures.append(
                    "%s: %d test lines vs %d code lines (limit %dx): cut "
                    "duplicate cases, keeping the ones a mutation check needs "
                    "(lenses/common/change_hygiene.md section 1)"
                    % (short, tests, code, max_test_ratio))
            words = _prose_words(msg)
            if max_words > 0 and words > max_words:
                word_warnings.append(
                    "WARNING (not blocking): %s: %d words of message prose "
                    "above the first <details> block (soft ceiling %d): cut "
                    "what the diff already says and collapse evidence "
                    "(lenses/common/change_hygiene.md section 3)"
                    % (short, words, max_words))

            section("Code-quality sweep %s (not blocking)" % short,
                    cq_sweep.render(cq_sweep.sweep_commit(commit, max_lines,
                                                          max_cols)))

        section("Size (not blocking)", "\n".join(size_warnings) or "ok")
        section("Description length (not blocking)",
                "\n".join(word_warnings) or "ok")

        files = kit.changed_files(base_commit, head_start)
        duplicates = []
        for path in files:
            if not path.endswith(".py"):
                continue
            for name, lines in duplicate_definitions(
                    kit.file_text(head_start, path) or ""):
                duplicates.append(
                    "%s defines %s at lines %s; Python keeps the last, so an "
                    "edit to an earlier copy does nothing: keep one"
                    % (path, name, ", ".join(str(line) for line in lines)))
        section("Python duplicate definitions", "\n".join(duplicates) or "ok")
        failures += duplicates
        code_files = {}
        for path in files:
            if (path.endswith(".proto") or kit.is_markdown(path)
                    or kit.is_test_path(path)):
                continue
            text = kit.file_text(head_start, path)
            if text is not None:
                code_files[path] = text
        dead = []
        for commit in commits:
            for path, _, value in added_proto_enums(kit.commit_diff(commit)):
                if not has_real_use(value, code_files):
                    dead.append("%s: proto enum value %s (%s) is used nowhere "
                                "in the stack's code, or only in ==/!= "
                                "comparisons and case labels: drop it or add "
                                "the code that sets it"
                                % (commit[:12], value, path))
        section("Proto enum values", "\n".join(dead) or "ok")
        failures += dead

        try:
            order, titles, stack = stack_churn.read_stack(base_commit,
                                                          head_start)
            pairs, added_counts = stack_churn.churn(stack)
            counts = stack_churn.totals(pairs, titles)
            text = stack_churn.report(pairs, added_counts, titles, order,
                                      churn_limit)
            section("Stack churn", text or "none: no commit removes a line "
                    "an earlier commit of the stack added")
            for change in order:
                if counts.get(change, 0) < churn_limit:
                    continue
                # Folding a commit a remote has rewrites history reviewers
                # may have read, which is the author's call, not the gate's.
                if kit.git("for-each-ref", "--count=1", "--contains", change,
                           "refs/remotes").strip():
                    print("WARNING (not blocking): %s removes %d lines that "
                          "earlier commits of the stack added, and a remote "
                          "already has it: fold the edit into the commit that "
                          "added the lines, or say in the review why not"
                          % (change, counts[change]))
                else:
                    failures.append(
                        "%s removes %d lines that earlier commits of the "
                        "stack added (limit %d): fold each edit into the "
                        "commit that introduced the lines, or re-cut the "
                        "stack" % (change, counts[change], churn_limit))
        except stack_churn.NotLinear as exc:
            section("Stack churn", "not checked: %s. Read the stack as one "
                    "diff instead." % exc)

        added = kit.added_lines(kit.range_diff(base_commit, head_start))
        reads, invariants = [], []
        for path, lines in sorted(added.items()):
            if not kit.is_cpp(path) or kit.is_test_path(path):
                continue
            text = kit.file_text(head_start, path)
            if text is None:
                continue
            found_reads, found_invariants = kit.map_index_problems(
                path, text, set(lines))
            reads += found_reads
            invariants += found_invariants
        body = []
        if reads:
            body.append("operator[] reads:\n" + "\n".join(reads))
            failures.append("read through a map's operator[], which inserts "
                            "on a miss: use find(), or at() where the key "
                            "always exists: " + ", ".join(reads))
        if invariants:
            body.append("loop-invariant lookups (hoist each, unless the loop "
                        "inserts into the map; not blocking):\n"
                        + "\n".join(invariants))
        section("C++ map lookups", "\n\n".join(body) or "ok")

        body = "\n".join(
            "WARNING (not blocking): %s touches %s and has no 'Production "
            "impact' block (a change with none says why in it) "
            "(lenses/common/change_hygiene.md section 3)"
            % (commit[:12], ", ".join(touched))
            for commit, touched in _missing_impact(commits))
        body = body or "ok"
        section("Production impact (not blocking)", body)

        run_commands(top, files, added, failures)

        if kit.config("reviewCmd").strip():
            corpus = kit.stack_corpus(base_commit, head_start)
            notes = []
            for commit in commits:
                short, fp = commit[:12], fingerprints[commit]
                path = os.path.join(state, "reviews", fp + ".md")
                problem = kit.saved_report_problem(path, fp)
                if problem == "missing":
                    failures.append("%s: no AI review for this message and "
                                    "patch (%s missing): run local_review.py"
                                    % (short, path))
                    continue
                if problem:
                    failures.append("%s: review report %s is %s: run "
                                    "local_review.py (it replaces the file)"
                                    % (short, path, problem))
                    continue
                with open(path, encoding="utf-8", errors="replace") as fh:
                    report = fh.read()
                open_ids = kit.open_findings(report)
                if open_ids:
                    failures.append("%s: review report %s has open findings "
                                    "%s: fix them and re-run local_review.py,"
                                    " or move each under '## Declined' with "
                                    "the reason" % (short, path,
                                                    ", ".join(open_ids)))
                for problem in declined_problems(report, corpus):
                    failures.append("%s: review report %s: %s"
                                    % (short, path, problem))
                notes.append("%s: %s" % (short, path))
            section("AI review", "\n".join(notes) or "no usable report")
        else:
            section("AI review", "NOTE: no reviewCmd configured; the AI "
                    "review pass was skipped")
    except kit.KitError as exc:
        failures.append("a check could not run (%s); re-run" % exc)

    print("\n######## Gate")
    try:
        head_end = kit.rev_parse("HEAD")
    except kit.KitError:
        head_end = None
    if head_end != head_start:
        failures.append("HEAD moved while the gate ran (%s -> %s): re-run it"
                        % (head_start[:12], (head_end or "?")[:12]))
    if failures:
        for failure in failures:
            print("FAIL: %s" % failure)
        print("Push blocked.")
        return 1
    stamp = {
        "time": int(time.time()),
        "base": base_ref,
        "base_commit": base_commit,
        "head": head_start,
        "commits": {c: fingerprints[c] for c in commits},
        "truth_audit_overrides": overrides_used,
    }
    path = os.path.join(state, "gate_pass", stamp_key(commits) + ".json")
    kit.write_atomic(path, json.dumps(stamp, indent=1, sort_keys=True) + "\n")
    print("PASS on the mechanical checks, recorded in %s. The pre-push hook "
          "accepts these exact commits for 7 days." % path)
    print("Still to do by hand: verify the manual checklist each truth audit "
          "printed above, sentence by sentence.")
    return 0


def published_history():
    """(rev-list arguments naming history that needs no gate pass, whether
    this is the repository's first push)."""
    # Commits a remote already has are published, whoever wrote them: a fork
    # workflow fetches the mainline from one remote and pushes to another.
    if kit.git("for-each-ref", "--count=1", "refs/remotes").strip():
        return ["--remotes"], False
    # Before anything was pushed or fetched there is no mainline to measure
    # a stack from, so gate.py cannot stamp the base branch's own commits
    # and its first push could never pass.
    return [kit.resolve_base()], True


def check_push(remote_name, stdin_text):
    """Exit code of the pre-push check for git's stdin lines."""
    try:
        pushed = []
        published = None
        for line in stdin_text.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            local_ref, local_hash, remote_ref = parts[:3]
            branch = (local_ref.startswith("refs/heads/")
                      or remote_ref.startswith("refs/heads/"))
            if not branch or ZERO_HASH.match(local_hash):
                continue
            if published is None:
                published, first_push = published_history()
                if first_push:
                    print("review-kit pre-push: first push (to %s): no "
                          "remote-tracking branch exists yet, so commits on "
                          "%s are not checked." % (remote_name, published[0]))
            out = kit.git("rev-list", local_hash, "--not",
                          *published)
            for commit in out.split():
                if commit not in pushed:
                    pushed.append(commit)
        if not pushed:
            return 0
        state = kit.state_dir()
        msg_problems = {}
        for commit in pushed:
            problems = kit.message_problems(kit.message(commit))
            if problems:
                msg_problems[commit] = problems
    except kit.KitError as exc:
        print("review-kit pre-push: cannot check the push: %s" % exc)
        return 1
    stamps = load_stamps(state)
    wanted = set(pushed)
    covered = next((stamp["commits"] for stamp in stamps
                    if wanted <= set(stamp.get("commits") or {})), None)
    if covered and not msg_problems:
        # local_review.py counts review rounds from the last pushed version.
        for commit in wanted:
            fp = covered[commit]
            kit.write_atomic(os.path.join(state, "pushed", fp), "")
        return 0
    stamped = set()
    for stamp in stamps:
        stamped |= set(stamp.get("commits") or {})
    print("review-kit pre-push: push blocked.")
    if not covered:
        missing = [commit for commit in pushed if commit not in stamped]
        if missing:
            print("No gate pass from the last 7 days covers these commits:")
            for commit in missing:
                print("  %s %s" % (commit[:12],
                                   kit.subject(kit.message(commit))))
        else:
            print("Each commit was gated, but no single gate pass covers "
                  "all of them; gate the whole stack at once.")
    for commit, problems in msg_problems.items():
        for problem in problems:
            print("  %s: %s" % (commit[:12], problem))
    print("Run %s from the branch you push, fix what it reports, and push "
          "again." % os.path.join(kit.SCRIPTS_DIR, "gate.py"))
    return 1


def main(argv):
    parser = argparse.ArgumentParser(
        description="Pre-push gate over merge-base..HEAD.")
    parser.add_argument("--base",
                        help="mainline ref (default: reviewkit.base)")
    parser.add_argument("--check-push", nargs=2,
                        metavar=("REMOTE_NAME", "REMOTE_URL"))
    args = parser.parse_args(argv)
    if args.check_push:
        return check_push(args.check_push[0], sys.stdin.read())
    try:
        return run_gate(args.base)
    except subprocess.SubprocessError as exc:
        print("gate: %s" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
