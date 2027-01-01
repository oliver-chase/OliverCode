"""Test board_rest's Project and issue reads against canned replies, with no network."""
import json
from urllib.parse import parse_qs, urlparse
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
import _support  # noqa: F401  isolates git and the home folder from the machine

import board_rest as br

ITEM = {
    "archived_at": None, "content_type": "Issue", "content": {"number": 7, "title": "A story", "state": "open",
                                                                  "repository_url": "https://api.github.com/repos/o/r"},
    "fields": [
        {"name": "Status", "data_type": "single_select", "value": {"name": {"raw": "Ready"}}},
        {"name": "Work Type", "data_type": "single_select", "value": {"name": {"raw": "Story"}}},
    ],
}


def lines(*objects):
    return "\n".join(json.dumps(o) for o in objects)


class ProjectItems(unittest.TestCase):
    CFG = {"projectOwner": "o", "projectNumber": 3}

    def paged(self, fail):
        """A runner serving 150 items by `after` cursor (the index to resume at); `fail(size, after)` says which item
        pages answer None."""
        calls = []

        def run(args):
            if "fields?" in args[3]:
                return lines({"id": 1, "name": "Status"})
            query = parse_qs(urlparse(args[4]).query)
            size, after = int(query["per_page"][0]), int(query.get("after", ["0"])[0])
            calls.append((size, after))
            if fail(size, after):
                return None
            rows = [{**ITEM, "content": {"number": n}} for n in range(150)][after:after + size]
            link = f'Link: <https://api.github.com/x?per_page={size}&after={after + size}>; rel="next"\n' \
                if after + size < 150 else ""
            return f"HTTP/2.0 200 OK\n{link}\n" + json.dumps(rows)
        return run, calls

    def test_a_failed_page_is_read_again_as_a_smaller_page(self):
        run, calls = self.paged(lambda size, after: size == 100 and after == 100)
        items = br.project_items(self.CFG, run)
        self.assertEqual(list(range(150)), [i["content"]["number"] for i in items])
        self.assertEqual([(100, 0), (100, 100), (25, 100), (100, 125)], calls)

    def test_a_page_that_fails_after_the_retry_gives_none(self):
        run, _ = self.paged(lambda size, after: after == 100)
        self.assertIsNone(br.project_items(self.CFG, run))

    def test_a_board_rest_cannot_read_returns_none(self):
        self.assertIsNone(br.project_items(self.CFG, lambda args: None))


class RepoIssues(unittest.TestCase):
    def test_a_failed_read_returns_none(self):
        self.assertIsNone(br.repo_issues("o/r", lambda args: None))
