"""`olivercode board` sends fit to the module that owns it, and a removed job prints the usage (#676, #1772)."""

import sys
import unittest
from unittest import mock

from _support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_board  # noqa: E402


class TestBoardCommand(unittest.TestCase):
    def test_board_fit_gets_its_own_flags(self):
        with mock.patch.object(cmd_board.intake, "command_fit", return_value=7) as run:
            self.assertEqual(cmd_board.command_board(["fit", "--schedule"]), 7)
        run.assert_called_once_with(["--schedule"])

    def test_an_unknown_or_removed_job_prints_the_usage(self):
        for argv in ([], ["sync"], ["sweep"], ["groom"]):
            with mock.patch("builtins.print") as out:
                self.assertEqual(cmd_board.command_board(argv), 1)
            out.assert_called_once_with(cmd_board.USAGE)
