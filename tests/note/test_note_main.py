import pytest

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
