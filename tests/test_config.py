"""The .env loader must cope with files written by Windows editors and shells."""

from __future__ import annotations

import pytest

import config

VARIANTS = {
    "cmd echo (CRLF)": (".env", "ACS_TEST_KEY=abc123\r\n".encode("utf-8")),
    "PowerShell 5 > (UTF-16 LE BOM)": (".env", "ACS_TEST_KEY=abc123\r\n".encode("utf-16")),
    "Notepad UTF-8 with BOM": (".env", "﻿ACS_TEST_KEY=abc123\n".encode("utf-8")),
    "Notepad saved as .env.txt": (".env.txt", b"ACS_TEST_KEY=abc123\n"),
    "quoted + export + comment": (".env", b"# key\nexport ACS_TEST_KEY = \"abc123\"\n"),
}


def test_tests_never_read_the_developer_env_file():
    import os
    assert os.environ.get("ACS_NO_DOTENV") == "1" and not config.GOOGLE_API_KEY


@pytest.mark.parametrize("name", list(VARIANTS))
def test_dotenv_variants(name, tmp_path, monkeypatch):
    fname, data = VARIANTS[name]
    (tmp_path / fname).write_bytes(data)
    monkeypatch.delenv("ACS_TEST_KEY", raising=False)
    monkeypatch.setattr(config, "DOTENV_INFO", {"loaded_from": None, "encoding": None, "keys": [], "empty_keys": [], "lines": 0, "searched": []})
    config._load_dotenv(tmp_path)
    import os
    assert os.environ.get("ACS_TEST_KEY") == "abc123"
    assert config.DOTENV_INFO["loaded_from"].endswith(fname)


def test_empty_real_env_var_does_not_block_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ACS_TEST_KEY=fromfile\n")
    monkeypatch.setenv("ACS_TEST_KEY", "")
    monkeypatch.setattr(config, "DOTENV_INFO", {"loaded_from": None, "encoding": None, "keys": [], "empty_keys": [], "lines": 0, "searched": []})
    config._load_dotenv(tmp_path)
    import os
    assert os.environ["ACS_TEST_KEY"] == "fromfile"
