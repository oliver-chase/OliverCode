"""Launcher command `board`: the job that reads a story body for its fit, under one name (#676).

`olivercode board fit` runs the module that owns the job: `fit` adds a Related line to a story body and names Files area paths
missing from main. It takes the flags its module documents.
"""

from __future__ import annotations

from lib import intake

USAGE = "Usage: olivercode board fit [FLAGS]   (fit takes BODY_FILE --title TITLE --config FILE)"


def command_board(argv: list[str]) -> int:
    if argv[:1] != ["fit"]:
        print(USAGE)
        return 1
    return intake.command_fit(argv[1:])
