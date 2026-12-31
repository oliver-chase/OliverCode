#!/usr/bin/env python3
"""The merge driver a rebase uses for docs/SYSTEM-MAP.md, where one table row is one long line, so git alone refuses two stories that edit different sentences of a row.
It merges sentence by sentence and exits 1 with git's own conflict when both sides changed the same or a neighboring one. `gitfiles.rebase` names it, called as OURS BASE THEIRS."""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CUT = "\x01\n"  # marks a line break this driver made, so joining removes no break of the file's own


def merge(ours: Path, base: Path, theirs: Path) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        parts = [Path(tmp) / name for name in ("ours", "base", "theirs")]
        for part, source in zip(parts, (ours, base, theirs)):
            part.write_text(re.sub(r"(?<=[.;,|:] )(?=\S)", CUT, source.read_text(encoding="utf-8")), encoding="utf-8")
        done = subprocess.run(["git", "merge-file", "-p", *map(str, parts)], capture_output=True)
    if done.returncode:
        return int(subprocess.run(["git", "merge-file", str(ours), str(base), str(theirs)]).returncode != 0)
    ours.write_text(done.stdout.decode("utf-8").replace(CUT, ""), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(merge(*map(Path, sys.argv[1:4])))
