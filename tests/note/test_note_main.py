from types import TracebackType
from typing import Any, Self

import pytest

from refinery_watch.note import __main__ as note_main
from refinery_watch.note import job as note_job
from refinery_watch.note.__main__ import REPO_ROOT, main


def test_send_without_config_exits_2_and_names_no_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PG_APP_PASSWORD", "x")
    monkeypatch.setenv("PG_HOST", "127.0.0.1")
    monkeypatch.setenv("NOTE_RECIPIENTS", "not an address")
    assert main(["send"]) == 2
    err = capsys.readouterr().err
    assert "NOTE_RECIPIENTS" in err
    assert "not an address" not in err


def test_an_unknown_command_exits_2() -> None:
    assert main(["post"]) == 2


def test_preview_refuses_a_folder_inside_the_repository() -> None:
    assert main(["preview", "--out", str(REPO_ROOT / "notes")]) == 2


class _Stub:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


@pytest.mark.parametrize(
    ("result", "code"),
    [("sent", 0), ("already_sent", 0), ("already_running", 75), ("send_failed", 1)],
)
def test_send_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result: str,
    code: int,
) -> None:
    monkeypatch.setenv("PG_APP_PASSWORD", "x")
    monkeypatch.setenv("PG_HOST", "127.0.0.1")
    monkeypatch.setenv("NOTE_RECIPIENTS", "desk@example.test")
    monkeypatch.setenv("NOTE_FROM", "notes@example.test")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(note_main, "connect", _Stub)
    monkeypatch.setattr(note_main, "ResendClient", _Stub)
    monkeypatch.setattr(note_job, "run", lambda *args: result)
    assert main(["send", "--no-summary"]) == code
    assert f"note: {result}" in capsys.readouterr().out
