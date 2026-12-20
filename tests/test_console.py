from pathlib import Path

import pytest

from komptine.console import load_company


def test_switch_clears_other_company_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("R2_BUCKET_NAME", "previous-company")
    monkeypatch.setenv("INTERCOMPANY_AUTH_TOKEN", "previous-secret")
    monkeypatch.setenv("TURSO_DATABASE_URL", "previous-db")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "previous-token")
    (tmp_path / "second.env").write_text(
        "export TURSO_DATABASE_URL=libsql://second.example\n"
        "TURSO_AUTH_TOKEN='literal${UNCHANGED}token'\n"
    )
    load_company("second", tmp_path)
    import os

    assert "R2_BUCKET_NAME" not in os.environ
    assert "INTERCOMPANY_AUTH_TOKEN" not in os.environ
    assert os.environ["TURSO_DATABASE_URL"] == "libsql://second.example"
    assert os.environ["TURSO_AUTH_TOKEN"] == "literal${UNCHANGED}token"


@pytest.mark.parametrize("name", ["../mdp", "C:/secret", "mdp.env"])
def test_company_name_cannot_be_a_path(name):
    with pytest.raises(ValueError, match="without a path"):
        load_company(name, Path("."))


def test_duplicate_keys_refused_without_exposing_values(tmp_path):
    (tmp_path / "bad.env").write_text("TURSO_AUTH_TOKEN=secret1\nTURSO_AUTH_TOKEN=secret2\n")
    with pytest.raises(ValueError) as error:
        load_company("bad", tmp_path)
    assert "Duplicate" in str(error.value)
    assert "secret" not in str(error.value)
