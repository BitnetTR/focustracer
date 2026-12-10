"""Regression tests for `focustracer run` when the traced target crashes or exits.

The KIO2 service runs `python -m focustracer run ...` in a subprocess and reads
the return code and the LAST line of stderr as the program's error. When the
target raises, the trace must still be validated and reported, while the exit
status and the trailing traceback stay those of the target.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"

CRASH = """
def divide(a, b):
    return a / b

def main():
    x = 10
    return divide(x, 0)

if __name__ == "__main__":
    main()
"""

EXIT_TEMPLATE = """
import sys

def main():
    y = 1
    return y

if __name__ == "__main__":
    main()
    sys.exit({code})
"""

NORMAL = """
def main():
    total = 0
    for i in range(3):
        total += i
    return total

if __name__ == "__main__":
    print(main())
"""


def _run(tmp_path: Path, source: str) -> tuple[subprocess.CompletedProcess, Path]:
    script = tmp_path / "target.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    out = tmp_path / "trace.xml"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [
            sys.executable, "-m", "focustracer", "run",
            "--target-script", str(script),
            "--function", "main", "--function", "divide",
            "--output", str(out),
        ],
        cwd=str(tmp_path), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, timeout=120,
    )
    return proc, out


def _last_stderr_line(proc: subprocess.CompletedProcess) -> str:
    tail = (proc.stderr or "").strip().splitlines()
    return tail[-1] if tail else ""


def test_crashing_target_is_validated_and_keeps_its_traceback(tmp_path):
    proc, out = _run(tmp_path, CRASH)
    assert proc.returncode == 1
    assert _last_stderr_line(proc) == "ZeroDivisionError: division by zero"
    assert "Traceback (most recent call last)" in proc.stderr
    assert out.exists() and out.stat().st_size > 0
    assert "[*] XML validation: ok" in proc.stdout
    assert "[*] Trace written to" in proc.stdout


@pytest.mark.parametrize("code", [0, 3])
def test_sys_exit_code_is_preserved_and_trace_validated(tmp_path, code):
    proc, out = _run(tmp_path, EXIT_TEMPLATE.format(code=code))
    assert proc.returncode == code
    assert "Traceback" not in proc.stderr
    assert out.exists() and out.stat().st_size > 0
    assert "[*] XML validation: ok" in proc.stdout


def test_normal_run_unchanged(tmp_path):
    proc, out = _run(tmp_path, NORMAL)
    assert proc.returncode == 0
    assert out.exists() and out.stat().st_size > 0
    assert "[*] XML validation: ok" in proc.stdout
    assert "[*] Trace written to" in proc.stdout
    assert "[*] Target manifest written to" in proc.stdout


def test_crash_with_failed_validation_still_raises_original(tmp_path, monkeypatch, capsys):
    """Validation failure is reported but never replaces the target's exception;
    patched targets are always restored."""
    from focustracer import cli
    from focustracer.validate import validator

    monkeypatch.setattr(
        validator, "validate_xml_against_xsd", lambda path: (False, ["forced error"])
    )
    unpatch_calls = []
    original_unpatch = cli.DynamicPatcher.unpatch_all

    def counting_unpatch(self):
        unpatch_calls.append(1)
        return original_unpatch(self)

    monkeypatch.setattr(cli.DynamicPatcher, "unpatch_all", counting_unpatch)

    script = tmp_path / "target.py"
    script.write_text(textwrap.dedent(CRASH), encoding="utf-8")
    out = tmp_path / "trace.xml"
    with pytest.raises(ZeroDivisionError):
        cli.main([
            "run", "--target-script", str(script),
            "--function", "main", "--function", "divide",
            "--output", str(out),
        ])
    captured = capsys.readouterr()
    assert unpatch_calls == [1]
    assert out.exists()
    assert "[*] XML validation: failed" in captured.out
    assert "forced error" in captured.err
