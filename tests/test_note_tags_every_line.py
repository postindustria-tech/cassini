"""cassini-qwv9: note() tagged only the FIRST line of a multi-line message --
every continuation line printed bare to stderr. On start-run specifically,
stdout doubles as bin/salesagent-remote-run's own container-name channel, so
a bare line reads as data rather than a message. Caught by a real multi-line
RemoteNotReady message reaching note() for the first time
(tests/test_remote_not_ready_reporting.py's own
test_start_run_prints_nothing_to_stdout_on_a_remote_not_ready)."""

from __future__ import annotations

from cassini.ui import END, INFO, note


class TestNoteTagsEveryLine:
    def test_a_single_line_message_is_unaffected(self, capsys):
        note("one line", INFO)
        assert capsys.readouterr().err == f"{INFO}[sa]{END} one line\n"

    def test_every_line_of_a_multiline_message_is_tagged(self, capsys):
        note("header:\n  - first problem\n  - second problem", INFO)
        err = capsys.readouterr().err
        lines = err.splitlines()
        assert len(lines) == 3, err
        assert all(f"{INFO}[sa]{END}" in ln for ln in lines), (
            f"a continuation line printed without the [sa] tag: {err!r}"
        )

    def test_an_empty_message_still_prints_one_tagged_line(self, capsys):
        """Non-vacuity: splitlines() on "" returns [], which must not make
        this print nothing at all -- the original behavior (one tagged,
        empty line) is preserved."""
        note("", INFO)
        assert capsys.readouterr().err == f"{INFO}[sa]{END} \n"
