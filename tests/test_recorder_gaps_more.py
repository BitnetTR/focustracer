"""More regression cases for the recorder gaps (see ``test_recorder_gaps.py``).

Cases the first set does not reach: an exception caught and replaced by another
one, ``finally`` code run while unwinding, a generator that catches an exception
between two ``yield``s, an exception raised beyond the depth limit and caught by
a recorded frame, and the `focustracer run` path of a RecursionError that ends
the program (the way the KIO2 service records). Two known gaps are kept as
strict ``xfail``: they turn into failures once fixed, as a reminder to update.
"""

import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from focustracer import TraceContext
from focustracer.validate.validator import validate_xml_against_xsd

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


# --- traced programs (module level so names/lines are stable) ---------------

def conv(text):
    try:
        return int(text)
    except ValueError:
        raise KeyError(text)  # the replacement is the point


def swap_main():
    try:
        conv("x")
    except KeyError:
        return 1


def divide_with_finally(x):
    try:
        return 10 // x
    finally:
        cleaned = True  # noqa: F841


def finally_main():
    try:
        divide_with_finally(0)
    except ZeroDivisionError:
        return 2


def parse_all(items):
    for text in items:
        try:
            yield int(text)
        except ValueError:
            yield 0


def gen_main():
    return list(parse_all(["1", "x", "3"]))


def bottom(n):
    if n == 0:
        raise ValueError("bottom")
    return bottom(n - 1)


def twice(x):
    return x * 2


def beyond_main():
    try:
        bottom(30)
    except ValueError:
        pass
    return twice(7)


def endless(n):
    return endless(n + 1)


def caught_recursion_main():
    try:
        endless(0)
    except RecursionError:
        pass
    return twice(21)


# --- helpers ----------------------------------------------------------------

def _record(tmp_path, func, targets, **ctx):
    out = str(tmp_path / f"{func.__name__}.xml")
    options = {"output_file": out, "output_format": "xml", "schema_version": "2.3",
               "detail_level": "detailed", "target_functions": targets}
    options.update(ctx)
    context = TraceContext(**options)
    with context:
        func()
    ok, errors = validate_xml_against_xsd(out)
    assert ok, errors
    return ET.parse(out).getroot(), context.recorder


def _scopes(root, function):
    return [s for s in root.iter("scope") if s.get("function") == function]


def _own(scope, kind):
    return [c for c in scope if c.tag == "event" and c.get("type") == kind]


def _lines(scope):
    return [int(e.findtext("line")) for e in _own(scope, "line")]


# --- caught vs propagated ---------------------------------------------------

def test_caught_exception_replaced_by_another_ends_scope_with_the_new_one(tmp_path):
    root, _ = _record(tmp_path, swap_main, ["swap_main", "conv"])
    scope = _scopes(root, "conv")[0]
    # The caught ValueError stays inside as an event; the KeyError raised in the
    # except branch is the one that leaves the frame.
    assert [e.findtext("exception/type") for e in _own(scope, "exception")] == ["ValueError"]
    assert scope.findtext("exception/type") == "KeyError"
    assert scope.find("return_value") is None
    assert _lines(scope) == [29, 30, 31, 32]
    assert _scopes(root, "swap_main")[0].findtext("return_value") == "1"


def test_finally_run_while_unwinding_keeps_scope_exception(tmp_path):
    root, _ = _record(tmp_path, finally_main, ["finally_main", "divide_with_finally"])
    scope = _scopes(root, "divide_with_finally")[0]
    assert scope.findtext("exception/type") == "ZeroDivisionError"
    assert scope.find("return_value") is None
    assert _lines(scope) == [43, 44, 46]  # the finally line ran after the exception
    assert _scopes(root, "finally_main")[0].findtext("return_value") == "2"


def test_generator_catching_between_yields(tmp_path):
    root, _ = _record(tmp_path, gen_main, ["gen_main", "parse_all"])
    scopes = _scopes(root, "parse_all")
    # One scope per resumption: 1, 0 (the caught ValueError), 3, then exhaustion.
    assert [s.findtext("return_value") for s in scopes] == ["1", "0", "3", "None"]
    assert all(s.find("exception") is None for s in scopes)
    caught = scopes[1]
    assert [e.findtext("exception/type") for e in _own(caught, "exception")] == ["ValueError"]
    assert 59 in _lines(caught) and 60 in _lines(caught)
    assert _scopes(root, "gen_main")[0].findtext("return_value") == "[1, 0, 3]"


# --- depth limit ------------------------------------------------------------

def test_exception_raised_beyond_depth_limit_reaches_recorded_frames(tmp_path):
    root, recorder = _record(tmp_path, beyond_main, ["beyond_main", "bottom", "twice"],
                             max_depth=10)
    bottoms = _scopes(root, "bottom")
    assert len(bottoms) == 10
    assert [s.find("arguments/arg").text for s in bottoms][:2] == ["30", "29"]
    # Raised in bottom(0), far below the limit; every recorded frame ends with it.
    assert all(s.findtext("exception/type") == "ValueError" for s in bottoms)
    assert all(s.find("return_value") is None for s in bottoms)
    main = _scopes(root, "beyond_main")[0]
    assert main.find("exception") is None
    assert main.findtext("return_value") == "14"
    assert _scopes(root, "twice")[0].findtext("return_value") == "14"
    assert recorder.depth_limited_calls == 21  # bottom(20) .. bottom(0)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "known gap: a RecursionError that overflows the trace function makes CPython "
    "disable tracing; when the program catches it, the frames stay open and the "
    "rest of the run is not recorded (close_open_frames only runs when the "
    "exception leaves the traced block)"))
def test_caught_recursion_error_keeps_recording(tmp_path):
    root, _ = _record(tmp_path, caught_recursion_main,
                      ["caught_recursion_main", "endless", "twice"])
    assert _scopes(root, "caught_recursion_main")[0].findtext("return_value") == "42"
    assert _scopes(root, "twice"), "call after the caught RecursionError was not recorded"


# --- `focustracer run` (the KIO2 path) ---------------------------------------

RECURSION = """
def countdown_sum(n):
    if n == 0:
        return 0
    return n + countdown_sum(n - 2)


def main():
    print(countdown_sum(6))
    print(countdown_sum(5))


if __name__ == "__main__":
    main()
"""


def _run_cli(tmp_path, source, *extra):
    script = tmp_path / "target.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    out = tmp_path / "trace.xml"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "focustracer", "run", "--target-script", str(script),
         "--function", "main", "--function", "countdown_sum",
         "--detail", "detailed", "--schema-version", "2.3", "--output", str(out), *extra],
        cwd=str(tmp_path), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, timeout=120, check=False,
    )
    return proc, out


def test_cli_recursion_error_target_is_recorded_closed_and_validated(tmp_path):
    proc, out = _run_cli(tmp_path, RECURSION)
    assert proc.returncode == 1
    assert proc.stderr.strip().splitlines()[-1].startswith(
        "RecursionError: maximum recursion depth exceeded")
    assert "[*] XML validation: ok" in proc.stdout
    assert "deeper than max_depth=100 were not recorded" in proc.stderr
    root = ET.parse(out).getroot()
    main = _scopes(root, "main")[0]
    assert main.findtext("exception/type") == "RecursionError"
    scopes = _scopes(root, "countdown_sum")
    # countdown_sum(6) .. (0) return normally; (5), (3), ... down to the depth limit.
    assert [s.findtext("return_value") for s in scopes[:4]] == ["12", "6", "2", "0"]
    failing = scopes[4:]
    assert len(failing) == 100
    assert [s.find("arguments/arg").text for s in failing][-1] == "-193"
    assert all(s.findtext("exception/type") == "RecursionError" for s in failing)
    assert all(s.find("return_value") is None for s in failing)
    for s in failing:
        assert "recorder.py" not in (s.findtext("exception/traceback") or "")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "known gap: scopes are written to XML recursively; a recursion recorded "
    "~500 frames deep (--max-depth raised) overflows the writer and the trace is lost"))
def test_cli_deep_max_depth_still_writes_the_trace(tmp_path):
    proc, out = _run_cli(tmp_path, RECURSION, "--max-depth", "1000")
    assert out.exists() and out.stat().st_size > 0
    assert proc.stderr.strip().splitlines()[-1].startswith("RecursionError")
