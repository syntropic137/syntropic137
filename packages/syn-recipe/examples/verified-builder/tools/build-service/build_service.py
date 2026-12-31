#!/usr/bin/env python3
"""Give the `bs` command line the contract's shape: one JSON object on stdout.

`bs remote` prints progress as text and writes its result to a store directory. This
keeps its exit code and prints what the result proves. If the result cannot be read, or is
about anything but what was asked, the answer is "no verdict", never a pass or a fail.

The operator says where a build may run, in the variable BS_PLACE. It has no default: without
it nothing is built. The values are those that `bs remote --help` lists for `--place`.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

REFUSED = 2
NO_VERDICT = 3
# `bs` answers a question for help at once, and asks nobody for that.
HELP_LIMIT_S = 60
SET_IT = "set BS_PLACE to one of the values that `bs remote --help` lists for --place"
# What `bs remote --help` says each exit code with a verdict stands for.
VERDICTS = {0: ("PASS",), 1: ("TEST_FAIL", "BUILD_FAIL", "CRASH", "VOID")}


# How a test ended, and the count in the result it belongs to.
COUNTED_AS = {"ok": "passed", "failed": "failed", "ignored": "ignored"}


class NoVerdict(Exception):
    """There is no usable evidence. The message says why."""


class Refused(Exception):
    """Nothing was sent to the pool. The message says why."""


def unique(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def read_object(text):
    value = json.loads(text, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return value


# `syn_recipe.tools` reads 4 MiB. In ASCII, as `json.dumps` writes it, a character is a byte.
LONGEST_ANSWER = 4 * 1024 * 1024 - 1


def git(*args):
    """What git printed, or None when it could not answer."""
    try:
        run = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    except OSError:
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def test_events(store):
    """The name of a test and what happened to it, line by line of the runner's event stream."""
    events = next(Path(store).glob("*/result.json")).with_name("tests.jsonl")
    # Not splitlines(): the name of a test can hold one of the line breaks of Unicode.
    text = events.read_text() if events.exists() else ""
    # A blank line is not skipped: the list may be damaged, and it has to be complete.
    for line in text.removesuffix("\n").split("\n") if text else ():
        event = read_object(line)
        if event.get("type") != "test":
            continue
        if not isinstance(event["name"], str):
            raise NoVerdict(f"a test has the name {event['name']!r}")
        yield event["name"], event["event"]


def named_tests(store):
    """Every finished test and how it ended, how many ended each way, and which did not end.

    Tests can share a name, so there may be fewer names.
    """
    found, ended, running = {}, dict.fromkeys(COUNTED_AS, 0), Counter()
    for name, how in test_events(store):
        if how == "started":
            running[name] += 1
        elif how == "timeout":
            # It only says that a running test is slow. How it ended comes later.
            if not running[name]:
                raise NoVerdict(f"{name} is slow, but never started")
        else:
            # Not below zero: an ending too many must not make up for one that is missing.
            running[name] = max(0, running[name] - 1)
            ended[how] += 1
            found[name] = worse(found.get(name, "ok"), how)
    return found, ended, sorted(running.elements())


def worse(before, now):
    """Two tests can have one name. Then nothing may hide a failure, or a pass the rest."""
    return now if now == "failed" or before == "ok" else before


def check_complete(result, ended, unfinished):
    """Refuse a list that does not have every test the result counted, also after a crash."""
    if unfinished and result.get("outcome") != "CRASH":
        raise NoVerdict(f"the list of tests does not say how {unfinished[0]} ended")
    counts = result.get("counts")
    if counts is None and not any(ended.values()):
        # It never came to the tests.
        return
    listed = {COUNTED_AS[how]: n for how, n in ended.items()}
    counted = {key: counts.get(key, 0) for key in listed} if isinstance(counts, dict) else {}
    # The type too: to Python, false is 0.
    if counted != listed or any(type(n) is not int for n in counted.values()):
        raise NoVerdict(f"the result counts {counts}, but its list of tests has {listed}")


def check_subject(result, repo, sha, package, tree, operation):
    """Refuse a result about another repository, package or version of the code."""
    source = result.get("source")
    source = source if isinstance(source, dict) else {}
    same_code = source.get("tree") == tree if tree else source.get("commit") == sha
    if not same_code:
        raise NoVerdict(f"the result is about commit {source.get('commit')}")
    # `bs` names the package only once the tests have run, so not for code that does not compile.
    # For the rest nothing in the result shows it: what ties it to the package is that this call
    # named it, and that the store held nothing else.
    ran_tests = operation == "test" and result.get("outcome") != "BUILD_FAIL"
    is_unnamed = "packages" not in result and not ran_tests
    packages = [package] if is_unnamed else result.get("packages")
    if result.get("repo") != repo or packages != [package]:
        raise NoVerdict(f"the result is about {result.get('repo')} {packages}")


def check_operation(result, operation):
    """Refuse a result of another operation."""
    # `bs` names every operation but a test, and there the tests themselves have to show it.
    named = {result[key] for key in ("op", "operation") if key in result}
    if named != {operation} and (named or operation != "test"):
        raise NoVerdict(f"the result is about {named or 'no operation'}, not {operation}")


def check_verdict(result, code, operation):
    """Refuse a result that contradicts the exit code or itself."""
    outcome = result.get("outcome")
    if outcome not in VERDICTS[code]:
        raise NoVerdict(f"bs exited {code} with outcome {outcome}")
    if operation != "test":
        if outcome == "TEST_FAIL":
            raise NoVerdict(f"the result is about tests, not {operation}")
        return
    counts = result.get("counts")
    counts = counts if isinstance(counts, dict) else {}
    passed, failed = (n if type(n := counts.get(k)) is int else -1 for k in ("passed", "failed"))
    proven = {"PASS": passed > 0 and failed == 0, "TEST_FAIL": failed > 0}.get(outcome, True)
    if not proven:
        raise NoVerdict(f"the result says {outcome}, but its counts are {result.get('counts')}")


def clean_tree(sha):
    """The tree of ``sha`` if it is checked out here without changes, else None."""
    if git("rev-parse", "HEAD") != sha or git("status", "--porcelain") != "":
        return None
    # Of the commit, not of HEAD, which another process may move.
    return git("rev-parse", sha + "^{tree}")


def help_of_bs():
    """What `bs remote --help` says. Nothing has been sent if that fails, so it is a refusal."""
    advice = "install or repair bs, and register the tool again"
    try:
        done = subprocess.run(
            ["bs", "remote", "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
            timeout=HELP_LIMIT_S,
        )
    except FileNotFoundError:
        raise Refused(f"no bs on PATH can be started: {advice}") from None
    except subprocess.TimeoutExpired:
        raise Refused(f"bs remote --help did not end in {HELP_LIMIT_S} s: {advice}") from None
    except OSError as err:
        raise Refused(f"bs cannot be started ({type(err).__name__}): {advice}") from None
    # It ends with 2 after its help, as after a wrong call.
    if done.returncode not in (0, 2):
        print(done.stdout, file=sys.stderr)
        raise Refused(f"bs remote --help failed with exit code {done.returncode}: {advice}")
    return done.stdout


def places_in(text):
    """Every place that the help lists, or None if any part of a list is not understood."""
    # Not the end of another option, and up to the space or bracket after the list, or the beginning
    # of a name could pass for one.
    found = re.findall(r"(?<![\w-])--place[ \t]+([^\s\]]+)", text)
    # Without a bar it is a sentence about the option.
    lists = [one for one in found if "|" in one]
    name = r"[a-z0-9][a-z0-9_-]*"
    if not lists or not all(re.fullmatch(rf"{name}(\|{name})+", one) for one in lists):
        return None
    places = lists[0].split("|")
    return places if all(set(one.split("|")) == set(places) for one in lists) else None


def place_to_ask_for():
    """Where the operator lets a build run, if this `bs` can be told so."""
    place = os.environ.get("BS_PLACE", "")
    if not place:
        raise Refused(
            "the operator has not said where builds may run: register this tool with "
            f"--env BS_PLACE, and where the job is started {SET_IT}"
        )
    listed = places_in(help_of_bs())
    if not listed:
        raise Refused(
            "this bs cannot be told where to build, because its help has no --place with a list "
            "of plain names: update bs, and register the tool again"
        )
    if place not in listed:
        # For the operator alone: the names can be those of machines.
        print(f"BS_PLACE has to be one of {', '.join(listed)}", file=sys.stderr)
        raise Refused(f"BS_PLACE is no place that this bs knows: where the job is started {SET_IT}")
    return place


def run_bs(operation, place, target, package, store):
    """How `bs` ended, and its result."""
    done = subprocess.run(
        ["bs", "remote", operation, "--place", place, "--store", store, target, package],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        check=False,
    )
    print(done.stdout, file=sys.stderr)
    found = list(Path(store).glob("*/result.json"))
    try:
        if len(found) != 1:
            raise NoVerdict(f"bs exited {done.returncode} and left {len(found)} results")
        return done, read_object(found[0].read_text())
    except Exception:
        if done.returncode in VERDICTS:
            raise
        # Its exit code says enough, for example that the job may still run.
        return done, {}


def spent(result):
    """The job, and what it cost. That shows whether the pool's cache helped."""
    return {key: result.get(key) for key in ("job_id", "build_secs", "crates_compiled")}


def run(operation, target, package, *, place, list_tests):
    repo, _, sha = target.rpartition("@")
    # `bs` stages a commit nobody has pushed only when it is asked for HEAD, and may wrap it
    # in a commit of its own. So for the commit checked out here, the tree has to match.
    tree = clean_tree(sha)
    with tempfile.TemporaryDirectory() as store:
        done, result = run_bs(operation, place, f"{repo}@HEAD" if tree else target, package, store)
        code, listed = done.returncode, None
        # Only for a verdict: a damaged list must not hide how anything else ended.
        if code in VERDICTS:
            try:
                check_subject(result, repo, sha, package, tree, operation)
                check_operation(result, operation)
                check_verdict(result, code, operation)
                if list_tests:
                    listed = named_tests(store)
                    check_complete(result, *listed[1:])
            except Exception as err:
                # It proves nothing, but it was paid for.
                return NO_VERDICT, {"reason": f"{type(err).__name__}: {err}"} | spent(result)
    answer = {key: result.get(key) for key in ("outcome", "repo", "counts", "failed")}
    answer |= {
        "packages": [package],
        "commit": sha,
        "reason": result.get("reason"),
    }
    answer |= spent(result)
    if code == 1:
        answer["log_tail"] = done.stdout[-8000:]
    if listed:
        # After a crash, some tests started and never ended. One of them may be the reason.
        answer |= {"tests": listed[0], "unfinished_tests": listed[2]}
    return code, answer


def main():
    asked = {}
    try:
        asked["place"] = place_to_ask_for()
        list_tests = "--list-tests" in sys.argv[4:]
        code, answer = run(*sys.argv[1:4], place=asked["place"], list_tests=list_tests)
    except Refused as err:
        print(f"refused: {err}", file=sys.stderr)
        code, answer = REFUSED, {"reason": str(err)}
    # Everything: an uncaught error would exit 1, which means "the commit failed".
    except Exception as err:
        code, answer = NO_VERDICT, {"reason": f"{type(err).__name__}: {err}"}
    said = json.dumps(answer | asked)
    if len(said) > LONGEST_ANSWER:
        # Nobody would read it. What it cost still has to arrive.
        reason = f"the report has {len(said)} bytes, and only {LONGEST_ANSWER} are read"
        said = json.dumps({"reason": reason} | spent(answer) | asked)
        # A verdict needs its report. Anything else, such as a job that may still run, stays.
        code = NO_VERDICT if code in VERDICTS else code
    print(said)
    return code


if __name__ == "__main__":
    sys.exit(main())
