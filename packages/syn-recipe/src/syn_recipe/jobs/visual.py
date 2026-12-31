"""The visual check at the end of a job: has somebody looked at what this change shows?

Code decides that it is needed, from the changed files and the recipe's lists. Code collects the
pictures that the agent was given of exactly the final files, and works out the outcome from what a
judge saw on them. A defect is a FAIL, whatever else is missing. Without one, whatever is missing is
UNMEASURED, which is never a pass (ADR-082, D8).
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import Field, TypeAdapter, ValidationError

from syn_recipe.evals.broker import clean
from syn_recipe.evals.trees import GitError, git, printable
from syn_recipe.jobs.broker import Ask
from syn_recipe.jobs.pictures import PictureError, check_png
from syn_recipe.jobs.registry import maker_of
from syn_recipe.jobs.visual_judge import NoAnswerError, Picture, Wanted, ask
from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, Strict
from syn_recipe.visual import FILE, MOST_CRITERIA, Criterion

if TYPE_CHECKING:
    from collections.abc import Sequence

    from syn_recipe.jobs.broker import Desk, Showing
    from syn_recipe.jobs.files import Kept
    from syn_recipe.jobs.visual_judge import Answer, Judge
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.runtime.hook_dispatch import JsonObject
    from syn_recipe.visual import Changed, Surface, VisualCheck

# Fewer would be hardly more than the screenshots. Which moments they show is up to the tool.
FEWEST_FRAMES = 3
# All that one judge looks at. More is not cut, it is UNMEASURED.
MOST_PICTURES = 40
_MOST_NAMED = 50
SHORTEST_CRITERION = 3
_FRAME = re.compile(r"(?P<video>.+)-frame-(?P<number>[0-9]{2})\.png")
_CRITERIA = TypeAdapter(tuple[Criterion, ...])


class Outcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNMEASURED = "UNMEASURED"


@dataclass(frozen=True)
class Brief:
    """What whoever starts the job knows about it. It is read before the agent starts."""

    # What the task wants to be seen. For every surface, or for one: "[name] what".
    criteria: tuple[str, ...] = ()
    judge: Judge | None = None
    agent_maker: str | None = None


def _addressed(criterion: str) -> tuple[str | None, str]:
    if not criterion.startswith("["):
        return None, criterion
    name, _, what = criterion[1:].partition("]")
    return name, what.strip()


def ready(brief: Brief, recipe: RecipeExtensions, agent: str) -> Brief:
    """With what the recipe says, or a refusal while no agent has started yet."""
    if recipe.visual is None:
        return brief
    names = {surface.name for surface in recipe.visual.surfaces}
    for criterion in brief.criteria:
        name, what = _addressed(criterion)
        if name is not None and name not in names:
            msg = f"{criterion!r} names no surface of the recipe, which has {', '.join(sorted(names))}"
            raise RecipeError(msg)
        if len(what) < SHORTEST_CRITERION:
            msg = f"{criterion!r} says nothing that can be looked for"
            raise RecipeError(msg)
    return replace(brief, agent_maker=maker_of(recipe, agent))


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
    surface: str
    criterion: str
    met: Literal["yes", "no", "cannot-tell"]
    reason: str
    # By their SHA-256.
    pictures: tuple[str, ...]


class JudgedBy(Strict):
    program: str
    sha256: str
    tries: int
    # As the operator says, and as the agent's file says. None if it does not.
    maker: str | None
    agent_maker: str | None
    # A model may not see what is wrong with the work of one like it. None if nobody knows.
    same_maker: bool | None


class Visual(Strict):
    """``outcome`` is None only if the check is not needed."""

    schema_: Literal["syn137.visual/v1"] = Field(default="syn137.visual/v1", alias="schema")
    # unknown: at least one changed file is on no list. It is a word, so that nobody reads a no.
    needed: bool | Literal["unknown"]
    outcome: Outcome | None
    # What the pictures show.
    commit: str | None
    # The changed files that can be seen: the first of them, and how many there are.
    because: tuple[str, ...] = ()
    because_in_all: int = 0
    # Those of which the recipe does not say whether they can be seen, in the same way.
    unclassified: tuple[str, ...] = ()
    unclassified_in_all: int = 0
    # What is missing. There can be some beside a FAIL.
    problems: tuple[str, ...] = ()
    # What the tool itself found wrong while it took the pictures.
    broken_surfaces: tuple[str, ...] = ()
    pictures: tuple[SeenPicture, ...] = ()
    videos: tuple[ShownVideo, ...] = ()
    criteria: tuple[Judged, ...] = ()
    # Calls about the same commit, before the last one, that were not complete.
    passed_over: int = 0
    judged_by: JudgedBy | None = None

    def as_json(self) -> JsonObject:
        return self.model_dump(mode="json", by_alias=True)


def is_in_the_way(visual: object) -> bool:
    """Whether a job with this ``visual`` in its record cannot count as done."""
    if not isinstance(visual, dict):
        return False
    return visual["needed"] is not False and visual["outcome"] != Outcome.PASS


# --- Collecting the pictures ------------------------------------------------------------


@dataclass
class _Found:
    """What there is to look at. ``problems`` says what is missing."""

    desk: Desk
    # What the tool said. It is known before anything here can go wrong.
    broken: list[str]
    problems: list[str]
    # For the pictures, as long as somebody looks at them.
    place: Path = field(init=False)
    videos: list[ShownVideo] = field(default_factory=list)
    passed_over: int = 0
    # By surface and SHA-256: the same picture is looked at once.
    pictures: dict[tuple[str, str], SeenPicture] = field(default_factory=dict)
    # Labels of those that could be read and are not blank.
    readable: set[str] = field(default_factory=set)

    def take(self, surface: str, showings: Sequence[Showing]) -> None:
        """Every complete call counts, so an agent cannot ask again until a defect is gone."""
        why = [self._incomplete(showing) for showing in showings]
        if not showings or why[-1]:
            reason = why[-1] if why else "the agent took no pictures of the final files"
            self.problems.append(f"{surface}: {reason}")
        self.passed_over += len([reason for reason in why[:-1] if reason])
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
        if len(self.pictures) > MOST_PICTURES:
            return
        if problem := self._unreadable(label, file):
            self.problems.append(f"{surface}: {file.name} {problem}")
        else:
            self.readable.add(label)

    def _unreadable(self, label: str, file: Kept) -> str:
        """Puts the picture where the judge finds it. The bytes are checked again on the way."""
        if file.type != "image/png":
            return "is no PNG, and nobody here can check another picture"
        try:
            kept = self.desk.files.find(file.digest)
            if kept is None:
                return "is not the file any more that the agent was given"
            with kept.file as content:
                data = content.read()
            (self.place / f"{label}.png").write_bytes(check_png(data))
        except PictureError as err:
            return str(err)
        except OSError as err:
            # The others can still show a defect.
            return _said(f"could not be checked: {err}")
        return ""

    def shown(self) -> list[Picture]:
        kinds = {"still": "a screenshot", "frame": "a moment of a video"}
        return [
            Picture(p.label, p.surface, kinds[p.kind], self.place / f"{p.label}.png")
            for p in self.pictures.values()
            if p.label in self.readable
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


def _outcome(problems: Sequence[str], broken: Sequence[str], answer: Answer | None) -> Outcome:
    """What is known to be wrong stays wrong, however much is missing."""
    is_wrong = answer is not None and (
        any(criterion.met == "no" for criterion in answer.criteria)
        or any(picture.defects for picture in answer.pictures)
    )
    if broken or is_wrong:
        return Outcome.FAIL
    return Outcome.UNMEASURED if problems or answer is None else Outcome.PASS


def _named(paths: Sequence[str]) -> str:
    more = f" and {len(paths) - 1} more" if len(paths) > 1 else ""
    return printable(paths[0]) + more


def _not_on_a_list(check: VisualCheck, changed: Changed) -> list[str]:
    """What the recipe leaves open about the changed files, and what to do about it."""
    problems = list[str]()
    if changed.unclassified:
        problems.append(
            f"the recipe does not say whether {_named(changed.unclassified)} can be seen: add a "
            f"surface that shows it, or declare it under not_visible in {FILE}"
        )
    if unknown := [path for path in changed.visible if not check.has_surface(path)]:
        problems.append(
            f"no surface of the recipe shows {_named(unknown)}: add a surface to {FILE}"
        )
    return problems


def _to_look_at(check: VisualCheck, brief: Brief, visible: Sequence[str]) -> list[Surface]:
    """What the changed files are part of, and what the task names."""
    named = {_addressed(criterion)[0] for criterion in brief.criteria}
    return [s for s in check.surfaces if s.name in named or any(map(s.is_made_of, visible))]


def _call_for(check: VisualCheck, surface: Surface) -> Ask:
    capture = check.capture
    return Ask(capture.tool, capture.operation, ((capture.input, surface.name),))


def _about(check: VisualCheck, end: Ending, surface: Surface) -> list[Showing]:
    """The calls that showed this surface of exactly the final files."""
    wanted = _call_for(check, surface)
    return [s for s in end.desk.showings if (s.ask, s.commit) == (wanted, end.commit)]


def _broken(check: VisualCheck, end: Ending) -> list[str]:
    """Also a surface that nobody had to show, and also by a call that brought no pictures."""
    return [
        surface.name
        for surface in check.surfaces
        if (_call_for(check, surface), end.commit) in end.desk.failures
    ]


def _collect(check: VisualCheck, end: Ending, surfaces: Sequence[Surface], found: _Found) -> None:
    tool = check.capture.tool
    if tool not in end.desk.grants:
        found.problems.append(f"nobody can take pictures: {tool} is not registered here")
        return
    for surface in surfaces:
        found.take(surface.name, _about(check, end, surface))
    if len(found.pictures) > MOST_PICTURES:
        found.problems.append(f"there are more than {MOST_PICTURES} pictures, too many for a judge")


def _said(text: str) -> str:
    return clean(text, ())


@dataclass(frozen=True)
class _Judgement:
    answer: Answer
    # What it was asked, by the names in its answer.
    criteria: dict[str, Wanted]
    by: JudgedBy

    def seen_on(self, shown: Sequence[SeenPicture]) -> tuple[SeenPicture, ...]:
        """All of them. What it did not get, because nothing is on it, stays without a word."""
        seen = {picture.picture: picture for picture in self.answer.pictures}
        return tuple(
            picture.model_copy(
                update={
                    "shows": _said(seen[picture.label].shows),
                    "defects": tuple(map(_said, seen[picture.label].defects)),
                }
            )
            if picture.label in seen
            else picture
            for picture in shown
        )

    def judged(self, shown: Sequence[SeenPicture]) -> tuple[Judged, ...]:
        digests = {picture.label: picture.sha256 for picture in shown}
        return tuple(
            Judged(
                surface=self.criteria[met.criterion].surface,
                criterion=self.criteria[met.criterion].text,
                met=met.met,
                reason=_said(met.reason),
                pictures=tuple(digests[label] for label in met.pictures),
            )
            for met in self.answer.criteria
        )


def _criteria(
    brief: Brief, surfaces: Sequence[Surface], shown: Sequence[Picture]
) -> dict[str, Wanted]:
    """Of each surface that somebody can look at: first what the task wants, then what always holds."""
    can_be_seen = {picture.surface for picture in shown}
    task = [_addressed(criterion) for criterion in brief.criteria]
    wanted = [
        Wanted(surface.name, text)
        for surface in surfaces
        if surface.name in can_be_seen
        for text in (
            *(what for name, what in task if name in (None, surface.name)),
            *surface.criteria,
        )
    ]
    return {f"C{number}": one for number, one in enumerate(wanted, start=1)}


def _judge(brief: Brief, surfaces: Sequence[Surface], found: _Found) -> _Judgement | None:
    """What a judge sees on the pictures that there are, also if some are missing: they can show a
    defect. None if there is no answer that counts, and then ``found`` has the reason."""
    if not brief.criteria:
        found.problems.append("nobody said what this task wants to be seen")
    if brief.judge is None:
        found.problems.append("no judge was named")
        return None
    shown = found.shown()
    if not shown or len(found.pictures) > MOST_PICTURES:
        return None
    criteria = _criteria(brief, surfaces, shown)
    try:
        answer, tries = ask(brief.judge, criteria, shown, found.place)
    except NoAnswerError as err:
        found.problems.append(str(err))
        return None
    except OSError as err:
        found.problems.append(_said(f"the judge could not be asked: {err}"))
        return None
    if any(criterion.met == "cannot-tell" for criterion in answer.criteria):
        found.problems.append("the pictures do not show whether every criterion is met")
    makers = (brief.judge.maker, brief.agent_maker)
    by = JudgedBy(
        program=brief.judge.program.name,
        sha256=brief.judge.digest,
        tries=tries,
        maker=brief.judge.maker,
        agent_maker=brief.agent_maker,
        same_maker=None if None in makers else makers[0] == makers[1],
    )
    return _Judgement(answer, criteria, by)


def _record(end: Ending, changed: Changed, found: _Found, judgement: _Judgement | None) -> Visual:
    pictures = tuple(found.pictures.values())
    return Visual(
        needed="unknown" if changed.unclassified else True,
        outcome=_outcome(found.problems, found.broken, judgement and judgement.answer),
        commit=end.commit,
        because=tuple(map(printable, changed.visible[:_MOST_NAMED])),
        because_in_all=len(changed.visible),
        unclassified=tuple(map(printable, changed.unclassified[:_MOST_NAMED])),
        unclassified_in_all=len(changed.unclassified),
        problems=tuple(found.problems),
        broken_surfaces=tuple(found.broken),
        pictures=judgement.seen_on(pictures) if judgement else pictures,
        videos=tuple(found.videos),
        criteria=judgement.judged(pictures) if judgement else (),
        passed_over=found.passed_over,
        judged_by=judgement.by if judgement else None,
    )


def _look(
    check: VisualCheck, brief: Brief, end: Ending, changed: Changed, found: _Found
) -> _Judgement | None:
    # What the judge said is worth more than a directory that cannot be deleted.
    with tempfile.TemporaryDirectory(prefix="visual-", ignore_cleanup_errors=True) as place:
        found.place = Path(place)
        surfaces = _to_look_at(check, brief, changed.visible)
        _collect(check, end, surfaces, found)
        return _judge(brief, surfaces, found)


def _looked(
    check: VisualCheck, brief: Brief, end: Ending, changed: Changed, found: _Found
) -> Visual:
    """What is found stays in ``found``, so nothing that goes wrong later can lose it."""
    judgement = None
    if end.desk.broken:
        found.problems.append("the broker failed")
    else:
        try:
            judgement = _look(check, brief, end, changed, found)
        except OSError as err:
            # The agent's work is done and paid for. That nobody could look at it is no reason to
            # lose it.
            found.problems.append(_said(f"it could not be checked: {err}"))
    return _record(end, changed, found, judgement)


def _unknown(end: Ending, broken: Sequence[str], why: str) -> Visual:
    """Nobody knows which files changed."""
    return Visual(
        needed="unknown",
        outcome=_outcome((why,), broken, None),
        commit=end.commit,
        problems=(why,),
        broken_surfaces=tuple(broken),
    )


def look(check: VisualCheck, brief: Brief, end: Ending) -> JsonObject:
    if end.commit is None:
        # No picture can be of files that are no commit.
        why = "its files cannot be committed, so nobody knows what changed"
        return _unknown(end, (), why).as_json()
    broken = _broken(check, end)
    try:
        changed = check.sort_out(_changed(end, end.commit))
    except (GitError, OSError) as err:
        return _unknown(end, broken, _said(f"nobody knows what changed: {err}")).as_json()
    if not changed.visible and not changed.unclassified:
        # What is broken there cannot be from this change. It is on record all the same.
        return Visual(
            needed=False, outcome=None, commit=end.commit, broken_surfaces=tuple(broken)
        ).as_json()
    found = _Found(end.desk, broken, _not_on_a_list(check, changed))
    return _looked(check, brief, end, changed, found).as_json()


def shows_only(check: VisualCheck | None) -> tuple[str, str]:
    return (check.capture.tool, check.capture.operation) if check else ("", "")
