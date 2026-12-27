#!/usr/bin/env python3
"""Renders the Claude planner profiles from orchestrator.md.in.

The per-planner values are in planners.json.

python3 render.py host|code-server OUTPUT_DIR [--check]
"""

import argparse
import json
import pathlib
import string
import sys

_BASE_DIR = pathlib.Path(__file__).resolve().parent
_TEMPLATE_PATH = _BASE_DIR / "orchestrator.md.in"
_PLANNERS_PATH = _BASE_DIR / "planners.json"

# The one paragraph that differs by target: code-server has no Jupyter server
# of its own, so its notebook work and host Python go to the implementers.
_NOTEBOOK_SENTENCES = {
    "host": (
        "You have no notebook tools. Hand notebooks, and Python that needs "
        "the Jupyter server, to an implementer subagent: those have the "
        "jupyter tools."
    ),
    "code-server": (
        "You have no notebook tools. Hand notebooks, and Python that must "
        "run on the host, to an implementer subagent: those have the "
        "jupyter tools."
    ),
}


def render_profiles(target):
    """Returns {file name: text} of every planner profile for target.

    target is a key of _NOTEBOOK_SENTENCES. A missing template or
    planners.json raises OSError, a missing key KeyError, and bad UTF-8, JSON
    or template syntax ValueError. main does not catch them: the checked-in
    inputs are the only ones render.py reads.
    """
    template = string.Template(_TEMPLATE_PATH.read_text(encoding="utf-8"))
    data = json.loads(_PLANNERS_PATH.read_text(encoding="utf-8"))
    tools = data["tools"]
    notebook = _NOTEBOOK_SENTENCES[target]
    return {
        f"orchestrator-{name}.md": template.substitute(
            name=name, tools=tools, model=spec["model"],
            description=spec["description"], agents=spec["agents"],
            intro=spec["intro"], workers=spec["workers"],
            delegation=spec["delegation"],
            notebook=notebook)
        for name, spec in data["planners"].items()
    }


def _check_profiles(output_dir, rendered):
    """Returns True when every rendered file is in output_dir, byte for byte.

    Returns False otherwise, after printing "missing:" or "stale:" and the
    path to stderr for each file that is not, so the caller sees every
    difference, not the first. An unreadable file raises OSError.
    """
    clean = True
    for filename, expected in rendered.items():
        path = output_dir / filename
        if not path.is_file():
            print(f"missing: {path}", file=sys.stderr)
            clean = False
        elif path.read_bytes() != expected.encode("utf-8"):
            print(f"stale: {path}", file=sys.stderr)
            clean = False
    return clean


def _write_profiles(output_dir, rendered):
    """Writes the rendered files into output_dir, leaving other files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    for filename, content in rendered.items():
        (output_dir / filename).write_bytes(content.encode("utf-8"))


def _build_parser():
    """Returns the argument parser of main."""
    parser = argparse.ArgumentParser(
        description="Render Claude planner profiles for host or code-server.")
    parser.add_argument("target", choices=tuple(_NOTEBOOK_SENTENCES),
                        help="Where the profiles will be installed.")
    parser.add_argument("output_dir", type=pathlib.Path,
                        help="Directory to write or check.")
    parser.add_argument("--check", action="store_true",
                        help="Check the profiles are up to date, "
                        "without writing.")
    return parser


def main(argv=None):
    """Writes the profiles, or with --check compares them; returns the code.

    The code is 0 when written or all up to date, and 1 when --check finds a
    missing or stale file.
    """
    args = _build_parser().parse_args(argv)
    rendered = render_profiles(args.target)
    if args.check:
        return 0 if _check_profiles(args.output_dir, rendered) else 1
    _write_profiles(args.output_dir, rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
