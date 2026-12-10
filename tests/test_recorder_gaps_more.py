"""More regression cases for the recorder gaps (see ``test_recorder_gaps.py``).

Cases the first set does not reach: an exception caught and replaced by another
one, ``finally`` code run while unwinding, a generator that catches an exception
between two ``yield``s, an exception raised beyond the depth limit and caught by
a recorded frame, a RecursionError caught by the program, and the `focustracer
run` path of a RecursionError (the way the KIO2 service records), and a
recording nested deeper than the default recursion limit allows to write.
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


# The RecursionError overflows the trace function itself and CPython turns
# tracing off. Only 3.12+ has a hook (sys.monitoring EXCEPTION_HANDLED) to
# re-arm it where the program catches the exception.

@pytest.mark.skipif(sys.version_info < (3, 12), reason="re-arming needs sys.monitoring")
def test_caught_recursion_error_keeps_recording(tmp_path, capsys):
    root, recorder = _record(tmp_path, caught_recursion_main,
                             ["caught_recursion_main", "endless", "twice"])
    main = _scopes(root, "caught_recursion_main")[0]
    assert main.find("exception") is None
    assert main.findtext("return_value") == "42"
    assert [s.findtext("return_value") for s in _scopes(root, "twice")] == ["42"]
    endless = _scopes(root, "endless")
    assert len(endless) == 100
    assert all(s.findtext("exception/type") == "RecursionError" for s in endless)
    assert all(s.find("return_value") is None for s in endless)
    # The lines after the except clause are recorded in the main scope again.
    assert {94, 95} <= set(_lines(main))
    assert not recorder.tracing_lost
    assert "tracing was turned off" not in capsys.readouterr().err


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="3.12+ re-arms tracing")
def test_caught_recursion_error_reports_lost_tracing(tmp_path, capsys):
    root, recorder = _record(tmp_path, caught_recursion_main,
                             ["caught_recursion_main", "endless", "twice"])
    assert recorder.tracing_lost
    assert ("[!] FocusTracer: tracing was turned off during the run"
            in capsys.readouterr().err)
    assert not _scopes(root, "twice")  # not recorded, and the warning says so


# A later, different exception ends the run after tracing was lost (3.10/3.11).
# Only the frames in its traceback may be closed with it; the frames the caught
# RecursionError left stay open (nothing is invented for them).

def parse_int(text):
    return int(text)


def recursion_then_value_error():
    try:
        endless(0)
    except RecursionError:
        pass
    parse_int("abc")


def unwind_from(n):
    if n == 5:
        try:
            return unwind_from(n + 1)
        except RecursionError:
            raise ValueError("after recursion")
    return unwind_from(n + 1)


def unwind_main():
    unwind_from(0)


def _record_failing(tmp_path, func, targets):
    out = str(tmp_path / f"{func.__name__}.xml")
    context = TraceContext(output_file=out, output_format="xml", schema_version="2.3",
                           detail_level="detailed", target_functions=targets)
    with pytest.raises(ValueError):
        with context:
            func()
    ok, errors = validate_xml_against_xsd(out)
    assert ok, errors
    return ET.parse(out).getroot(), context.recorder


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="3.12+ re-arms tracing")
def test_lost_tracing_later_exception_closes_only_its_traceback_frames(tmp_path, capsys):
    root, recorder = _record_failing(
        tmp_path, recursion_then_value_error,
        ["recursion_then_value_error", "endless", "parse_int"])
    assert recorder.tracing_lost
    assert "tracing was turned off" in capsys.readouterr().err
    main = _scopes(root, "recursion_then_value_error")[0]
    assert main.findtext("exception/type") == "ValueError"
    endless_scopes = _scopes(root, "endless")
    assert len(endless_scopes) == 100
    # Left open: neither closed with the ValueError nor shown as returned.
    assert all(s.find("exception") is None for s in endless_scopes)
    assert all(s.find("return_value") is None for s in endless_scopes)
    assert not _scopes(root, "parse_int")  # called while tracing was off


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="3.12+ re-arms tracing")
def test_lost_tracing_same_function_closes_the_unwound_levels_only(tmp_path):
    root, _ = _record_failing(tmp_path, unwind_main, ["unwind_main", "unwind_from"])
    levels = _scopes(root, "unwind_from")  # outermost first
    assert len(levels) == 100
    # unwind_from(0..5) were unwound by the ValueError; the deeper levels were
    # left by the caught RecursionError while tracing was off and stay open.
    assert [s.findtext("exception/type") for s in levels[:6]] == ["ValueError"] * 6
    assert all(s.find("exception") is None for s in levels[6:])
    assert all(s.find("return_value") is None for s in levels)


# --- `focustracer run` (the KIO2 path)---------------------------------------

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


CAUGHT_RECURSION = """
def countdown_sum(n):
    if n == 0:
        return 0
    return n + countdown_sum(n - 2)


def main():
    try:
        countdown_sum(5)
    except RecursionError:
        print("caught")
    print(countdown_sum(6))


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


def test_cli_caught_recursion_error(tmp_path):
    proc, out = _run_cli(tmp_path, CAUGHT_RECURSION)
    assert proc.returncode == 0
    assert proc.stdout.splitlines()[:2] == ["caught", "12"]
    assert "[*] XML validation: ok" in proc.stdout
    root = ET.parse(out).getroot()
    main = _scopes(root, "main")[0]
    assert main.find("exception") is None
    scopes = _scopes(root, "countdown_sum")
    if sys.version_info >= (3, 12):
        assert "tracing was turned off" not in proc.stderr
        assert main.findtext("return_value") == "None"
        failing = scopes[:100]
        assert all(s.findtext("exception/type") == "RecursionError" for s in failing)
        assert all(s.find("return_value") is None for s in failing)
        # countdown_sum(6) after the except clause is recorded again.
        assert [s.findtext("return_value") for s in scopes[100:]] == ["12", "6", "2", "0"]
    else:
        assert "[!] FocusTracer: tracing was turned off during the run" in proc.stderr


def test_cli_deep_max_depth_still_writes_the_trace(tmp_path):
    proc, out = _run_cli(tmp_path, RECURSION, "--max-depth", "1000")
    assert out.exists() and out.stat().st_size > 0
    assert proc.stderr.strip().splitlines()[-1].startswith("RecursionError")


def nest_loop(n):
    for i in range(3):
        if n and i == 0:
            nest_loop(n - 1)
    return n


def test_deep_recording_is_written_in_full(tmp_path):
    # Every level is scope > loop > iteration > scope: the writer needs about
    # 4 frames per level, more than the default recursion limit allows here.
    etree = pytest.importorskip("lxml.etree")
    limit = sys.getrecursionlimit()
    out = tmp_path / "deep.xml"
    with TraceContext(output_file=str(out), schema_version="2.3", detail_level="minimal",
                      max_depth=400, target_functions=["nest_loop"]):
        nest_loop(250)
    assert sys.getrecursionlimit() == limit
    root = ET.parse(out).getroot()
    assert len(_scopes(root, "nest_loop")) == 251
    innermost = root.find("events" + "/scope/loop/iteration" * 250 + "/scope")
    assert innermost is not None and innermost.findtext("return_value") == "0"
    # validate_xml_against_xsd parses with libxml2's default depth limit (256
    # levels); validate against the same XSD with that limit lifted.
    xsd = etree.XMLSchema(etree.parse(str(SRC_DIR / "focustracer/schema/trace_schema_v2.3.xsd")))
    doc = etree.parse(str(out), etree.XMLParser(huge_tree=True))
    assert xsd.validate(doc), xsd.error_log
