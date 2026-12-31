"""Unit tests for TR/EN localization catalogs, fallback, and language CLI."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from mergen.cli.app import app
from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.i18n import (
    get_language,
    load_catalog,
    set_active_language,
    set_language,
    t,
)
from mergen.pipeline import run_parse, run_sync


@pytest.fixture(autouse=True)
def _reset_language() -> Iterator[None]:
    set_active_language("en")
    yield
    set_active_language("en")


def test_locale_catalogs_have_matching_keys() -> None:
    tr = load_catalog("tr")
    en = load_catalog("en")
    assert set(tr.keys()) == set(en.keys())
    assert all(val.strip() for val in tr.values())
    assert all(val.strip() for val in en.values())


def test_translation_fallback_and_formatting() -> None:
    assert t("common.error_prefix", lang="tr", code="x") == "Hata (x):"
    assert t("common.error_prefix", lang="en", code="x") == "Error (x):"
    assert t("nonexistent.key", lang="en") == "nonexistent.key"
    # Unknown language falls back safely to default English catalog.
    assert t("help.col_cmd", lang="xx") == "Command"


def test_set_language_preserves_existing_toml_comments(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)
    cfg = paths.config_path
    assert get_language(cfg) == "en"

    set_language(cfg, "tr")
    assert get_language(cfg) == "tr"
    raw = cfg.read_text(encoding="utf-8")
    assert "# mergen yerel çalışma alanı" in raw
    parsed = tomllib.loads(raw)
    assert parsed["workspace"]["default_fund"] == ""
    assert parsed["ui"]["language"] == "tr"

    # Legacy config without [ui] section gets [ui] appended cleanly.
    legacy = tmp_path / "legacy.toml"
    legacy.write_text('[workspace]\ndefault_fund = "RBH"\n', encoding="utf-8")
    assert get_language(legacy) == "en"
    set_language(legacy, "tr")
    assert tomllib.loads(legacy.read_text(encoding="utf-8"))["ui"]["language"] == "tr"

    with pytest.raises(ConfigError):
        set_language(cfg, "de")


def test_cli_language_command_and_data_stays_untranslated(tmp_path: Path) -> None:
    paths = WorkspacePaths(tmp_path / "ws")
    paths.ensure_layout(write_default_config=True)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/tr/fund-detail/TST" in url:
            html = (
                '<html><script>{"profilData":{"fonKodu":"TST",'
                '"fonUnvan":"ÖRNEK KATILIM FONU","isinKodu":"TRTEST000001"}}</script></html>'
            )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        return httpx.Response(200, json={"resultList": []})

    run_sync(
        paths,
        since=date(2026, 6, 1),
        until=date(2026, 6, 5),
        fund_code="TST",
        adapter_ids=["tr_tefas"],
        transport=httpx.MockTransport(handler),
    )
    run_parse(paths)

    runner = CliRunner()
    list_res = runner.invoke(app, ["language", "--list", "--workspace", str(paths.root)])
    assert list_res.exit_code == 0
    assert "Türkçe" in list_res.stdout
    assert "English" in list_res.stdout
    assert "active" in list_res.stdout

    set_res = runner.invoke(app, ["language", "--set", "tr", "--workspace", str(paths.root)])
    assert set_res.exit_code == 0
    assert "Arayüz dili güncellendi: tr" in set_res.stdout

    funds_tr = runner.invoke(app, ["funds", "--workspace", str(paths.root)])
    assert funds_tr.exit_code == 0
    assert "Kayıtlı Fonlar" in funds_tr.stdout
    # Raw Turkish fund name is never translated (Rich may wrap long names at 80 cols).
    assert "ÖRNEK" in funds_tr.stdout
    assert "KATILIM" in funds_tr.stdout
    assert "FONU" in funds_tr.stdout

    bad_res = runner.invoke(app, ["language", "--set", "fr", "--workspace", str(paths.root)])
    assert bad_res.exit_code == 1
