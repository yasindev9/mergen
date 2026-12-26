"""Smart SPK matching, safe excerpt extraction, portfolio context notes, and event chains."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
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
_LEADING_DATE_RE = re.compile(r"^\s*\d{2}[./]\d{2}[./]\d{4}\s*(?:tarihli\s+)?", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"[.;!?\n]")
_SANCTION_KEYWORDS = (
    "SUC DUYUR",
    "YAPTIRIM",
    "TEDBIR",
    "ISLEM YASAG",
    "LISANS",
    "IDARI PARA CEZA",
)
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
    """Per-event deduplicated source record referenced by short inline tags."""

    ref_id: str
    source_url: str
    published_at: str
    fetched_at: str
    raw_excerpt: str
    event_title: str = ""


@dataclass(frozen=True)
class ChainNode:
    """Single dated node in an entity's chronological event chain."""

    node_type: NodeType
    date: str
    published_at: str
    title: str
    summary: str
    ref_id: str | None = None
    snippet: str | None = None
    portfolio_context: str | None = None
    scope_label: str | None = None
    is_sanction: bool = False
    match_method: str | None = None
    match_score: float | None = None
    weight_prev: float | None = None
    weight_curr: float | None = None
    delta_pts: float | None = None
    repeat_count: int = 1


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
    scope_label: str | None = None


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


def _is_sanction_item(title: str, snippet: str) -> bool:
    norm = normalize_tr_text(f"{title} {snippet}")
    return any(kw in norm for kw in _SANCTION_KEYWORDS)


def extract_context_snippet(
    raw_text: str,
    target: ChainTarget,
    *,
    max_chars: int = 260,
) -> str:
    """Extract a boundary-safe snippet centered on `target` without chopping words mid-way."""
    cleaned = " ".join(raw_text.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return ""

    # Locate the first appearance of ticker, first distinctive word, or company stem.
    norm_cleaned = cleaned.translate(_TR_TRANS).upper()
    probes: list[str] = []
    if target.is_fund:
        core = _core_tokens(target.name)
        if len(core) >= 2:
            probes.append(" ".join(core[:2]))
        probes.append(target.ticker.translate(_TR_TRANS).upper())
    else:
        probes.append(f"({target.ticker.translate(_TR_TRANS).upper()})")
        core = _core_tokens(target.name)
        if len(core) >= 2:
            probes.append(" ".join(core[:2]))
        distinctive = [t for t in core if t not in _GENERIC_SINGLE_TOKENS and len(t) >= 5]
        if distinctive:
            probes.append(distinctive[0])
        probes.append(target.ticker.translate(_TR_TRANS).upper())

    match_pos = -1
    for probe in probes:
        if not probe:
            continue
        idx = norm_cleaned.find(probe)
        if idx != -1:
            match_pos = idx
            break

    if match_pos == -1:
        if len(cleaned) <= max_chars:
            return cleaned
        # Cut cleanly at last full word boundary and mark continuation clearly.
        end = cleaned.rfind(" ", 0, max_chars)
        end = end if end > max_chars // 2 else max_chars
        return f"{cleaned[:end].rstrip(' ,;:-')}…"

    # Expand left to nearest sentence boundary or safe word boundary.
    left_budget = max(40, max_chars // 3)
    raw_start = max(0, match_pos - left_budget)
    start = raw_start
    if raw_start > 0:
        sent_match = None
        for m in _SENTENCE_END_RE.finditer(cleaned, raw_start, match_pos):
            sent_match = m
        if sent_match is not None and sent_match.end() < match_pos:
            start = sent_match.end()
        else:
            ws = cleaned.find(" ", raw_start, match_pos)
            if ws != -1:
                start = ws + 1
    while start < len(cleaned) and cleaned[start] == " ":
        start += 1

    # Expand right to nearest sentence end within `max_chars` (or word boundary).
    hard_end = min(len(cleaned), start + max_chars)
    end = hard_end
    if hard_end < len(cleaned):
        search_from = min(len(cleaned), max(match_pos + 20, start + int(max_chars * 0.6)))
        sent_end = _SENTENCE_END_RE.search(cleaned, search_from, hard_end)
        if sent_end is not None:
            end = sent_end.end()
        else:
            ws_end = cleaned.rfind(" ", match_pos + 10, hard_end)
            if ws_end > start:
                end = ws_end

    snippet = cleaned[start:end].strip(" ,;-")
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    return f"{prefix}{snippet}{suffix}"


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
    if len(core) >= 2:
        first_two = core[:2]
        if any(tok not in _GENERIC_SINGLE_TOKENS for tok in first_two):
            if _contains_token_seq(hay_tokens, first_two):
                return SpkMatch(status="matched", method="exact_title", score=98.0)

    # 3) Exact standalone distinctive brand token kept strictly as `review_candidate`.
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


def _days_between(earlier_iso: str, later_iso: str) -> int:
    try:
        return (date.fromisoformat(later_iso[:10]) - date.fromisoformat(earlier_iso[:10])).days
    except ValueError:
        return 0


def _portfolio_context_note(
    *,
    event_date: str,
    target: ChainTarget,
    fund_code: str,
    event_text: str,
    snapshot_history: list[tuple[str, float | None]],
) -> tuple[str | None, str | None]:
    """Return `(scope_label, factual_context_note)` tying an SPK/KAP event to fund ownership."""
    if target.is_fund:
        norm = normalize_tr_text(event_text)
        mentions_exact_fund = (
            target.ticker.upper() in norm.split()
            or "KATILIM HISSE SENEDI FONU" in norm
        )
        if not mentions_exact_fund:
            raw_words = [w for w in target.name.split() if w.strip()][:2]
            lowered = [
                w.replace("Ö", "ö")
                .replace("Ü", "ü")
                .replace("Ş", "ş")
                .replace("Ç", "ç")
                .replace("Ğ", "ğ")
                .replace("İ", "i")
                .replace("I", "ı")
                .lower()
                .capitalize()
                for w in raw_words
            ]
            mgr_name = " ".join(lowered)
            return (
                f"Yönetim Şirketi ({mgr_name or target.ticker})",
                f"Doğrudan {fund_code} fonu değil; yönetim şirketinin başka bir fon/işlemi.",
            )
        return None, None

    if not snapshot_history:
        return None, None

    # Find last snapshot <= event_date and detect exit / residual zeroing before the event.
    last_exit_date: str | None = None
    last_exit_prev_w: float | None = None
    first_enter_date: str | None = None
    first_enter_w: float | None = None
    prev_w: float | None = None
    active_at_event: tuple[str, float] | None = None

    for snap_date, weight in snapshot_history:
        effective_w = weight if (weight is not None and weight > 0.005) else None
        if snap_date <= event_date:
            if prev_w is not None and effective_w is None:
                last_exit_date = snap_date
                last_exit_prev_w = prev_w
            if effective_w is not None:
                active_at_event = (snap_date, effective_w)
                last_exit_date = None
                last_exit_prev_w = None
        else:
            if prev_w is None and effective_w is not None and first_enter_date is None:
                first_enter_date = snap_date
                first_enter_w = effective_w
        prev_w = effective_w

    if last_exit_date is not None:
        days = _days_between(last_exit_date, event_date)
        prev_txt = f"önceki %{last_exit_prev_w:.2f}" if last_exit_prev_w is not None else "çıkış"
        return (
            None,
            f"{fund_code} bu hisseden {last_exit_date} raporunda çıkmıştı ({prev_txt}) · "
            f"karar {days} gün sonra yayımlandı",
        )
    if active_at_event is not None:
        snap_d, w = active_at_event
        return (
            None,
            f"Olay tarihinde {fund_code} portföyündeydi (%{w:.2f} · {snap_d} raporu)",
        )
    if first_enter_date is not None and first_enter_w is not None:
        days = _days_between(event_date, first_enter_date)
        return (
            None,
            f"{fund_code} bu hisseyi olaydan {days} gün sonraki {first_enter_date} raporunda "
            f"portföye ekledi (%{first_enter_w:.2f})",
        )
    return None, None


def collapse_repeated_disclosures(nodes: tuple[ChainNode, ...]) -> tuple[ChainNode, ...]:
    """Collapse consecutive routine KAP ÖDA items sharing the same topic."""
    result: list[ChainNode] = []
    grouped_oda: dict[str, list[ChainNode]] = {}

    for node in nodes:
        if node.node_type != "kap_oda":
            result.append(node)
            continue
        # Strip ticker prefix (`MAVI · `) and leading date (`22.12.2026 Tarihli `) to group repeats.
        body = node.title.split("·", 1)[1].strip() if "·" in node.title else node.title
        topic = _LEADING_DATE_RE.sub("", body).strip(" .")
        key = normalize_tr_text(topic)
        grouped_oda.setdefault(key, []).append(node)

    for items in grouped_oda.values():
        items.sort(key=lambda n: n.date)
        if len(items) == 1:
            result.append(items[0])
            continue
        latest = items[-1]
        earliest = items[0]
        body = latest.title.split("·", 1)[1].strip() if "·" in latest.title else latest.title
        topic = _LEADING_DATE_RE.sub("", body).strip(" .")
        span = (
            f"{earliest.date} → {latest.date}"
            if earliest.date != latest.date
            else latest.date
        )
        result.append(
            ChainNode(
                node_type="kap_oda",
                date=latest.date,
                published_at=latest.published_at,
                title=f"{len(items)}x {topic} ({span})",
                summary=latest.summary,
                ref_id=latest.ref_id,
                snippet=latest.snippet,
                repeat_count=len(items),
            )
        )

    result.sort(key=lambda n: (n.date, _NODE_ORDER[n.node_type], n.title))
    return tuple(result)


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
    holding_history: dict[str, list[tuple[str, float | None]]] | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
    as_of: str | None = None,
    auto_threshold: float = 88.0,
    review_threshold: float = 78.0,
) -> tuple[list[EntityEventChain], dict[str, CitationSource]]:
    """Build chronological `PDR <-> KAP ODA <-> SPK` chains with per-event citations."""
    sources: dict[str, CitationSource] = {}
    event_key_to_ref: dict[tuple[str, str], str] = {}
    counters = {"KAP": 0, "SPK": 0}
    history_map = holding_history or {}

    def _register_source(prefix: str, ev: RawEventInput) -> str:
        # Key by (prefix, event_id) so distinct items from the same SPK PDF keep their own excerpt.
        key = (prefix, ev.event_id)
        existing = event_key_to_ref.get(key)
        if existing is not None:
            return existing
        counters[prefix] += 1
        ref_id = f"{prefix}-{counters[prefix]:03d}"
        event_key_to_ref[key] = ref_id
        sources[ref_id] = CitationSource(
            ref_id=ref_id,
            source_url=ev.source_url,
            published_at=ev.published_at,
            fetched_at=ev.fetched_at,
            raw_excerpt=ev.raw_excerpt,
            event_title=ev.title,
        )
        return ref_id

    nodes_by_entity: dict[str, list[ChainNode]] = {fund_target.entity_id: []}
    scope_by_entity: dict[str, str] = {}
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

    # 3) Smart-matched SPK bulletin / regulatory items with safe snippet + ownership context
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
            snippet_source = ev.raw_excerpt or ev.summary or ev.title
            snippet = extract_context_snippet(snippet_source, target, max_chars=260)
            scope_label, context_note = _portfolio_context_note(
                event_date=ev.effective_date or ev.published_at,
                target=target,
                fund_code=fund_target.ticker,
                event_text=blob,
                snapshot_history=history_map.get(target.entity_id, []),
            )
            if scope_label and target.is_fund:
                scope_by_entity[target.entity_id] = scope_label
            nodes_by_entity[target.entity_id].append(
                ChainNode(
                    node_type=node_type,
                    date=ev.effective_date or ev.published_at,
                    published_at=ev.published_at,
                    title=ev.title,
                    summary=ev.summary,
                    ref_id=ref_id,
                    snippet=snippet,
                    portfolio_context=context_note,
                    scope_label=scope_label,
                    is_sanction=_is_sanction_item(ev.title, snippet),
                    match_method=match.method,
                    match_score=match.score,
                )
            )

    chains: list[EntityEventChain] = []
    for target in all_targets:
        raw_nodes = sorted(
            nodes_by_entity.get(target.entity_id, []),
            key=lambda n: (n.date, _NODE_ORDER[n.node_type], n.title),
        )
        pdr_cnt = sum(1 for n in raw_nodes if n.node_type.startswith("pdr_"))
        oda_cnt = sum(1 for n in raw_nodes if n.node_type == "kap_oda")
        spk_ok = sum(1 for n in raw_nodes if n.node_type == "spk_matched")
        spk_rev = sum(1 for n in raw_nodes if n.node_type == "spk_review")
        chains.append(
            EntityEventChain(
                entity_id=target.entity_id,
                ticker=target.ticker,
                name=target.name,
                is_fund=target.is_fund,
                latest_weight_pct=latest_holdings.get(target.entity_id),
                nodes=tuple(raw_nodes),
                pdr_changes_count=pdr_cnt,
                disclosure_count=oda_cnt,
                spk_matched_count=spk_ok,
                spk_review_count=spk_rev,
                scope_label=scope_by_entity.get(target.entity_id),
            )
        )

    # Order: sanction-related exit chains first, then fund/PYŞ, then SPK hits & larger weights.
    chains.sort(
        key=lambda c: (
            0 if c.is_fund else 1,
            -sum(1 for n in c.nodes if n.node_type == "spk_matched" and n.is_sanction),
            -c.spk_matched_count,
            -(c.latest_weight_pct or 0.0),
            -c.disclosure_count,
            c.ticker,
        )
    )
    return chains, sources
