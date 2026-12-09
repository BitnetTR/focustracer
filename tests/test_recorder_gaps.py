"""Regression tests for three recorder gaps.

1. Depth limit: frames deeper than ``max_depth`` are not recorded, but the
   recorded frames still get their return events and the rest of the run
   (later calls) is still recorded.
2. An exception that ends the traced block while recorded frames are still open
   (e.g. a ``RecursionError`` that also overflowed the trace function, after
   which CPython disables tracing) closes those frames with that exception.
3. An exception caught inside a frame does not end that frame's scope: it stays
   inside the scope as ``<event type="exception">`` and the scope ends at its
   return. Only an exception that propagates out sets the scope ``<exception>``.
"""

import sys
import xml.etree.ElementTree as ET

import pytest

from focustracer import TraceContext
from focustracer.core.reverse import reverse_trace
from focustracer.core.slicer import slice_trace
from focustracer.validate.validator import validate_xml_against_xsd


# --- traced programs (module level so names/lines are stable) ---------------

def down(n):
    if n == 0:
        return 0
    return 1 + down(n - 1)


def after(x):
    return x * 2


def deep_main():
    r = down(30)
    return after(r)


def to_cents(text):
    try:
        return int(text) * 100
    except ValueError:
        return 0


def basket_main():
    return sum(to_cents(p) for p in ["10", "2.5", "1"])


def rec(n):
    if n == 0:
        raise KeyError(n)
    return rec(n - 1)


def rec_main():
    try:
        rec(2)
    except KeyError:
        return 5


def reraiser():
    try:
        int("x")
    except ValueError:
        raise


def reraise_main():
    try:
        reraiser()
    except ValueError:
        return 1


def countdown_sum(n):
    if n == 0:
        return 0
    return n + countdown_sum(n - 2)


def recursion_main():
    return countdown_sum(5)


def tracing_lost_inner():
    x = 1
    sys.settrace(None)  # what CPython does when the trace function overflows
    raise ValueError("boom")


def tracing_lost_main():
    y = 2
    tracing_lost_inner()


def tracing_lost_in_package():
    # (imported here so the line numbers of the programs above stay stable)
    from focustracer.core.targeting import parse_line_filters

    sys.settrace(None)
    # The exception is raised inside a FocusTracer function (as when the
    # recursion limit is hit inside the trace function).
    parse_line_filters(["a.py:x"])


def tracing_lost_package_main():
    tracing_lost_in_package()


# --- helpers ----------------------------------------------------------------

def _record(tmp_path, func, targets, expect=None, **ctx):
    out = str(tmp_path / f"{func.__name__}.xml")
    options = dict(
        output_file=out,
        output_format="xml",
        schema_version="2.3",
        detail_level="detailed",
        target_functions=targets,
    )
    options.update(ctx)
    context = TraceContext(**options)
    if expect is None:
        with context:
            func()
    else:
        with pytest.raises(expect):
            with context:
                func()
    ok, errors = validate_xml_against_xsd(out)
    assert ok, errors
    return out, context.recorder


def _scopes(root, function):
    return [s for s in root.iter("scope") if s.get("function") == function]


def _children(scope, tag, **attrs):
    return [
        c for c in scope
        if c.tag == tag and all(c.get(k) == v for k, v in attrs.items())
    ]


def _lines(scope):
    return [int(e.findtext("line")) for e in _children(scope, "event", type="line")]


# --- Bug 1: depth limit -----------------------------------------------------

def test_depth_limit_keeps_returns_and_later_calls(tmp_path, capsys):
    out, recorder = _record(
        tmp_path, deep_main, ["deep_main", "down", "after"], max_depth=10
    )
    root = ET.parse(out).getroot()

    downs = _scopes(root, "down")
    assert len(downs) == 10  # deep_main at depth 0 + down at depths 1..10
    # Every recorded frame got its return, including the deepest one.
    assert all(s.find("return_value") is not None for s in downs)
    assert downs[-1].findtext("return_value") == "21"  # down(21) -> 21
    assert _lines(downs[-1]) == [28, 30]

    afters = _scopes(root, "after")
    assert len(afters) == 1, "call after the deep recursion was dropped"
    assert afters[0].findtext("return_value") == "60"
    assert _scopes(root, "deep_main")[0].findtext("return_value") == "60"

    assert recorder.depth_limited_calls == 21  # down(20) .. down(0)
    err = capsys.readouterr().err
    assert "21 call(s) deeper than max_depth=10 were not recorded" in err


def test_no_depth_warning_when_limit_not_hit(tmp_path, capsys):
    _, recorder = _record(tmp_path, deep_main, ["deep_main", "down", "after"])
    assert recorder.depth_limited_calls == 0
    assert "deeper than max_depth" not in capsys.readouterr().err


# --- Bug 3: caught vs propagated exceptions ---------------------------------

def test_caught_exception_stays_inside_scope(tmp_path):
    out, _ = _record(tmp_path, basket_main, ["basket_main", "to_cents"])
    root = ET.parse(out).getroot()

    scopes = _scopes(root, "to_cents")
    assert len(scopes) == 3
    bad = scopes[1]
    assert bad.find("arguments/arg").text == "'2.5'"
    # The caught exception is an event inside the scope ...
    exc_events = _children(bad, "event", type="exception")
    assert len(exc_events) == 1
    assert exc_events[0].findtext("line") == "44"
    assert exc_events[0].findtext("exception/type") == "ValueError"
    # ... the except branch stays in the same scope, which ends at its return.
    assert _lines(bad) == [43, 44, 45, 46]
    assert bad.find("exception") is None
    assert bad.findtext("return_value") == "0"
    # Nothing of to_cents leaked into the caller as a stray return event.
    assert all(e.get("type") != "return" for e in root.iter("event"))
    assert _scopes(root, "basket_main")[0].findtext("return_value") == "1100"


def test_propagated_exception_sets_scope_exception_in_recursion(tmp_path):
    out, _ = _record(tmp_path, rec_main, ["rec_main", "rec"])
    root = ET.parse(out).getroot()

    outer = _scopes(root, "rec_main")[0]
    recs = _scopes(root, "rec")
    assert len(recs) == 3
    # Correct nesting: rec(2) > rec(1) > rec(0).
    assert [s.find("arguments/arg").text for s in recs] == ["2", "1", "0"]
    assert _children(recs[0], "scope")[0] is recs[1]
    assert _children(recs[1], "scope")[0] is recs[2]
    for s in recs:
        assert s.findtext("exception/type") == "KeyError"
        assert s.find("return_value") is None
    # The frame that caught it keeps running in its own scope.
    assert outer.find("exception") is None
    assert len(_children(outer, "event", type="exception")) == 1
    assert outer.findtext("return_value") == "5"
    assert 62 in _lines(outer)  # `except KeyError:`


def test_bare_reraise_marks_scope_exception(tmp_path):
    """A frame that catches and re-raises (lines run after the exception event)
    still ends with the exception, detected from the return instruction."""
    out, _ = _record(tmp_path, reraise_main, ["reraise_main", "reraiser"])
    root = ET.parse(out).getroot()
    scope = _scopes(root, "reraiser")[0]
    assert scope.findtext("exception/type") == "ValueError"
    assert scope.find("return_value") is None
    assert _lines(scope) == [67, 68, 69, 70]
    assert _scopes(root, "reraise_main")[0].findtext("return_value") == "1"


def test_slice_and_reverse_at_caught_exception(tmp_path):
    out, _ = _record(tmp_path, basket_main, ["basket_main", "to_cents"])
    result = reverse_trace(out, at_exception=True, step_back=1)
    assert result.target.function == "to_cents"
    assert result.target.line == 44
    assert result.target.state["text"][0] == "'2.5'"

    _model, sliced = slice_trace(out, at_exception=True)
    assert sliced.criterion_label.endswith("test_recorder_gaps.py:44")


# --- Bug 2: exception ends recording with frames still open -----------------

def test_recursion_error_closes_open_frames(tmp_path):
    out, recorder = _record(
        tmp_path, recursion_main, ["recursion_main", "countdown_sum"],
        expect=RecursionError,
    )
    root = ET.parse(out).getroot()

    main = _scopes(root, "recursion_main")[0]
    assert main.findtext("exception/type") == "RecursionError"
    scopes = _scopes(root, "countdown_sum")
    assert len(scopes) == 100  # max_depth (default 100) limits recording
    assert all(s.findtext("exception/type") == "RecursionError" for s in scopes)
    assert recorder.depth_limited_calls > 0


def test_tracing_lost_frames_closed_with_real_exception(tmp_path):
    out, _ = _record(
        tmp_path, tracing_lost_main, ["tracing_lost_main", "tracing_lost_inner"],
        expect=ValueError,
    )
    root = ET.parse(out).getroot()
    main = _scopes(root, "tracing_lost_main")[0]
    inner = _scopes(root, "tracing_lost_inner")[0]
    for scope in (main, inner):
        assert scope.findtext("exception/type") == "ValueError"
        assert scope.findtext("exception/value") == "boom"
        assert scope.find("return_value") is None
    # Lines come from the traceback of each frame.
    assert "line 93, in tracing_lost_inner" in inner.findtext("exception/traceback")
    assert "line 98, in tracing_lost_main" in main.findtext("exception/traceback")
    assert _children(main, "scope")[0] is inner


def _synthesized_tracebacks(root):
    return [
        s.findtext("exception/traceback") or ""
        for s in root.iter("scope")
        if s.find("exception") is not None
    ]


def test_closed_frames_traceback_omits_focustracer_frames(tmp_path):
    out, _ = _record(
        tmp_path, tracing_lost_package_main,
        ["tracing_lost_package_main", "tracing_lost_in_package"],
        expect=ValueError,
    )
    root = ET.parse(out).getroot()
    inner = _scopes(root, "tracing_lost_in_package")[0]
    main = _scopes(root, "tracing_lost_package_main")[0]
    inner_tb = inner.findtext("exception/traceback")
    # Only the user's frame remains; the package frame it raised from is dropped.
    assert "in tracing_lost_in_package" in inner_tb
    assert "in parse_line_filters" not in inner_tb
    assert "targeting.py" not in inner_tb
    main_tb = main.findtext("exception/traceback")
    assert "in tracing_lost_package_main" in main_tb
    assert "in tracing_lost_in_package" in main_tb
    assert "targeting.py" not in main_tb
    # The exception itself is unchanged and one event per open frame is kept.
    assert inner.findtext("exception/type") == "ValueError"
    assert "invalid literal" in inner.findtext("exception/value")


def test_recursion_error_traceback_shows_only_user_frames(tmp_path):
    out, _ = _record(
        tmp_path, recursion_main, ["recursion_main", "countdown_sum"],
        expect=RecursionError,
    )
    root = ET.parse(out).getroot()
    tracebacks = _synthesized_tracebacks(root)
    assert len(tracebacks) == 101  # recursion_main + 100 countdown_sum frames
    for text in tracebacks:
        assert "countdown_sum" in text
        assert "recorder.py" not in text
        assert "_dispatch_trace" not in text


def test_recorded_exception_traceback_unchanged(tmp_path):
    # A normally delivered exception event keeps traceback.format_tb text.
    out, _ = _record(tmp_path, rec_main, ["rec_main", "rec"])
    root = ET.parse(out).getroot()
    texts = [
        e.findtext("exception/traceback") or ""
        for e in root.iter("event") if e.get("type") == "exception"
    ]
    texts += _synthesized_tracebacks(root)
    assert texts
    assert any("in rec" in t for t in texts)


# --- activate_for_current_thread (DynamicPatcher's wrapper) -----------------

def _activate_record(tmp_path, func, targets, already_started=False):
    from focustracer.core.recorder import TraceRecorder

    out = str(tmp_path / f"activate_{func.__name__}.xml")
    recorder = TraceRecorder(
        output_file=out,
        output_format="xml",
        schema_version="2.3",
        detail_level="detailed",
        target_functions=targets,
    )
    if already_started:
        recorder.start()
    with pytest.raises(ValueError):
        with recorder.activate_for_current_thread():
            func()
    return out, recorder


def test_activate_started_here_closes_frames_left_open(tmp_path):
    out, recorder = _activate_record(
        tmp_path, tracing_lost_main, ["tracing_lost_main", "tracing_lost_inner"]
    )
    assert not recorder.enabled
    assert recorder._thread_states == {}
    recorder.save()
    ok, errors = validate_xml_against_xsd(out)
    assert ok, errors
    root = ET.parse(out).getroot()
    main = _scopes(root, "tracing_lost_main")[0]
    inner = _scopes(root, "tracing_lost_inner")[0]
    for scope in (main, inner):
        assert scope.findtext("exception/type") == "ValueError"
        assert scope.findtext("exception/value") == "boom"
    assert "line 93, in tracing_lost_inner" in inner.findtext("exception/traceback")
    assert _children(main, "scope")[0] is inner


def test_activate_not_started_here_leaves_frames_to_owner(tmp_path):
    # The recorder was started by someone else (e.g. TraceContext): the
    # activation does not close frames; the owner does on its own exit.
    _, recorder = _activate_record(
        tmp_path, tracing_lost_main, ["tracing_lost_main", "tracing_lost_inner"],
        already_started=True,
    )
    still_enabled = recorder.enabled
    recorder.stop()
    assert still_enabled
    state = next(iter(recorder._thread_states.values()))
    assert [r.function for r in state.frames] == [
        "tracing_lost_main", "tracing_lost_inner",
    ]
    assert not any(e.get("_closes_frame") for e in recorder.events)
