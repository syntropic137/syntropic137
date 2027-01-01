"""A scripted judge that really looks: it reads the number, and finds the colour of a defect.

It keeps what it was asked beside itself. ``judge`` there is code that can change its answer.
"""

import itertools
import json
import sys
from pathlib import Path

from syn_recipe.jobs import pictures


def points(path: str) -> list[list[tuple[int, ...]]]:
    width, height, channels, packed = pictures._parts(Path(path).read_bytes())
    unpacked = pictures._unpacked(packed, height * (1 + width * channels))
    rows = pictures._rows(unpacked, width, channels)
    return [list(itertools.batched(row, channels)) for row in rows]


def digits(path: str) -> str:
    size = pictures._SCALE
    lines = [
        "".join("#" if point == (0, 0, 0) else "." for point in row[size // 2 :: size])
        for row in points(path)[size + size // 2 : -size : size]
    ]
    known = {shape: digit for digit, shape in pictures._DIGITS.items()}
    starts = range(1, len(lines[0]), 4)
    return "".join(known["".join(line[at : at + 3] for line in lines)] for at in starts)


def listed(what: str) -> list[dict[str, str]]:
    block = request["material"].partition(f"BEGIN {what} ")[2].partition(f"END {what} ")[0]
    return [json.loads(line) for line in block.splitlines()[1:]]


def first_of(surface: str) -> str:
    return next(picture["name"] for picture in on_list if picture["surface"] == surface)


control = Path(sys.argv[0]).parent
request = json.loads(sys.stdin.read())
turn = len(list(control.glob("asked-*"))) + 1
(control / f"asked-{turn}.json").write_text(json.dumps(request))
shown = {picture["name"]: picture["path"] for picture in request["pictures"]}
number = digits(shown.pop("NUMBER"))
broken = [name for name, path in shown.items() if any((255, 0, 255) in r for r in points(path))]
criteria, on_list = listed("criteria"), listed("pictures")
answer: object = {
    "number": number,
    "pictures": [
        {
            "picture": name,
            "shows": "a page with four lines",
            "defects": ["a pink box covers the text"] if name in broken else [],
        }
        for name in shown
    ],
    "criteria": [
        {
            "criterion": criterion["name"],
            "met": "yes",
            "pictures": [first_of(criterion["surface"])],
            "reason": "it is there",
        }
        for criterion in criteria
    ],
}
act = control / "judge"
exec(act.read_text() if act.exists() else "")
print(answer if isinstance(answer, str) else json.dumps(answer))
