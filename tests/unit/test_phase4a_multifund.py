"""Synthetic tests for Phase 4A multi-fund PDR resolution, wrapping, lots, and EVDS rates."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from mergen.adapters.http import PoliteHttpClient
from mergen.adapters.registry import load_manifest
from mergen.adapters.tr.evds.adapter import EvdsAdapter
from mergen.adapters.tr.kap.adapter import resolve_kap_fund_oid
from mergen.adapters.tr.kap.ocr import OcrCell, OcrRow
from mergen.adapters.tr.kap.pdr_parser import aggregate_pdr_holdings, parse_pdr_rows
from mergen.domain import ConfigError, RawRecord


def _row(page: int, y: float, *items: tuple[float, str]) -> OcrRow:
    return OcrRow(
        page=page,
        y_ratio=y,
        cells=tuple(OcrCell(x_ratio=x, text=t, score=1.0) for x, t in items),
    )


def test_resolve_kap_fund_oid_dynamic_and_missing_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/tr/fund-detail/AAA" in url:
            return httpx.Response(
                200,
                text=(
                    '{"profilData":{"kapLink":'
                    '"https://www.kap.org.tr/tr/fon-bilgileri/genel/aaa-ornek-fon"}}'
                ),
            )
        if "/tr/fon-bilgileri/genel/aaa-ornek-fon" in url:
            return httpx.Response(
                200,
                text='{"generalInfo":{"objId":"4028328d111122223333444455556666","fundType":"SYF"}}',
            )
        if "/tr/fund-detail/BBB" in url:
            return httpx.Response(
                200,
                text=(
                    '{"profilData":{"kapLink":'
                    '"https://www.kap.org.tr/tr/fon-bilgileri/genel/bbb-yabanci-fon"}}'
                ),
            )
        if "/tr/fon-bilgileri/genel/bbb-yabanci-fon" in url:
            return httpx.Response(
                200,
                text='{"generalInfo":{"objId":"33E5FED7E77300EAE0530A4A622B2AEA","fundType":"SYF"}}',
            )
        if "/tr/fund-detail/ZZZ" in url:
            return httpx.Response(200, text="<html>no link here</html>")
        return httpx.Response(404)

    with PoliteHttpClient(
        rate_limit_rps=100.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert resolve_kap_fund_oid(client, "AAA") == "4028328d111122223333444455556666"
        assert resolve_kap_fund_oid(client, "BBB") == "33E5FED7E77300EAE0530A4A622B2AEA"
        with pytest.raises(ConfigError):
            resolve_kap_fund_oid(client, "ZZZ")


def test_digital_pdr_wrapped_isin_lot_aggregation_and_bond_classification() -> None:
    rows = [
        _row(1, 0.70, (0.02, "III-FON"), (0.06, "PORTFÖY"), (0.11, "DEĞERİ"), (0.15, "TABLOSU")),
        _row(1, 0.75, (0.02, "HİSSE"), (0.06, "SENETLERİ")),
        # Wrapped issuer row: numbers sit on y=0.785, ISIN sits on y=0.791
        _row(
            1,
            0.785,
            (0.021, "ALFA"),
            (0.106, "TL"),
            (0.130, "ALFA"),
            (0.813, "44.066.000,00"),
            (0.880, "4,42"),
            (0.912, "3,96"),
            (0.944, "3,94"),
        ),
        _row(1, 0.791, (0.127, "SIGORTA"), (0.236, "TRECUHE00018")),
        _row(1, 0.798, (0.137, "A.Ş.")),
        # Duplicate ISIN purchase lots -> must sum to 1.09%
        _row(
            1,
            0.810,
            (0.021, "BETA"),
            (0.106, "TL"),
            (0.129, "BETA BANK"),
            (0.236, "TRAAKBNK91N6"),
            (0.817, "3.269.750,00"),
            (0.880, "0,33"),
            (0.912, "0,29"),
            (0.944, "0,29"),
        ),
        _row(
            1,
            0.822,
            (0.021, "BETA"),
            (0.106, "TL"),
            (0.129, "BETA BANK"),
            (0.236, "TRAAKBNK91N6"),
            (0.817, "8.917.500,00"),
            (0.880, "0,90"),
            (0.912, "0,80"),
            (0.944, "0,80"),
        ),
        # Money-market bond section -> must NOT be marked equity
        _row(1, 0.850, (0.02, "BORÇLANMA"), (0.10, "SENETLERİ")),
        _row(
            1,
            0.870,
            (0.021, "TRT160627T13"),
            (0.106, "TL"),
            (0.130, "HAZİNE"),
            (0.238, "TRT160627T13"),
            (0.823, "431.955,58"),
            (0.880, "0,05"),
            (0.912, "0,01"),
            (0.944, "0,01"),
        ),
        _row(1, 0.920, (0.02, "IV-FON"), (0.06, "TOPLAM"), (0.11, "DEĞERİ")),
    ]

    parsed, _ = parse_pdr_rows(rows)
    assert len(parsed) == 4
    agg = aggregate_pdr_holdings(parsed)
    assert len(agg) == 3
    by_isin = {h.isin: h for h in agg}

    assert by_isin["TRECUHE00018"].ticker == "ALFA"
    assert by_isin["TRECUHE00018"].ftd_pct == 3.94
    assert by_isin["TRECUHE00018"].is_equity is True

    assert by_isin["TRAAKBNK91N6"].ftd_pct == 1.09
    assert by_isin["TRAAKBNK91N6"].total_value_try == 12_187_250.0
    assert by_isin["TRAAKBNK91N6"].is_equity is True

    assert by_isin["TRT160627T13"].section == "B_BORC"
    assert by_isin["TRT160627T13"].is_equity is False


def test_evds_parses_aofm_policy_rate_as_pct() -> None:
    manifest = load_manifest(
        Path("src/mergen/adapters/tr/evds/manifest.yaml")
    )
    adapter = EvdsAdapter(manifest)
    raw = RawRecord.create(
        adapter_id="tr_evds",
        slot="eod_market",
        source_record_id="TP.APIFON4:2026-12-24",
        source_url="https://evds3.example/aofm",
        payload_format="json",
        payload=json.dumps(
            {
                "series_code": "TP.APIFON4",
                "series_name": "TCMB Ağırlıklı Ortalama Fonlama Maliyeti (AOFM)",
                "price_adjustment": "not_applicable",
                "date": "2026-12-24",
                "value": "42.50",
            },
            ensure_ascii=False,
        ),
        effective_date="2026-12-24",
        published_at="2026-12-24",
        fetched_at="2026-12-28T00:00:00+00:00",
    )
    batch = adapter.parse_raw(raw)
    assert len(batch.observations) == 1
    obs = batch.observations[0]
    assert obs.metric_name == "policy_rate_pct"
    assert obs.unit == "pct"
    assert obs.currency is None
    assert obs.price_adjustment == "not_applicable"
    assert obs.value_num == 42.5


def test_legal_suffix_only_entity_name_never_matches_disclosures() -> None:
    from mergen.analysis import ChainTarget, match_spk_event_to_target

    frag = ChainTarget("c_frag", "FRAG0", "A.S.")
    assert (
        match_spk_event_to_target(
            event_text="Örnek Yatırım Menkul Değerler A.Ş. yeni bildirim yayımladı.",
            target=frag,
        )
        is None
    )
