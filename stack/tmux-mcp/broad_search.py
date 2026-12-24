"""Find searches through a whole home folder or drive in a shell command.

An agent that runs "grep -r x ~" waits for hours while it reads every file on
the drives mounted there. This is a hint for agents, not a safeguard: it
allows what it cannot read, such as a search inside a script.
"""

import os
import re
import shlex

# Options that take the next word as their value.
_VALUES = {
    "grep": "ABCDdefm",
    "rg": "ABCEMTdefgjmrt",
    "fd": "EScdejtxX",
}
_LONG_VALUES = {
    "grep": frozenset((
        "--after-context", "--before-context", "--context", "--exclude",
        "--exclude-dir", "--file", "--include", "--max-count", "--regexp")),
    "rg": frozenset((
        "--after-context", "--before-context", "--color", "--context",
        "--file", "--glob", "--iglob", "--max-count", "--max-depth",
        "--regexp", "--threads", "--type", "--type-not")),
    "fd": frozenset((
        "--color", "--exclude", "--extension", "--max-depth", "--threads",
        "--type")),
}
_NAMES = {"egrep": "grep", "fgrep": "grep", "zgrep": "grep",
          "ugrep": "grep", "fdfind": "fd"}
# Words that may stand before a command's name.
_BEFORE = frozenset((
    "!", "{", "builtin", "command", "do", "elif", "else", "env", "exec",
    "if", "ionice", "nice", "nohup", "setsid", "stdbuf", "sudo", "then",
    "time", "timeout", "until", "while"))
_SHELLS = frozenset(("bash", "dash", "sh", "zsh"))
_SEPARATORS = ";|&()\n`"
# "<div>" is a pattern to search for, not a redirection.
_REDIRECTION = re.compile(r"\d*(?:[<>]{1,2}|>\|)([^<>]*)")
# A find that goes no deeper than this is quick anywhere.
_SHALLOW = 3


def find(command, folder=None):
    """Return the folder that a search in command is too broad for, or None.

    folder is where the command starts; None means that it is not known.
    """
    # What follows is a file's text, which may well mention such a search.
    command = command.split("<<", 1)[0].replace("\\\n", " ")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:  # An open quote.
        return None
    words = []
    outside = []  # The folder outside each open parenthesis.
    piped = False
    for token in [*tokens, ";"]:
        if token.strip(_SEPARATORS):
            words.append(token)
            continue
        ended = bool(words)
        words = _bare(words)
        if words and words[0] == "cd":
            folder = _resolve(words[1] if words[1:] else "~", folder)
        elif words:
            broad = _check(words, folder, piped)
            if broad:
                return broad
        words = []
        if ended or token.strip("\n("):  # A pipe may end its line.
            after = token.lstrip(")`")
            piped = after.startswith("|") and not after.startswith("||")
        for character in token:
            if character == "(":
                outside.append(folder)
            elif character == ")" and outside:
                folder = outside.pop()
    return None


def _bare(words):
    """Return words without redirections and what precedes the command."""
    kept = []
    skip = False
    for word in words:
        redirection = _REDIRECTION.fullmatch(word)
        if skip:
            skip = False
        elif redirection:
            skip = not redirection[1]  # The file is the next word.
        else:
            kept.append(word)
    wrapped = False
    while kept:
        if kept[0] in _BEFORE:
            wrapped = True
        elif not (re.match(r"\w+=", kept[0]) or wrapped and re.match(
                r"-|\d+(\.\d+)?[smhd]?$", kept[0])):
            break
        kept.pop(0)
    return kept


def _check(words, folder, piped):
    """Return the broad folder that one simple command searches, or None.

    piped is whether it reads another command's output.
    """
    name = os.path.basename(words[0])
    name = _NAMES.get(name, name)
    if name in _SHELLS:
        for flag, script in zip(words[1:], words[2:]):
            if re.match(r"-\w*c$", flag):
                return find(script, folder)
    if name == "find":
        paths = _find_paths(words[1:])
    elif name in _VALUES:
        paths = _grep_paths(name, words[1:])
        if not paths and piped and name == "rg" and "--files" not in words:
            paths = None  # It searches what it reads.
    else:
        paths = None
    if paths is None:
        return None
    for path in paths or ["."]:
        path = _resolve(path, folder)
        if path and _is_broad(path):
            return path
    return None


def _find_paths(words):
    """Return the paths that find is given, None if it stays shallow."""
    for option, value in zip(words, words[1:]):
        if (option == "-maxdepth" and value.isdigit()
                and int(value) <= _SHALLOW):
            return None
    paths = []
    for word in words:
        if word in ("-H", "-L", "-P"):
            continue
        if word.startswith(("-", "!")):
            break
        paths.append(word)
    return paths


def _grep_paths(name, words):
    """Return the paths that a grep-like tool is given.

    None if it does not search folders.
    """
    recursive = name != "grep"
    pattern = False  # Whether an option gave it.
    others = []
    words = iter(words)
    for word in words:
        if word == "--":
            others.extend(words)
        elif word.startswith("--"):
            option, _, value = word.partition("=")
            recursive |= option in ("--recursive", "--dereference-recursive")
            pattern |= option in ("--regexp", "--file", "--files")
            if not value and option in _LONG_VALUES[name]:
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            for index, letter in enumerate(word[1:], 2):
                if name == "grep" and letter in "rR":
                    recursive = True
                if letter in _VALUES[name]:
                    pattern |= name != "fd" and letter in "ef"
                    value = word[index:] or next(words, None)
                    recursive |= (name == "grep" and letter == "d"
                                  and value == "recurse")
                    break
        else:
            others.append(word)
    if not recursive:
        return None
    return others if pattern else others[1:]


def _resolve(path, folder):
    """Return path as an absolute one, None when that is not known."""
    home = os.path.expanduser("~")
    path = re.sub(r"^\$(HOME\b|\{HOME\})", lambda _: home, path)
    path = os.path.expanduser(path)
    path = re.sub(r"(?<=/)\*+/?$", "", path)  # All in a folder is the folder.
    if path == "*":
        path = "."
    if not os.path.isabs(path):
        if folder is None:
            return None
        path = os.path.join(folder, path)
    return os.path.realpath(path)


def _is_broad(path):
    """Return whether path is a home folder, a drive or above one."""
    home = os.path.realpath(os.path.expanduser("~"))
    return (os.path.commonpath((path, home)) == path
            or path in ("/media", "/mnt")
            or os.path.dirname(path) in ("/media", "/mnt"))
