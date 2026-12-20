"""The entry points write UTF-8, whatever the code page of the stream they write to.

A Windows pipe gives Python the ANSI code page (cp1252), which has no « ↔ » or « → »:
``komptine --help`` piped to another program, as an agent's tools run it, raised
UnicodeEncodeError on the match group's « Bank↔document » and printed nothing.
"""

from __future__ import annotations

import io
import sys

from komptine import console
from komptine.cli import main
from komptine.utils import utf8_output


def _pipe(errors: str = "strict") -> io.TextIOWrapper:
    """A stream in the code page a Windows pipe gets."""
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors=errors)


def _written(stream: io.TextIOWrapper) -> str:
    stream.flush()
    return stream.buffer.getvalue().decode("utf-8")


def test_the_help_prints_through_a_windows_pipe(monkeypatch):
    out = _pipe()
    monkeypatch.setattr(sys, "stdout", out)
    assert main.main(["--help"], prog_name="komptine", standalone_mode=False) == 0
    assert "Bank↔document matching commands." in _written(out)


def test_both_streams_keep_their_way_with_errors(monkeypatch):
    out, err = _pipe(), _pipe("backslashreplace")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    utf8_output()
    assert (out.encoding, out.errors) == ("utf-8", "strict")
    assert (err.encoding, err.errors) == ("utf-8", "backslashreplace")
    err.write("→ ↔")
    assert _written(err) == "→ ↔"


def test_no_stream_is_left_alone(monkeypatch):
    """pythonw runs without a console: there is nothing to switch."""
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    utf8_output()


def test_compta_writes_utf8_too(monkeypatch):
    out = _pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "argv", ["compta"])
    console.main()
    assert out.encoding == "utf-8"
    assert "Usage: python -m komptine.console" in _written(out)
