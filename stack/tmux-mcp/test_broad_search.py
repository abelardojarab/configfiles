"""Tests for broad_search; test_server.py says how to run them."""

import os
import unittest
from unittest import mock

import broad_search

_HOME = "/home/someone"
_WORK = _HOME + "/workspace"


class FindTest(unittest.TestCase):
    """Which commands count as a search through everything."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"HOME": _HOME}))

    def test_a_search_through_everything_is_found(self):
        for command, broad in (
                ('grep -ril "firecrawl" ~ /etc 2>/dev/null | head -50', _HOME),
                ("grep -r x /", "/"),
                ("grep -R x /home/", "/home"),
                ("grep x -rn $HOME", _HOME),
                ('grep -r x "${HOME}/"', _HOME),
                ("grep --recursive --include '*.py' x ~", _HOME),
                ("grep -r -A 3 x ~", _HOME),
                ("grep -re x ~", _HOME),
                ("grep -d recurse x ~", _HOME),
                ("grep -r x ~/*", _HOME),
                ("grep -r x src ~/workspace/..", _HOME),
                ("cd ~ && grep -r x .", _HOME),
                ("cd && grep -r x 2>/dev/null", _HOME),
                ("cd /media/disk3; rg x", "/media/disk3"),
                ("rg -t py x ~", _HOME),
                ("rg --files ~", _HOME),
                ("fd x ~", _HOME),
                ("find / -name x", "/"),
                ("find -L ~ -type f", _HOME),
                ("find /media/disk3 -maxdepth 9 -name x", "/media/disk3"),
                ("sudo timeout 60 nice -n 10 grep -r x /media", "/media"),
                ("LC_ALL=C grep -r x ~", _HOME),
                ("bash -lc 'grep -r x ~'", _HOME),
                ("n=$(grep -r x ~ | wc -l)", _HOME),
                ("if true; then grep -r x ~; fi", _HOME),
                ("ls\ngrep -r x \\\n  ~", _HOME),
                ("ls # all\ngrep -r x ~", _HOME),
                ("/usr/bin/grep -r x ~", _HOME),
                ("egrep -r x ~", _HOME), ("fgrep -r x ~", _HOME),
                ("zgrep -r x ~", _HOME), ("ugrep -r x ~", _HOME),
                ("fdfind x ~", _HOME),
                ("grep -r --color x ~", _HOME),
                ("fd --glob '*.py' ~", _HOME),
                ("grep -r '<div>' ~", _HOME),
                ("grep -r -- -x ~", _HOME),
                ("find ~ -maxdepth 4 -name x", _HOME),
                ("cd ~ && find -name x", _HOME),
                ("cd ~ && grep -r x > /tmp/out", _HOME),
                ("cd ~ && grep -r x *", _HOME),
                ("cd ~ && grep --recursive --include '*.py' x", _HOME),
                ("cd ~ && rg -d 9 x", _HOME),
                ("cd ~ && ls | rg --files", _HOME),
                ("cd ~ && ls | rg x ~", _HOME),
                ("cd ~ && ls | grep -r x", _HOME),
                ("cd ~ && ls || rg x", _HOME),
                ("cd ~ && ls | wc; rg x", _HOME),
                ("cd ~ && ls | wc\nrg x", _HOME),
                ("cd ~ && (ls)||rg x", _HOME),
                ("case x in a) grep -r x ~;; esac", _HOME),
                ("grep -r 2>/dev/null x ~", _HOME),
                ("echo `grep -r x ~`", _HOME),
                ("grep -r --include=*.py x ~", _HOME),
                ("grep -r -A3 x ~", _HOME), ("grep -r - ~", _HOME),
                ("cd ~ && find ! -name x", _HOME),
                ("find ~ -maxdepth x -name y", _HOME),
                ("cd ~ && (cd ~/workspace && ls) && grep -r x .", _HOME)):
            with self.subTest(command):
                self.assertEqual(broad_search.find(command, _WORK), broad)

    def test_other_commands_are_allowed(self):
        for command in (
                "", "ls -R ~", "npm run dev", "python3 -m http.server",
                "grep x ~/.bashrc", "grep -n x /etc/fstab",
                "grep -r x", "grep -r x .", "grep -r / src",
                "grep -r x ~/containers/librechat", "grep -r ~ src",
                "rg x ~/workspace/configfiles", "rg x /media/disk3/a",
                "find . -name x", "find ~ -maxdepth 2 -name x",
                "find ~/containers -name x", "ps aux | grep -i x",
                "echo 'grep -r x ~'", "git commit -m 'no grep -r x ~'",
                "cat > a.sh <<'EOF'\ngrep -r x ~\nEOF",
                "grep -r x src > ~/out", "echo 'open",
                "find ~ -maxdepth 3 -name x", "find src -name ~",
                "grep -r x --exclude-dir ~ src", "fd -e py / src",
                "cd ~ && grep -r --color x ~/containers/librechat",
                "cd ~ && fd --glob '*.py' ~/containers/librechat",
                "cd ~ && grep -r '<div>' ~/containers/librechat",
                "cd ~ && ls | rg x", "cd ~ && ls |\nrg x",
                "cd ~ && ls | \nrg x", "cd ~ && ls | (rg x)",
                "cd ~ && (ls) | rg x", "cd ~ && (ls)|rg x",
                "cd ~ && echo `ls`|rg x",
                "grep -d skip x ~", "5 grep -r x ~",
                "(cd ~ && ls) && grep -r x .", "n=$(cd ~ && ls) && rg x"):
            with self.subTest(command):
                self.assertIsNone(broad_search.find(command, _WORK))

    def test_a_relative_path_from_an_unknown_folder_is_allowed(self):
        self.assertIsNone(broad_search.find("grep -r x ."))
        self.assertEqual(broad_search.find("grep -r x ~"), _HOME)


if __name__ == "__main__":
    unittest.main()
