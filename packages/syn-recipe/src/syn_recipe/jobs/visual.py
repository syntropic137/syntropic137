"""The visual check at the end of a job: has somebody looked at what this change shows?

Code decides that it is needed, from the changed files and the recipe's list. Code collects the
pictures that the agent was given of exactly the final files, and works out the outcome from what a
judge saw on them. Whatever is missing on the way is UNMEASURED, which is never a pass (ADR-082, D8).
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import Field, TypeAdapter, ValidationError

from syn_recipe.evals.broker import clean
from syn_recipe.evals.trees import GitError, git, printable
from syn_recipe.jobs.broker import Ask
from syn_recipe.jobs.pictures import PictureError, check_png
from syn_recipe.jobs.visual_judge import NoAnswerError, Picture, ask
from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, Strict
from syn_recipe.visual import MOST_CRITERIA, Criterion

if TYPE_CHECKING:
    from collections.abc import Sequence

    from syn_recipe.jobs.broker import Desk, Showing
    from syn_recipe.jobs.files import Kept
    from syn_recipe.jobs.visual_judge import Answer, Judge
    from syn_recipe.runtime.hook_dispatch import JsonObject
    from syn_recipe.visual import Surface, VisualCheck

# Fewer would be hardly more than the screenshots. Which moments they show is up to the tool.
FEWEST_FRAMES = 3
# All that one judge looks at. More is not cut, it is UNMEASURED.
MOST_PICTURES = 40
_MOST_NAMED = 50
_FRAME = re.compile(r"(?P<video>.+)-frame-(?P<number>[0-9]{2})\.png")
_CRITERIA = TypeAdapter(tuple[Criterion, ...])


class Outcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNMEASURED = "UNMEASURED"


@dataclass(frozen=True)
class Brief:
    """What whoever starts the job knows about it. It is read before the agent starts."""

    # What the task wants to be seen.
    criteria: tuple[str, ...] = ()
    judge: Judge | None = None


def read_criteria(file: Path) -> tuple[str, ...]:
    """One in each line."""
    try:
        lines = [line for line in file.read_text().splitlines() if line.strip()]
        criteria = _CRITERIA.validate_python(lines)
    except (OSError, UnicodeDecodeError, ValidationError) as err:
        msg = f"{file} is no list of criteria, one in each line: {err}"
        raise RecipeError(msg) from err
    if not 0 < len(criteria) <= MOST_CRITERIA:
        msg = f"{file} has {len(criteria)} criteria, and needs 1 to {MOST_CRITERIA}"
        raise RecipeError(msg)
    return criteria


# --- What is on record ----------------------------------------------------------------


class SeenPicture(Strict):
    label: str
    surface: str
    kind: Literal["still", "frame"]
    # More than one if the same bytes were returned twice.
    names: tuple[str, ...]
    sha256: str
    # What the judge says. Empty if none was asked, or if it did not answer.
    shows: str = ""
    defects: tuple[str, ...] = ()


class ShownVideo(Strict):
    """Nobody looked at the video itself, but at its frames."""

    surface: str
    name: str
    sha256: str
    frames: int


class Judged(Strict):
    criterion: str
    met: Literal["yes", "no", "cannot-tell"]
    reason: str
    # By their SHA-256.
    pictures: tuple[str, ...]


class JudgedBy(Strict):
    program: str
    sha256: str
    tries: int


class Visual(Strict):
    """``outcome`` is None only if the check is not needed."""

    schema_: Literal["syn137.visual/v1"] = Field(default="syn137.visual/v1", alias="schema")
    needed: bool
    outcome: Outcome | None
    # What the pictures show.
    commit: str | None
    # The changed files that can be seen: the first of them, and how many there are.
    because: tuple[str, ...] = ()
    because_in_all: int = 0
    # Why nothing was measured.
    problems: tuple[str, ...] = ()
    # What the tool itself found wrong while it took the pictures.
    broken_surfaces: tuple[str, ...] = ()
    pictures: tuple[SeenPicture, ...] = ()
    videos: tuple[ShownVideo, ...] = ()
    criteria: tuple[Judged, ...] = ()
    # Calls about the same commit that do not count, because a later one was complete.
    passed_over: int = 0
    judged_by: JudgedBy | None = None

    def as_json(self) -> JsonObject:
        return self.model_dump(mode="json", by_alias=True)


def is_in_the_way(visual: object) -> bool:
    """Whether a job with this ``visual`` in its record cannot count as done."""
    return isinstance(visual, dict) and visual["needed"] and visual["outcome"] != Outcome.PASS


# --- Collecting the pictures ------------------------------------------------------------


@dataclass
class _Found:
    """What there is to look at. ``problems`` says what is missing."""

    place: Path
    desk: Desk
    problems: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    videos: list[ShownVideo] = field(default_factory=list)
    passed_over: int = 0
    # By surface and SHA-256: the same picture is looked at once.
    pictures: dict[tuple[str, str], SeenPicture] = field(default_factory=dict)

    def take(self, surface: str, showings: Sequence[Showing]) -> None:
        """Every complete call counts, so an agent cannot ask again until a defect is gone."""
        why = [self._incomplete(showing) for showing in showings]
        if not showings or why[-1]:
            reason = why[-1] if why else "the agent took no pictures of the final files"
            self.problems.append(f"{surface}: {reason}")
            return
        self.passed_over += len([reason for reason in why if reason])
        for showing, reason in zip(showings, why, strict=True):
            if not reason:
                self._take_call(surface, showing)

    def _incomplete(self, showing: Showing) -> str:
        """Why nothing can be said about this call, or nothing if all of it is there."""
        if showing.outcome not in (ExitClass.PASS, ExitClass.FAIL):
            return f"the tool gave no verdict: {showing.outcome}"
        if showing.returned.refused:
            return f"its files were refused: {showing.returned.refused}"
        lost = [f.name for f in showing.returned.files if f.digest not in self.desk.handed_over]
        return f"the agent did not fetch {lost[0]}" if lost else ""

    def _take_call(self, surface: str, showing: Showing) -> None:
        if showing.outcome is ExitClass.FAIL and surface not in self.broken:
            self.broken.append(surface)
        files = showing.returned.files
        videos = [file for file in files if file.type.startswith("video/")]
        pictures = [file for file in files if file not in videos]
        frames = {file.name: at for file in pictures if (at := _FRAME.fullmatch(file.name))}
        for file in pictures:
            self._take_picture(surface, "frame" if file.name in frames else "still", file)
        if len(frames) == len(pictures):
            self.problems.append(f"{surface}: there is no screenshot")
        self._take_videos(surface, videos, [*frames.values()])

    def _take_videos(
        self, surface: str, videos: Sequence[Kept], frames: Sequence[re.Match[str]]
    ) -> None:
        if not videos:
            self.problems.append(f"{surface}: there is no video")
        for video in videos:
            mine = [int(at["number"]) for at in frames if at["video"] == Path(video.name).stem]
            self._take_video(surface, video, mine)
        for name in {at["video"] for at in frames} - {Path(video.name).stem for video in videos}:
            self.problems.append(f"{surface}: there are frames of {name}, and no such video")

    def _take_video(self, surface: str, video: Kept, numbers: list[int]) -> None:
        # In the order of their names, which begins with 01.
        if numbers != [*range(1, len(numbers) + 1)] or len(numbers) < FEWEST_FRAMES:
            msg = f"{surface}: {video.name} needs {FEWEST_FRAMES} frames or more, from 01 on"
            self.problems.append(msg)
        found = ShownVideo(
            surface=surface, name=video.name, sha256=video.digest, frames=len(numbers)
        )
        self.videos.append(found)

    def _take_picture(self, surface: str, kind: Literal["still", "frame"], file: Kept) -> None:
        known = self.pictures.get((surface, file.digest))
        if known:
            names = tuple(dict.fromkeys((*known.names, file.name)))
            self.pictures[surface, file.digest] = known.model_copy(update={"names": names})
            return
        label = f"P{len(self.pictures) + 1:02}"
        self.pictures[surface, file.digest] = SeenPicture(
            label=label, surface=surface, kind=kind, names=(file.name,), sha256=file.digest
        )
        # Every point is looked at, so nobody may send more and more of them.
        is_too_many = len(self.pictures) > MOST_PICTURES
        if not is_too_many and (problem := self._unreadable(label, file)):
            self.problems.append(f"{surface}: {file.name} {problem}")

    def _unreadable(self, label: str, file: Kept) -> str:
        """Puts the picture where the judge finds it. The bytes are checked again on the way."""
        if file.type != "image/png":
            return "is no PNG, and nobody here can check another picture"
        kept = self.desk.files.find(file.digest)
        if kept is None:
            return "is not the file any more that the agent was given"
        with kept.file as content:
            data = content.read()
        (self.place / f"{label}.png").write_bytes(data)
        try:
            check_png(data)
        except PictureError as err:
            return str(err)
        return ""

    def shown(self) -> list[Picture]:
        kinds = {"still": "a screenshot", "frame": "a moment of a video"}
        return [
            Picture(p.label, f"{kinds[p.kind]} of {p.surface}", self.place / f"{p.label}.png")
            for p in self.pictures.values()
        ]


# --- The check --------------------------------------------------------------------------


@dataclass(frozen=True)
class Ending:
    """A job whose agent has ended, and its final files."""

    desk: Desk
    clone: Path
    base: str
    # None if the files cannot be committed.
    commit: str | None


def _changed(end: Ending, commit: str) -> list[str]:
    how = ("-r", "-z", "--name-only", "--no-renames")
    said = git("diff-tree", *how, end.base, commit, "--", cwd=end.clone)
    return [path for path in said.split("\0") if path]


def _outcome(answer: Answer, broken: Sequence[str]) -> Outcome:
    met = {criterion.met for criterion in answer.criteria}
    if broken or "no" in met or any(picture.defects for picture in answer.pictures):
        return Outcome.FAIL
    return Outcome.UNMEASURED if "cannot-tell" in met else Outcome.PASS


def _collect(check: VisualCheck, end: Ending, surfaces: Sequence[Surface], found: _Found) -> None:
    capture = check.capture
    if capture.tool not in end.desk.grants:
        found.problems.append(f"nobody can take pictures: {capture.tool} is not registered here")
        return
    for surface in surfaces:
        wanted = Ask(capture.tool, capture.operation, ((capture.input, surface.name),))
        about = [s for s in end.desk.showings if (s.ask, s.commit) == (wanted, end.commit)]
        found.take(surface.name, about)
    if len(found.pictures) > MOST_PICTURES:
        found.problems.append(f"there are more than {MOST_PICTURES} pictures, too many for a judge")


def _said(text: str) -> str:
    return clean(text, ())


def _with_answer(visual: Visual, answer: Answer, criteria: dict[str, str], found: _Found) -> Visual:
    seen = {picture.picture: picture for picture in answer.pictures}
    digests = {picture.label: picture.sha256 for picture in found.pictures.values()}
    pictures = tuple(
        picture.model_copy(
            update={
                "shows": _said(seen[picture.label].shows),
                "defects": tuple(map(_said, seen[picture.label].defects)),
            }
        )
        for picture in visual.pictures
    )
    judged = tuple(
        Judged(
            criterion=criteria[met.criterion],
            met=met.met,
            reason=_said(met.reason),
            pictures=tuple(digests[label] for label in met.pictures),
        )
        for met in answer.criteria
    )
    outcome = _outcome(answer, found.broken)
    open_ones = ("the pictures do not show whether every criterion is met",)
    return visual.model_copy(
        update={
            "outcome": outcome,
            "problems": open_ones if outcome is Outcome.UNMEASURED else (),
            "pictures": pictures,
            "criteria": judged,
        }
    )


def _look(
    check: VisualCheck, brief: Brief, end: Ending, seen: Sequence[str], place: Path
) -> Visual:
    surfaces = [s for s in check.surfaces if any(map(s.is_made_of, seen))]
    found = _Found(place, end.desk)
    if unknown := [path for path in seen if not check.has_surface(path)]:
        found.problems.append(f"the recipe names no surface that shows {printable(unknown[0])}")
    _collect(check, end, surfaces, found)
    if not brief.criteria:
        found.problems.append("nobody said what this task wants to be seen")
    if brief.judge is None:
        found.problems.append("no judge was named")
    visual = Visual(
        needed=True,
        outcome=Outcome.UNMEASURED,
        commit=end.commit,
        because=tuple(map(printable, seen[:_MOST_NAMED])),
        because_in_all=len(seen),
        problems=tuple(found.problems),
        broken_surfaces=tuple(found.broken),
        pictures=tuple(found.pictures.values()),
        videos=tuple(found.videos),
        passed_over=found.passed_over,
    )
    # Nobody is asked about a part: the answer could not become a pass, and a judge costs money.
    if found.problems or brief.judge is None:
        return visual
    standing = [f"On {s.name}: {text}" for s in surfaces for text in s.criteria]
    criteria = {f"C{n}": text for n, text in enumerate((*brief.criteria, *standing), start=1)}
    try:
        answer, tries = ask(brief.judge, criteria, found.shown(), place)
    except NoAnswerError as err:
        return visual.model_copy(update={"problems": (str(err),)})
    judge = JudgedBy(program=brief.judge.program.name, sha256=brief.judge.digest, tries=tries)
    return _with_answer(visual, answer, criteria, found).model_copy(update={"judged_by": judge})


def _unmeasured(commit: str | None, why: str) -> Visual:
    return Visual(needed=True, outcome=Outcome.UNMEASURED, commit=commit, problems=(why,))


def look(check: VisualCheck | None, brief: Brief, end: Ending) -> JsonObject | None:
    """None if the recipe says nothing about what can be seen."""
    if check is None:
        return None
    if end.commit is None:
        why = "its files cannot be committed, so nobody knows what changed"
        return _unmeasured(None, why).as_json()
    try:
        seen = check.seen_in(_changed(end, end.commit))
        if not seen:
            return Visual(needed=False, outcome=None, commit=end.commit).as_json()
        if end.desk.broken:
            return _unmeasured(end.commit, "the broker failed").as_json()
        with tempfile.TemporaryDirectory(prefix="visual-") as place:
            return _look(check, brief, end, seen, Path(place)).as_json()
    except (GitError, OSError) as err:
        # The agent's work is done and paid for. That nobody could look at it is no reason to lose it.
        return _unmeasured(end.commit, clean(f"it could not be checked: {err}", ())).as_json()


def shows_only(check: VisualCheck | None) -> tuple[str, str]:
    return (check.capture.tool, check.capture.operation) if check else ("", "")
