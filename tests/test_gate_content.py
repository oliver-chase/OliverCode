"""The PII gate of the pre-commit hook."""

from test_precommit_gates import GateHarness, setUpModule, tearDownModule  # noqa: F401
__all__ = ["setUpModule", "tearDownModule"]  # unittest runs them from this module


class TestGate2PII(GateHarness):
    def test_a_home_path_or_an_email_blocks_in_a_script_or_a_test_file(self):
        # built so this file holds no real-looking value
        for path, text in (("run.sh", "cd /Users/someone/projects\n"), ("run.sh", "cd /home/someone/projects\n"),
                           ("run.sh", "NOTIFY=person@example.com\n"), ("run.sh", "NOTIFY=buyer@shop.test\n"),
                           ("tests/test_real.py", "HOME = '/" + "Users/janedoe/code'\n"),
                           ("tests/test_real.py", "OWNER = 'jane.doe@" + "corp.test.org'\n")):
            with self.subTest(path=path, text=text):
                self.stage(path, text)
                out = self.assertBlocked("gate 2").stdout
                self.assertIn(f"  {path}:1\n", out)
                self.assertNotIn(text.split()[-1].split("=")[-1], out)  # the address or path is not printed

    def test_placeholders_pass_in_a_test_file_and_an_angle_bracket_path_in_a_script(self):
        for path, text in (("run.sh", "cd <vault-root>/projects\n"),
                           ("tests/test_fixture.py", "EMAIL = 't@example.com'\nHOME = '/Users/someone/code'\nREMOTE = 'git@github.com:o/r.git'\nBUYER = 'buyer@shop.test'\n")):
            with self.subTest(path=path):
                self.stage(path, text)
                self.assertAllowed()
