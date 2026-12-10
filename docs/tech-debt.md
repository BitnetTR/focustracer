# Technical debt

Known limitations that are recorded on purpose and not fixed yet.
Each entry says what happens, why it is not fixed now, and the proposed next step.

## TD-1: XSD validation fails on traces nested deeper than 256 levels

**Status:** open. Recorded 2026-12-10, after D2.
D2 makes deep traces writable. It does not change validation.

### What happens

- `validate/validator.py` parses the trace with lxml's default parser.
- libxml2 refuses documents nested deeper than 256 elements unless `XML_PARSE_HUGE` is set.
- A trace reaches this depth with about `run --max-depth 250` and above.
  The default `max_depth=100` stays below it.
- The CLI then prints `XML validation: failed` and exits with code 1. It does not print `Trace written to ...`, even though the file was written.
- The error is reported as a syntax error, so it looks like a broken trace:

  ```
  [!] Validation errors:
    - XML sözdizimi hatası: Excessive depth in document: 256 use XML_PARSE_HUGE option, line 8144, column 515 (...)
  ```

- The trace in this case is well-formed. The XSD validation simply never ran.

### Why not `huge_tree=True`

- `etree.XMLParser(huge_tree=True)` would lift the depth limit.
- It also turns off libxml2's other safety limits, for example on text node size.
- This was decided against for now (2026-12-10).

### Proposed fix: report the depth limit separately (not implemented)

The goal is to keep the parser limits as they are, but make the report say which of two cases happened:

- **(a)** the XML is broken;
- **(b)** the XML is well-formed but too deep for the validator, so it was not checked against the XSD.

Facts checked with lxml 6.1.x and libxml2 2.11.9 on Python 3.11.9 and 3.12.10:

- libxml2 has no dedicated error code for this case.
  - The log entry is `domain=PARSER`, `type=ERR_INTERNAL_ERROR` (1).
  - The message starts with `Excessive depth in document: 256`.
  - Detection therefore has to match the type and the message prefix together.
- Use a dedicated `etree.XMLParser()` instance and read `parser.error_log`.
  - `XMLSyntaxError.error_log` also holds entries from earlier parses in the same thread.
  - In a probe, it listed a tag-mismatch error from a different, earlier document.
- When lxml stops at the depth limit, it does not see a real syntax error that comes later in the file.
- Python's standard `xml.parsers.expat` has no depth limit. It can check well-formedness without building a tree.
  - A 300-level well-formed document passed.
  - The same document with a mismatched tag failed: "mismatched tag".
  - The 39 MB `--max-depth 1000` trace passed in under 0.1 s.

Proposed flow in `validate_xml_against_xsd`:

1. Parse with a dedicated default `XMLParser()`, unchanged limits.
2. On `XMLSyntaxError`, check whether the parser's error log contains the depth-limit entry.
   - **No:** return the syntax error as today.
   - **Yes:** run an expat well-formedness pass over the file.
     - **Expat fails:** return a syntax error with expat's message and position.
     - **Expat passes:** return a distinct result saying the XML is well-formed but nested deeper than 256 levels, so XSD validation was not performed. No `huge_tree` is used.
3. For CLI output, the third result would print, for example:
   `[*] XML validation: not performed (nesting deeper than 256 levels; XML is well-formed)`
   The trace path would also still be printed.

Open decisions for the maintainer:

- **Return shape.** `validate_xml_against_xsd` returns `(bool, list[str])` and has 3 call sites in `cli.py` (`run`, `validate`, `slice`). A third state needs either a new return value or a recognisable error string.
- **Exit code** for "not performed": keep 1 (today's behaviour) or use 0, or a separate code. KIO2 may rely on the current exit code.
- **Other parse sites.** `core/loader.py` and other lxml parse sites are not covered. The loader also has its own recursion limit at about 495 levels. See TD-2.

## TD-2: trace loader recursion at about 495 levels

**Status:** open. Recorded 2026-12-10.

- `core/loader.py` (`_parse_scope` ↔ `_parse_child_node`) is recursive.
- It raises `RecursionError` on traces nested about 495 levels deep.
- `display`, `slice` and `reverse` use it.
- Not fixed in D2.

## TD-3: cost of very deep traces

**Status:** open. Recorded 2026-12-10.

- **Time.** `_build_scope_tree` / `_collect_scope_events` take time quadratic in nesting depth.
- **File size.** The pretty-printed XML grows quadratically with depth: about 35 MB at depth 1000, and 857 MB in a depth-5000 probe.
- **Concurrent saves.** `save_to_xml` raises the recursion limit while converting and restores it afterwards. If two recorders save on different threads at the same time, the limit can stay raised.

## TD-4: `--at-exception` picks the deepest exception, not the one that ended the program

**Status:** open. Recorded 2026-12-10, found while checking KIO2 against v1.10.0.

- `core/slicer.py` `_find_exception_criterion` takes the exception of the deepest frame; on equal depth, the later frame.
- A program that catches a `RecursionError` and later fails with another exception is localised at the caught recursion.
  - Probe, Python 3.12: the program catches the recursion in `down`, then `parse("x")` raises an uncaught `ValueError`. KIO2 reports `down` line 2, not `parse`.
- This rule is not new. Since 1.10.0, Python 3.12 records the caught `RecursionError` (the `sys.monitoring` recovery), so its frames, about 100 levels deep, now win.
- Related existing behaviour: a caught exception in a program that then ends normally is also localised (`DONE`, not "clean"). This happens on 3.11 and 3.12.
- Proposed fix (not implemented): prefer the exception that ended the program, the one still open in the outermost recorded frame. Fall back to the deepest frame only when there is none. This changes the slicer criterion, so the KIO2 scenario outcomes must be rechecked.

## TD-5: KIO2 does not report lost tracing (fix belongs in KIO2)

**Status:** open. Recorded 2026-12-10.

- On Python 3.10/3.11, lines after a caught `RecursionError` are not recorded. FocusTracer prints `[!] FocusTracer: tracing was turned off during the run; ...` to stderr.
- A later uncaught exception closes the frames in its traceback at their last recorded line. Probe: KIO2 reports `main` line 7 (`down(0)`), while the real failure is at line 10.
- KIO2's runner keeps only the last stderr line, and only uses it when the trace holds no exception. The warning is therefore never shown and the result keeps full confidence.
- Checked: the warning does not change any KIO2 result. When the program fails, its traceback is still the last part of stderr.
- Proposed fix (not implemented, in KIO2): when stderr contains the warning, add a note to the result and lower its confidence.
