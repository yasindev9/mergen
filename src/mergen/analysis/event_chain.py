"""Smart SPK matching (`rapidfuzz` + full-title rules) and chronological event chains."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from rapidfuzz import fuzz

from mergen.analysis.portfolio_diff import SnapshotDiff

MatchStatus = Literal["matched", "review_candidate"]
NodeType = Literal[
    "pdr_entered",
    "pdr_exited",
    "pdr_increased",
    "pdr_decreased",
    "kap_oda",
    "spk_matched",
    "spk_review",
]

_TR_TRANS = str.maketrans(
    {
        "ç": "C",
        "Ç": "C",
        "ğ": "G",
        "Ğ": "G",
        "ı": "I",
        "I": "I",
        "İ": "I",
        "i": "I",
        "ö": "O",
        "Ö": "O",
        "ş": "S",
        "Ş": "S",
        "ü": "U",
        "Ü": "U",
    }
)
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_LEGAL_SUFFIX_TOKENS = frozenset(
    {
        "A",
        "S",
        "AS",
        "T",
        "TAS",
        "LTD",
        "STI",
        "TIC",
        "TICARET",
        "SAN",
        "SANAYI",
        "SANAYII",
        "VE",
        "SIRKETI",
        "ANONIM",
    }
)
# Common words that can appear in unrelated SPK prose or collide across issuers.
_GENERIC_SINGLE_TOKENS = frozenset(
    {
        "HAREKET",
        "MAVI",
        "ORGE",
        "GUBRE",
        "HOLDING",
        "GRUP",
        "GROUP",
        "ENERJI",
        "INSAAT",
        "TEKNOLOJI",
        "TEKNOLOJILERI",
        "ELEKTRIK",
        "ELEKTRONIK",
        "TAAHHUT",
        "MAKINA",
        "CELIK",
        "KIMYA",
        "CIMENTO",
        "GAYRIMENKUL",
        "YATIRIM",
        "ORTAKLIGI",
        "PORTFOY",
        "YONETIMI",
        "TURKIYE",
        "TURK",
        "BANKASI",
        "GIDA",
        "TARIM",
        "PETROL",
        "DEMIR",
        "KATILIM",
        "SAGLIK",
        "HIZMETLERI",
        "MAGAZALAR",
        "MAGAZACILIK",
        "FABRIKASI",
        "FABRIKALARI",
        "NAKLIYAT",
        "OTOMOTIV",
        "BORU",
        "PROJE",
        "TUKETIM",
        "BIRLESIK",
        "ENDUSTRI",
        "BILISIM",
        "UYGULAMA",
        "TEKNIK",
        "VARLIK",
        "KIRALAMA",
        "ALISVERIS",
        "GENEL",
        "ULUSLARARASI",
        "DIS",
        "MADENCILIK",
        "YAPI",
        "DOKUM",
        "AKARYAKIT",
        "TELEKOMUNIKASYON",
        "ILETISIM",
        "YAYINCILIK",
        "TEKSTIL",
        "KAGIT",
        "AMBALAJ",
        "ILAC",
        "ECZA",
        "ECZANE",
        "MUHENDISLIK",
        "MUHENDISLIGI",
        "URETIM",
        "DAGITIM",
        "SISTEMLERI",
        "COZUMLERI",
        "FINANS",
        "FINANSAL",
        "SIGORTA",
        "EMLAK",
        "KONUT",
        "LOJISTIK",
        "TASIMACILIGI",
        "HAVAYOLLARI",
        "URUNLERI",
        "SERTIFIKASI",
        "NATUREL",
    }
)
# Keep fuzzy comparisons anchored to at least 2 core tokens to avoid generic word hits.
_NODE_ORDER: dict[NodeType, int] = {
    "pdr_entered": 1,
    "pdr_increased": 2,
    "pdr_decreased": 3,
    "pdr_exited": 4,
    "kap_oda": 5,
    "spk_matched": 6,
    "spk_review": 7,
}


@dataclass(frozen=True)
class ChainTarget:
    """Fund or portfolio company for which an event chain is assembled."""

    entity_id: str
    ticker: str
    name: str
    isin: str | None = None
    is_fund: bool = False


@dataclass(frozen=True)
class RawEventInput:
    """DB-detached official event record supplied by pipeline/CLI callers."""

    event_id: str
    entity_id: str | None
    event_type: str  # disclosure | bulletin_item | regulatory_decision | portfolio_report
    effective_date: str
    published_at: str
    fetched_at: str
    title: str
    summary: str
    source_url: str
    raw_excerpt: str


@dataclass(frozen=True)
class SpkMatch:
    """Result of matching a single SPK bulletin/decision item against an entity."""

    status: MatchStatus
    method: str  # exact_ticker | exact_title | fuzzy_title | brand_token
    score: float


@dataclass(frozen=True)
class CitationSource:
    """Deduplicated source record referenced by short inline tags like `[KAP-001]`."""

    ref_id: str
    source_url: str
    published_at: str
    fetched_at: str
    raw_excerpt: str


@dataclass(frozen=True)
class ChainNode:
    """Single dated node in an entity's chronological event chain."""

    node_type: NodeType
    date: str
    published_at: str
    title: str
    summary: str
    ref_id: str | None = None
    match_method: str | None = None
    match_score: float | None = None
    weight_prev: float | None = None
    weight_curr: float | None = None
    delta_pts: float | None = None


@dataclass(frozen=True)
class EntityEventChain:
    """Chronological PDR + KAP ODA + SPK event story for one fund or holding."""

    entity_id: str
    ticker: str
    name: str
    is_fund: bool
    latest_weight_pct: float | None
    nodes: tuple[ChainNode, ...]
    pdr_changes_count: int
    disclosure_count: int
    spk_matched_count: int
    spk_review_count: int


def normalize_tr_text(text: str) -> str:
    """Uppercase with Turkish folding (`İ->I`, `Ş->S`, etc.) and clean whitespace."""
    folded = text.translate(_TR_TRANS).upper()
    cleaned = _NON_ALNUM_RE.sub(" ", folded)
    return " ".join(cleaned.split())


def _core_tokens(name: str) -> list[str]:
    tokens = normalize_tr_text(name).split()
    core = [tok for tok in tokens if tok not in _LEGAL_SUFFIX_TOKENS]
    return core or tokens


def _contains_token_seq(haystack_tokens: list[str], needle_tokens: list[str]) -> bool:
    n = len(needle_tokens)
    if n == 0 or n > len(haystack_tokens):
        return False
    for i in range(len(haystack_tokens) - n + 1):
        if haystack_tokens[i : i + n] == needle_tokens:
            return True
    return False


def match_spk_event_to_target(
    *,
    event_text: str,
    target: ChainTarget,
    auto_threshold: float = 88.0,
    review_threshold: float = 78.0,
) -> SpkMatch | None:
    """Match an SPK bulletin item against a fund/company without single-word false positives."""
    ticker = normalize_tr_text(target.ticker).replace(" ", "")
    raw_upper = event_text.translate(_TR_TRANS).upper()
    norm_text = normalize_tr_text(event_text)
    hay_tokens = norm_text.split()
    hay_set = set(hay_tokens)

    # 1) Explicit ticker inside parentheses — e.g. `(ENJSA)`, `(KRGYO)`, `(RBH)`.
    if len(ticker) >= 3 and re.search(rf"\(\s*{re.escape(ticker)}\s*\)", raw_upper):
        return SpkMatch(status="matched", method="exact_ticker", score=100.0)

    core = _core_tokens(target.name)
    if not core:
        return None

    # 2) Exact full legal core sequence (require >= 2 tokens to avoid clipped 1-word names).
    if len(core) >= 2 and _contains_token_seq(hay_tokens, core):
        return SpkMatch(status="matched", method="exact_title", score=100.0)

    # First two tokens consecutive (e.g. `ALBARAKA PORTFOY`, `ENERJISA ENERJI`, `KARDEMIR KARABUK`)
    # Require at least one non-generic token so e.g. `VARLIK KIRALAMA` never matches generically.
    if len(core) >= 2:
        first_two = core[:2]
        if any(tok not in _GENERIC_SINGLE_TOKENS for tok in first_two):
            if _contains_token_seq(hay_tokens, first_two):
                return SpkMatch(status="matched", method="exact_title", score=98.0)

    # 3) Exact standalone distinctive brand token (e.g. `ENERJISA`, `TUPRAS`, `ASELSAN`).
    #    - Word-boundary matching prevents `ALKIM` -> `ALKIMA` and `HRKET` -> `HAREKETLERI`.
    #    - Kept strictly as `review_candidate` (never auto-`matched`) so e.g. `KARDEMIR`
    #      (could be `KARCL` vs `KRDMD`) is never blindly attached to the wrong issuer.
    if not target.is_fund:
        distinctive = [
            tok for tok in core if tok not in _GENERIC_SINGLE_TOKENS and len(tok) >= 6
        ]
        if distinctive:
            brand = distinctive[0]
            if brand in hay_set:
                return SpkMatch(status="review_candidate", method="brand_token", score=82.0)

    # 4) Sliding-window rapidfuzz check against the 2-3 token leading phrase (handles typos).
    anchor_len = min(len(core), 3)
    if anchor_len >= 2 and len(hay_tokens) >= anchor_len:
        anchor_phrase = " ".join(core[:anchor_len])
        if any(tok not in _GENERIC_SINGLE_TOKENS for tok in core[:anchor_len]):
            best_score = 0.0
            for i in range(len(hay_tokens) - anchor_len + 1):
                window_tokens = hay_tokens[i : i + anchor_len]
                # Require matching first letter to avoid unrelated short-window collisions.
                if window_tokens[0][0] != core[0][0]:
                    continue
                candidate = " ".join(window_tokens)
                score = float(fuzz.ratio(anchor_phrase, candidate))
                if score > best_score:
                    best_score = score
            if best_score >= auto_threshold:
                return SpkMatch(status="matched", method="fuzzy_title", score=round(best_score, 1))
            if best_score >= review_threshold:
                return SpkMatch(
                    status="review_candidate",
                    method="fuzzy_title",
                    score=round(best_score, 1),
                )

    return None


def _in_window(
    ev: RawEventInput,
    *,
    window_start: str | None,
    window_end: str | None,
    as_of: str | None,
) -> bool:
    if as_of and ev.published_at > as_of:
        return False
    ref_date = ev.effective_date or ev.published_at
    if window_start and ref_date < window_start:
        return False
    if window_end and ref_date > window_end:
        return False
    return True


def build_event_chains(
    *,
    fund_target: ChainTarget,
    companies: list[ChainTarget],
    snapshot_diffs: list[SnapshotDiff],
    latest_holdings: dict[str, float],
    disclosures: list[RawEventInput],
    spk_events: list[RawEventInput],
    window_start: str | None = None,
    window_end: str | None = None,
    as_of: str | None = None,
    auto_threshold: float = 88.0,
    review_threshold: float = 78.0,
) -> tuple[list[EntityEventChain], dict[str, CitationSource]]:
    """Build chronological `PDR <-> KAP ODA <-> SPK` chains with short citation tags."""
    sources: dict[str, CitationSource] = {}
    url_to_ref: dict[str, str] = {}
    counters = {"KAP": 0, "SPK": 0}

    def _register_source(prefix: str, ev: RawEventInput) -> str:
        existing = url_to_ref.get(ev.source_url)
        if existing is not None:
            return existing
        counters[prefix] += 1
        ref_id = f"{prefix}-{counters[prefix]:03d}"
        url_to_ref[ev.source_url] = ref_id
        sources[ref_id] = CitationSource(
            ref_id=ref_id,
            source_url=ev.source_url,
            published_at=ev.published_at,
            fetched_at=ev.fetched_at,
            raw_excerpt=ev.raw_excerpt,
        )
        return ref_id

    nodes_by_entity: dict[str, list[ChainNode]] = {fund_target.entity_id: []}
    for comp in companies:
        nodes_by_entity[comp.entity_id] = []

    # 1) Monthly PDR transitions (`entered`, `exited`, `increased`, `decreased`)
    for diff in snapshot_diffs:
        if window_end and diff.to_date > window_end:
            continue
        for chg in diff.changes:
            if chg.status == "unchanged":
                continue
            bucket = nodes_by_entity.setdefault(chg.entity_id, [])
            node_type: NodeType
            if chg.status == "entered":
                node_type = "pdr_entered"
                title = f"Portföye girdi (%{chg.curr_weight_pct or 0.0:.2f})"
            elif chg.status == "exited":
                node_type = "pdr_exited"
                title = f"Portföyden çıktı (önceki %{chg.prev_weight_pct or 0.0:.2f})"
            elif chg.status == "increased":
                node_type = "pdr_increased"
                title = (
                    f"Ağırlık arttı: %{chg.prev_weight_pct or 0.0:.2f} → "
                    f"%{chg.curr_weight_pct or 0.0:.2f} ({chg.delta_pts:+.2f} puan)"
                )
            else:
                node_type = "pdr_decreased"
                title = (
                    f"Ağırlık azaldı: %{chg.prev_weight_pct or 0.0:.2f} → "
                    f"%{chg.curr_weight_pct or 0.0:.2f} ({chg.delta_pts:+.2f} puan)"
                )
            bucket.append(
                ChainNode(
                    node_type=node_type,
                    date=diff.to_date,
                    published_at=diff.to_date,
                    title=title,
                    summary=f"{diff.from_date} → {diff.to_date}",
                    ref_id=f"PDR-{diff.to_date[:7]}",
                    weight_prev=chg.prev_weight_pct,
                    weight_curr=chg.curr_weight_pct,
                    delta_pts=chg.delta_pts,
                )
            )

    # 2) KAP ODA company disclosures
    filtered_disclosures = [
        ev
        for ev in disclosures
        if _in_window(ev, window_start=window_start, window_end=window_end, as_of=as_of)
    ]
    for ev in sorted(filtered_disclosures, key=lambda e: (e.published_at, e.event_id)):
        if ev.entity_id not in nodes_by_entity:
            continue
        ref_id = _register_source("KAP", ev)
        nodes_by_entity[ev.entity_id].append(
            ChainNode(
                node_type="kap_oda",
                date=ev.effective_date or ev.published_at,
                published_at=ev.published_at,
                title=ev.title,
                summary=ev.summary,
                ref_id=ref_id,
            )
        )

    # 3) Smart-matched SPK bulletin / regulatory items
    all_targets = [fund_target, *companies]
    filtered_spk = [
        ev
        for ev in spk_events
        if _in_window(ev, window_start=window_start, window_end=window_end, as_of=as_of)
    ]
    for ev in sorted(filtered_spk, key=lambda e: (e.published_at, e.event_id)):
        blob = f"{ev.title}\n{ev.summary}\n{ev.raw_excerpt}"
        for target in all_targets:
            match = match_spk_event_to_target(
                event_text=blob,
                target=target,
                auto_threshold=auto_threshold,
                review_threshold=review_threshold,
            )
            if match is None:
                continue
            ref_id = _register_source("SPK", ev)
            node_type = "spk_matched" if match.status == "matched" else "spk_review"
            nodes_by_entity[target.entity_id].append(
                ChainNode(
                    node_type=node_type,
                    date=ev.effective_date or ev.published_at,
                    published_at=ev.published_at,
                    title=ev.title,
                    summary=ev.summary,
                    ref_id=ref_id,
                    match_method=match.method,
                    match_score=match.score,
                )
            )

    chains: list[EntityEventChain] = []
    for target in all_targets:
        nodes = sorted(
            nodes_by_entity.get(target.entity_id, []),
            key=lambda n: (n.date, _NODE_ORDER[n.node_type], n.title),
        )
        pdr_cnt = sum(1 for n in nodes if n.node_type.startswith("pdr_"))
        oda_cnt = sum(1 for n in nodes if n.node_type == "kap_oda")
        spk_ok = sum(1 for n in nodes if n.node_type == "spk_matched")
        spk_rev = sum(1 for n in nodes if n.node_type == "spk_review")
        chains.append(
            EntityEventChain(
                entity_id=target.entity_id,
                ticker=target.ticker,
                name=target.name,
                is_fund=target.is_fund,
                latest_weight_pct=latest_holdings.get(target.entity_id),
                nodes=tuple(nodes),
                pdr_changes_count=pdr_cnt,
                disclosure_count=oda_cnt,
                spk_matched_count=spk_ok,
                spk_review_count=spk_rev,
            )
        )

    # Order: fund first, then holdings with SPK matches / PDR turnover / larger weights.
    chains.sort(
        key=lambda c: (
            0 if c.is_fund else 1,
            -c.spk_matched_count,
            -c.disclosure_count,
            -(c.latest_weight_pct or 0.0),
            c.ticker,
        )
    )
    return chains, sources
