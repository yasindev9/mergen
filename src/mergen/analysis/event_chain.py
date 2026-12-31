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
_BULLETIN_TITLE_RE = re.compile(r"^(SPK\s+\d{4}/\d+)\s*·\s*(.+)$")
_TABLE_TITLE_MARKER = " · [TABLO] "
_COMMON_ABBR_TAILS = frozenset({"A", "T", "II", "V", "VB", "VS", "NO", "BKZ", "BKNZ", "SK", "MD"})
_TABLE_HEADER_MARKERS = (
    "NOMINAL",
    "IHRAC TAVANI",
    "MEVCUT SERMAYE",
    "MEVCUT CIKARILMIS",
    "YENI CIKARILMIS",
    "BEDELSIZ SERMAYE",
    "MEVCUT YENI SATIS",
    "ORTAKLIK SERMAYE",
    "HALKA ACIK ORTAKLIKLARIN PAY",
    "KAYNAK KURULUS",
    "KIRA SERTIFIKASI",
    "VDMK",
    "DEVRALAN",
    "DEVREDILEN",
    "FONUN UNVANI",
    "SATIS TURU",
    "IPC UYGULANAN",
    "VERILEN IPC",
    "TC VERGI",
)
_SANCTION_KEYWORDS = (
    "SUC DUYUR",
    "YAPTIRIM",
    "TEDBIR",
    "ISLEM YASAG",
    "LISANS",
    "IDARI PARA CEZA",
    "GECICI DURDUR",
    "YETKI BELGESININ IPTAL",
    "FAALIYET IZINLERI",
)
_ROUTINE_SPK_MARKERS = (
    "FONLARIN DONUSUM",
    "FONUN DONUSUM",
    "FONLARIN BIRLESME",
    "FONUN BIRLESME",
    "KATILMA PAYLARININ IHRAC",
    "FON KURULUSU",
    "FON DEVIR DEGISIKLIK",
    "BORCLANMA ARACI IHRAC",
    "TASFIYE EDILMELERINE IZIN VERILMESI",
    "DÖNÜŞÜM SONRASI FONUN",
    "DONUSUM SONRASI FONUN",
    "DEVIR SONRASI FONUN",
    "SERMAYE ARTIRIMLAR",
)
_CRITICAL_EVENT_KEYWORDS = (
    "TEDRICI TASFIYE",
    "TASFIYE USUL",
    "TASFIYE KAPSAM",
    "TASFIYESINE KARAR",
    "TASFIYESINE BASLA",
    "OY HAK",
    "ZORUNLU PAY ALIM",
    "YETERLI BAKIYENIN OLUSMAMASI",
    "ODEME YAPILAMAMIS",
    "TEMERRUT",
    "FAALIYETLERININ",
    "GECICI OLARAK DURDURULMA",
    "IPC",
)


def classify_spk_badge(title: str, snippet: str) -> str:
    """Return a concise plain-Turkish event tag for investor-friendly display."""
    norm = normalize_tr_text(f"{title} {snippet}")
    if "SUC DUYUR" in norm:
        return "SUÇ DUYURUSU"
    if "GECICI OLARAK DURDURULMA" in norm or "GECICI DURDUR" in norm:
        return "FAAL. DURDURMA"
    if "YETKI BELGE" in norm and "IPTAL" in norm:
        return "YETKİ İPTALİ"
    if "LISANS" in norm and "IPTAL" in norm:
        return "LİSANS İPTALİ"
    if "TEDRICI TASFIYE" in norm or "TASFIYE USUL" in norm or "TASFIYE KAPSAM" in norm or (
        "TASFIYESINE" in norm and "IZIN VERILMESI" not in norm
    ):
        return "TASFİYE"
    if "YETERLI BAKIYENIN OLUSMAMASI" in norm or "ODENEMED" in norm or "TEMERRUT" in norm:
        return "ÖDEME AKSAMASI"
    if "IDARI PARA CEZA" in norm or "IPC" in norm:
        return "İPC"
    if "ISLEM YASAG" in norm or "YAPTIRIM" in norm or "TEDBIR" in norm:
        return "TEDBİR"
    if "OY HAK" in norm or "ZORUNLU PAY ALIM" in norm:
        return "PAY ALIM / OY"
    if "FON DEVIR" in norm or "DONUSUM" in norm:
        return "DÖNÜŞÜM"
    if "BORCLANMA ARACI" in norm:
        return "BORÇLANMA"
    if "BIRLESME" in norm:
        return "BİRLEŞME"
    if "PAY IHRAC" in norm:
        return "PAY İHRACI"
    if "TASFIYE EDILMELERINE IZIN" in norm:
        return "FON TASFİYE İZNİ"
    return "KARAR"


def is_critical_chain_node(node: ChainNode, *, is_fund_chain: bool = False) -> bool:
    """Distinguish investor-critical events from routine fund conversions/debt ceilings."""
    if node.node_type == "kap_oda":
        norm_oda = normalize_tr_text(node.title)
        return any(
            kw in norm_oda
            for kw in (
                "YETKI BELGESININ IPTAL",
                "FAALIYET IZINLERI",
                "TEDRICI TASFIYE",
                "YETERLI BAKIYENIN OLUSMAMASI",
                "ODEME YAPILAMAMIS",
                "IDARI PARA CEZA",
                "OLAGAN DISI FIYAT",
                "DAVA",
                "TEMERRUT",
            )
        )
    if node.node_type != "spk_matched":
        return False
    # Direct mention of the analyzed fund itself is always investor-relevant.
    if (
        is_fund_chain
        and node.scope_label is None
        and "yer alıyor" in (node.portfolio_context or "")
    ):
        return True
    norm_title = normalize_tr_text(node.title)
    norm_all = normalize_tr_text(f"{node.title} {node.snippet or ''}")
    if any(kw in norm_all for kw in _SANCTION_KEYWORDS):
        return True
    if any(kw in norm_all for kw in _CRITICAL_EVENT_KEYWORDS):
        return True
    if any(rk in norm_title for rk in _ROUTINE_SPK_MARKERS):
        return False
    if any(rk in norm_all for rk in _ROUTINE_SPK_MARKERS):
        return False
    return True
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
        "FON",
        "FONU",
        "SEMSIYE",
        "BIRINCI",
        "IKINCI",
        "UCUNCU",
        "DORDUNCU",
        "BESINCI",
        "SERBEST",
        "HISSE",
        "SENEDI",
        "YONETIM",
        "DEGISKEN",
        "PARA",
        "PIYASASI",
        "KIYMETLI",
        "MADENLER",
        "SEPETI",
        "BORCLANMA",
        "ARACLARI",
        "YOGUN",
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
    ref_ids: tuple[str, ...] = ()
    is_table_row: bool = False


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


def _fold_fund_tokens(tokens: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Normalize Turkish fund-noun inflections (`FONU` -> `FON`) for exact-name checks."""
    return tuple("FON" if t == "FONU" else t for t in tokens)


def _mentions_exact_fund(norm_text: str, target: ChainTarget) -> bool:
    """Return True when `norm_text` names the specific fund (ticker or full title)."""
    hay_tokens = _fold_fund_tokens(norm_text.split())
    ticker = normalize_tr_text(target.ticker).replace(" ", "")
    if len(ticker) >= 3 and ticker in hay_tokens:
        return True
    fund_core = _fold_fund_tokens(_core_tokens(target.name))
    if len(fund_core) >= 3 and _contains_token_seq(hay_tokens, fund_core):
        return True
    # Also tolerate omitting trailing `FON`/`FONU` or `(TL)` parenthetical words.
    core_no_tl = tuple(t for t in fund_core if t != "TL")
    if len(core_no_tl) >= 3 and _contains_token_seq(hay_tokens, core_no_tl):
        return True
    return False


def _core_tokens(name: str) -> list[str]:
    tokens = normalize_tr_text(name).split()
    return [tok for tok in tokens if tok not in _LEGAL_SUFFIX_TOKENS]


def _contains_token_seq(
    haystack_tokens: list[str] | tuple[str, ...],
    needle_tokens: list[str] | tuple[str, ...],
) -> bool:
    n = len(needle_tokens)
    if n == 0 or n > len(haystack_tokens):
        return False
    first = needle_tokens[0]
    limit = len(haystack_tokens) - n + 1
    for i in range(limit):
        if haystack_tokens[i] == first and haystack_tokens[i : i + n] == needle_tokens:
            return True
    return False


def _is_sanction_item(title: str, snippet: str) -> bool:
    norm = normalize_tr_text(f"{title} {snippet}")
    return any(kw in norm for kw in _SANCTION_KEYWORDS)


def _is_sentence_boundary(text: str, pos: int) -> bool:
    """Return True if `text[pos]` ends a real sentence (ignoring `500.`, `A.Ş.`, `II-22.`)."""
    ch = text[pos]
    if ch in "!?;\n":
        return True
    if ch != ".":
        return False
    # Must be followed by whitespace or end-of-string (rules out `500.000`, `II-22.1`, `A.Ş.`).
    if pos + 1 < len(text) and not text[pos + 1].isspace():
        return False
    # Inspect the preceding token; ignore digits (`2.`, `500.`) and short abbreviations.
    left = pos - 1
    while left >= 0 and (text[left].isalnum() or text[left] in "-"):
        left -= 1
    prev_tok = text[left + 1 : pos].translate(_TR_TRANS).upper()
    if not prev_tok or prev_tok[-1].isdigit():
        return False
    if prev_tok in _COMMON_ABBR_TAILS or (len(prev_tok) == 1 and prev_tok.isalpha()):
        return False
    return True


def _find_prev_sentence_start(text: str, lo: int, hi: int) -> int | None:
    best: int | None = None
    for idx in range(lo, hi):
        if _is_sentence_boundary(text, idx):
            best = idx + 1
    return best


def _find_next_sentence_end(text: str, lo: int, hi: int) -> int | None:
    for idx in range(lo, hi):
        if _is_sentence_boundary(text, idx):
            return idx + 1
    return None


def _is_flattened_table(norm_text: str) -> bool:
    hits = sum(1 for marker in _TABLE_HEADER_MARKERS if marker in norm_text)
    return hits >= 2


def extract_context_snippet(
    raw_text: str,
    target: ChainTarget,
    *,
    max_chars: int = 340,
) -> str:
    """Extract a boundary-safe snippet centered on `target` (prose vs flattened PDF table)."""
    # Single-column fund lists (e.g. liquidation/conversion lists titled `Fonun Ünvanı`):
    # keep only the matching line instead of gluing neighboring funds together.
    if "\n" in raw_text and "FONUN UNVANI" in normalize_tr_text(raw_text):
        core = _core_tokens(target.name)
        line_probes = [
            " ".join(core[:2]) if len(core) >= 2 else "",
            target.ticker.translate(_TR_TRANS).upper(),
        ]
        for line in raw_text.splitlines():
            stripped_line = " ".join(line.split()).strip()
            if not stripped_line:
                continue
            norm_line = normalize_tr_text(stripped_line)
            if norm_line == "FONUN UNVANI":
                continue
            if any(p and p in norm_line for p in line_probes):
                return f"Fon: {stripped_line}"

    cleaned = " ".join(raw_text.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return ""

    norm_cleaned = cleaned.translate(_TR_TRANS).upper()
    probes: list[str] = []
    if target.is_fund:
        core = _core_tokens(target.name)
        if len(core) >= 3:
            # Prefer matching the full fund name before manager prefix so long SPK lists
            # anchor on the exact fund line rather than the management company preamble.
            core_no_fon = core[:-1] if core[-1] in ("FON", "FONU") else core
            probes.append(" ".join(core))
            if len(core_no_fon) >= 3:
                probes.append(" ".join(core_no_fon))
        probes.append(target.ticker.translate(_TR_TRANS).upper())
        if len(core) >= 2:
            probes.append(" ".join(core[:2]))
    else:
        core = _core_tokens(target.name)
        if len(core) >= 2:
            probes.append(" ".join(core[:2]))
        probes.append(f"({target.ticker.translate(_TR_TRANS).upper()})")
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

    is_table = _is_flattened_table(norm_cleaned)
    if match_pos == -1:
        if len(cleaned) <= max_chars:
            return f"{cleaned} [PDF tablosu]" if is_table else cleaned
        end = cleaned.rfind(" ", 0, max_chars)
        end = end if end > max_chars // 2 else max_chars
        tail = " [PDF tablosu]" if is_table else ""
        return f"{cleaned[:end].rstrip(' ,;:-')}…{tail}"

    if is_table:
        # For flattened PDF tables, never expand left into neighboring rows.
        start = match_pos
        while start > 0 and not cleaned[start - 1].isspace():
            start -= 1
        table_cap = min(max_chars, 220)
        hard_end = min(len(cleaned), start + table_cap)
        end = hard_end
        if hard_end < len(cleaned):
            ws_end = cleaned.rfind(" ", match_pos + 10, hard_end)
            if ws_end > start:
                end = ws_end
        snippet = cleaned[start:end].strip(" ,;-")
        suffix = "…" if end < len(cleaned) else ""
        return f"{snippet}{suffix} [PDF tablosu — tam satır için kaynak PDF]"

    # Prose decision: start at the target's own sentence (or `a)`/`b)` sub-item marker)
    # so an unrelated preceding item/person is never dragged into the snippet.
    left_budget = max(80, max_chars // 2)
    raw_start = max(0, match_pos - left_budget)
    start = raw_start
    sub_item_match = None
    for m_sub in re.finditer(r"(?:^|\s)([a-zçğıöşü]\)\s+)", cleaned[raw_start:match_pos]):
        sub_item_match = raw_start + m_sub.start(1)
    sent_start = _find_prev_sentence_start(cleaned, raw_start, match_pos)
    if sub_item_match is not None and (sent_start is None or sub_item_match > sent_start):
        start = sub_item_match
    elif sent_start is not None:
        start = sent_start
    elif raw_start > 0:
        ws = cleaned.find(" ", raw_start, match_pos)
        if ws != -1:
            start = ws + 1
    while start < len(cleaned) and cleaned[start] == " ":
        start += 1

    hard_end = min(len(cleaned), start + max_chars)
    end = hard_end
    if hard_end < len(cleaned):
        search_from = min(len(cleaned), max(match_pos + 20, start + int(max_chars * 0.45)))
        sent_end = _find_next_sentence_end(cleaned, search_from, hard_end)
        if sent_end is not None:
            end = sent_end
        else:
            ws_end = cleaned.rfind(" ", match_pos + 10, hard_end)
            if ws_end > start:
                end = ws_end

    snippet = cleaned[start:end].strip(" ,;-")
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    return f"{prefix}{snippet}{suffix}"


@dataclass(frozen=True)
class _PreparedTarget:
    target: ChainTarget
    core: tuple[str, ...]
    ticker_re: re.Pattern[str] | None
    first_two: tuple[str, ...]
    first_two_usable: bool
    brand: str | None
    anchor_len: int
    anchor_phrase: str
    anchor_usable: bool


@dataclass(frozen=True)
class _PreparedEventText:
    raw_upper: str
    hay_tokens: tuple[str, ...]
    hay_set: frozenset[str]


def _prepare_target(target: ChainTarget) -> _PreparedTarget:
    ticker = normalize_tr_text(target.ticker).replace(" ", "")
    ticker_re = (
        re.compile(rf"\(\s*{re.escape(ticker)}\s*\)") if len(ticker) >= 3 else None
    )
    core = tuple(_core_tokens(target.name))
    # Reject empty or tiny-token names (e.g. OCR fragment `A.S.`) so they never match prose.
    if not core or all(len(tok) < 2 for tok in core):
        core = ()
    first_two = core[:2] if len(core) >= 2 else ()
    first_two_usable = bool(first_two) and any(
        tok not in _GENERIC_SINGLE_TOKENS for tok in first_two
    )
    brand: str | None = None
    if not target.is_fund:
        distinctive = [
            tok for tok in core if tok not in _GENERIC_SINGLE_TOKENS and len(tok) >= 6
        ]
        if distinctive:
            brand = distinctive[0]
    anchor_len = min(len(core), 3)
    anchor_slice = core[:anchor_len]
    anchor_usable = anchor_len >= 2 and any(
        tok not in _GENERIC_SINGLE_TOKENS for tok in anchor_slice
    )
    return _PreparedTarget(
        target=target,
        core=core,
        ticker_re=ticker_re,
        first_two=first_two,
        first_two_usable=first_two_usable,
        brand=brand,
        anchor_len=anchor_len,
        anchor_phrase=" ".join(anchor_slice),
        anchor_usable=anchor_usable,
    )


def _prepare_event_text(event_text: str) -> _PreparedEventText:
    raw_upper = event_text.translate(_TR_TRANS).upper()
    norm_text = " ".join(_NON_ALNUM_RE.sub(" ", raw_upper).split())
    hay_tokens = tuple(norm_text.split())
    return _PreparedEventText(
        raw_upper=raw_upper,
        hay_tokens=hay_tokens,
        hay_set=frozenset(hay_tokens),
    )


def _match_prepared(
    ev_prep: _PreparedEventText,
    pt: _PreparedTarget,
    *,
    auto_threshold: float = 88.0,
    review_threshold: float = 78.0,
) -> SpkMatch | None:
    # 1) Explicit ticker inside parentheses — e.g. `(ENJSA)`, `(KRGYO)`, `(FUND)`.
    if pt.ticker_re is not None and pt.ticker_re.search(ev_prep.raw_upper):
        return SpkMatch(status="matched", method="exact_ticker", score=100.0)

    if not pt.core:
        return None

    hay_tokens = ev_prep.hay_tokens
    # 2) Exact full legal core sequence (require >= 2 tokens to avoid clipped 1-word names).
    if len(pt.core) >= 2 and _contains_token_seq(hay_tokens, pt.core):
        return SpkMatch(status="matched", method="exact_title", score=100.0)

    # First two tokens consecutive (e.g. `ALBARAKA PORTFOY`, `ENERJISA ENERJI`, `KARDEMIR KARABUK`)
    if pt.first_two_usable and _contains_token_seq(hay_tokens, pt.first_two):
        return SpkMatch(status="matched", method="exact_title", score=98.0)

    # 3) Exact standalone distinctive brand token kept strictly as `review_candidate`.
    if pt.brand is not None and pt.brand in ev_prep.hay_set:
        return SpkMatch(status="review_candidate", method="brand_token", score=82.0)

    # 4) Sliding-window rapidfuzz check against the 2-3 token leading phrase (handles typos).
    # Guard the leading distinctive token so different founders/companies sharing generic
    # suffixes (e.g. `TEB PORTFOY BIRINCI` vs `TERA PORTFOY BIRINCI`) never collide.
    anchor_len = pt.anchor_len
    if pt.anchor_usable and len(hay_tokens) >= anchor_len:
        lead = pt.core[0]
        first_char = lead[0]
        require_exact_lead = len(lead) <= 4
        anchor_phrase = pt.anchor_phrase
        best_score = 0.0
        for i in range(len(hay_tokens) - anchor_len + 1):
            window_tokens = hay_tokens[i : i + anchor_len]
            win_lead = window_tokens[0]
            if win_lead[0] != first_char:
                continue
            if require_exact_lead:
                if win_lead != lead:
                    continue
            elif float(fuzz.ratio(lead, win_lead)) < 82.0:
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


def match_spk_event_to_target(
    *,
    event_text: str,
    target: ChainTarget,
    auto_threshold: float = 88.0,
    review_threshold: float = 78.0,
) -> SpkMatch | None:
    """Match an SPK bulletin item against a fund/company without single-word false positives."""
    return _match_prepared(
        _prepare_event_text(event_text),
        _prepare_target(target),
        auto_threshold=auto_threshold,
        review_threshold=review_threshold,
    )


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
        if _mentions_exact_fund(norm, target):
            return None, f"Doğrudan {fund_code} fonu bu maddede yer alıyor."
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
            f"Doğrudan {fund_code} adı geçmiyor; yönetim şirketi kapsamındaki "
            "başka bir fon/işlem olabilir.",
        )

    if not snapshot_history:
        return None, None

    # Never claim "added" for events occurring before our earliest PDR snapshot exists.
    ordered_hist = sorted(snapshot_history, key=lambda pair: pair[0])
    earliest_date, earliest_w = ordered_hist[0]
    if event_date < earliest_date:
        if earliest_w is not None and earliest_w > 0.005:
            return (
                None,
                f"İlk rapor ({earliest_date}) öncesi durum bilinmiyor · "
                f"o raporda %{earliest_w:.2f} ağırlıkta",
            )
        return (
            None,
            f"İlk rapor ({earliest_date}) öncesi durum bilinmiyor",
        )

    # Find last snapshot <= event_date and detect exit / residual zeroing before the event.
    last_exit_date: str | None = None
    last_exit_prev_w: float | None = None
    first_enter_date: str | None = None
    first_enter_w: float | None = None
    prev_w: float | None = None
    active_at_event: tuple[str, float] | None = None

    for snap_date, weight in ordered_hist:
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


def compact_chain_nodes(nodes: tuple[ChainNode, ...]) -> tuple[ChainNode, ...]:
    """Group repeated KAP ÖDA topics and multi-item hits from the same SPK bulletin."""
    oda_compacted = collapse_repeated_disclosures(nodes)
    result: list[ChainNode] = []
    spk_groups: dict[tuple[str, str], list[ChainNode]] = {}

    for node in oda_compacted:
        if node.node_type != "spk_matched" or node.is_table_row:
            result.append(node)
            continue
        m = _BULLETIN_TITLE_RE.match(node.title)
        if m is None:
            result.append(node)
            continue
        bulletin = m.group(1)
        spk_groups.setdefault((node.date, bulletin), []).append(node)

    for (ev_date, bulletin), items in spk_groups.items():
        if len(items) == 1:
            one = items[0]
            refs = (one.ref_id,) if one.ref_id else ()
            result.append(
                ChainNode(
                    **{**one.__dict__, "ref_ids": refs}
                )
            )
            continue

        section_parts: list[str] = []
        ref_ids: list[str] = []
        for item in items:
            m = _BULLETIN_TITLE_RE.match(item.title)
            sec = m.group(2).strip() if m else item.title
            if len(sec) > 52:
                sec = f"{sec[:50].rstrip()}…"
            if sec not in section_parts:
                section_parts.append(sec)
            if item.ref_id and item.ref_id not in ref_ids:
                ref_ids.append(item.ref_id)

        # Prefer direct fund mentions over PYŞ-only boilerplate, and prose over flattened tables.
        best_snippet_node = max(
            items,
            key=lambda n: (
                1 if (n.scope_label is None and "yer alıyor" in (n.portfolio_context or "")) else 0,
                0 if (n.snippet and "[PDF tablosu" in n.snippet) else 1,
                len(n.snippet or ""),
            ),
        )
        ctx = best_snippet_node.portfolio_context
        result.append(
            ChainNode(
                node_type="spk_matched",
                date=ev_date,
                published_at=items[0].published_at,
                title=f"{bulletin} · " + " · ".join(section_parts),
                summary=best_snippet_node.summary,
                ref_id=ref_ids[0] if ref_ids else None,
                ref_ids=tuple(ref_ids),
                snippet=best_snippet_node.snippet,
                portfolio_context=ctx,
                scope_label=items[0].scope_label,
                is_sanction=any(i.is_sanction for i in items),
                match_method=items[0].match_method,
                match_score=max(i.match_score or 0.0 for i in items),
                repeat_count=len(items),
            )
        )

    result.sort(key=lambda n: (n.date, _NODE_ORDER[n.node_type], n.title))
    return tuple(result)


def _is_structured_table_event(title: str) -> bool:
    return _TABLE_TITLE_MARKER in title


def _strip_table_marker(title: str) -> str:
    return title.replace(_TABLE_TITLE_MARKER, " · ", 1)


def _extract_bulletin_no(title: str) -> str | None:
    m = _BULLETIN_TITLE_RE.match(title)
    return m.group(1) if m is not None else None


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

    # 3) Smart-matched SPK bulletin / regulatory items.
    # Prefer structured per-row `[TABLO]` events over flattened-text copies from the same bulletin.
    all_targets = [fund_target, *companies]
    prepared_targets = [_prepare_target(t) for t in all_targets]
    filtered_spk = [
        ev
        for ev in spk_events
        if _in_window(ev, window_start=window_start, window_end=window_end, as_of=as_of)
    ]
    ordered_spk = sorted(
        filtered_spk,
        key=lambda e: (
            0 if _is_structured_table_event(e.title) else 1,
            e.published_at,
            e.event_id,
        ),
    )
    matched_table_bulletins: set[tuple[str, str]] = set()
    for ev in ordered_spk:
        is_table_ev = _is_structured_table_event(ev.title)
        clean_title = _strip_table_marker(ev.title) if is_table_ev else ev.title
        bulletin_no = _extract_bulletin_no(clean_title)
        blob = f"{clean_title}\n{ev.summary}\n{ev.raw_excerpt}"
        ev_prep = _prepare_event_text(blob)
        raw_norm = normalize_tr_text(ev.raw_excerpt) if not is_table_ev else ""
        is_flat_copy = (not is_table_ev) and _is_flattened_table(raw_norm)
        for pt in prepared_targets:
            target = pt.target
            if (
                is_flat_copy
                and bulletin_no is not None
                and (target.entity_id, bulletin_no) in matched_table_bulletins
            ):
                continue
            match = _match_prepared(
                ev_prep,
                pt,
                auto_threshold=auto_threshold,
                review_threshold=review_threshold,
            )
            if match is None:
                continue
            if is_table_ev and bulletin_no is not None and match.status == "matched":
                matched_table_bulletins.add((target.entity_id, bulletin_no))
            ref_id = _register_source("SPK", ev)
            node_type = "spk_matched" if match.status == "matched" else "spk_review"
            if is_table_ev and ev.summary.strip():
                snippet = ev.summary.strip()
            else:
                snippet_source = ev.raw_excerpt or ev.summary or clean_title
                snippet = extract_context_snippet(snippet_source, target, max_chars=260)
            scope_label, context_note = _portfolio_context_note(
                event_date=ev.effective_date or ev.published_at,
                target=target,
                fund_code=fund_target.ticker,
                event_text=blob,
                snapshot_history=history_map.get(target.entity_id, []),
            )
            if scope_label and target.is_fund:
                scope_by_entity.setdefault(target.entity_id, scope_label)
            nodes_by_entity[target.entity_id].append(
                ChainNode(
                    node_type=node_type,
                    date=ev.effective_date or ev.published_at,
                    published_at=ev.published_at,
                    title=clean_title,
                    summary=ev.summary,
                    ref_id=ref_id,
                    snippet=snippet,
                    portfolio_context=context_note,
                    scope_label=scope_label,
                    is_sanction=_is_sanction_item(clean_title, snippet),
                    match_method=match.method,
                    match_score=match.score,
                    is_table_row=is_table_ev,
                )
            )

    # Clear fund-level "PYŞ only" scope whenever at least one matched SPK item directly
    # names the fund, so per-item notes accurately distinguish direct vs PYŞ-wide entries.
    fund_nodes = nodes_by_entity.get(fund_target.entity_id, [])
    has_direct_fund_hit = any(
        n.node_type == "spk_matched" and n.scope_label is None for n in fund_nodes
    )
    if has_direct_fund_hit:
        scope_by_entity.pop(fund_target.entity_id, None)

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
