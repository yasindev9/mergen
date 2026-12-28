"""Reversible entity review queue, unmerge, and manual ISIN-to-ticker alias service."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Literal

from rapidfuzz import fuzz

from mergen.config import WorkspacePaths
from mergen.domain.errors import ConfigError
from mergen.domain.ids import deterministic_id, normalize_name_tr
from mergen.domain.models import EntityAlias, utc_now_iso
from mergen.storage import EntityRepository, open_readonly_connection, open_write_connection

ReviewFilter = Literal["pending", "approved", "rejected", "all"]
ReviewDecision = Literal["approved", "rejected"]

_NOISE_NORM_NAMES = frozenset({"", "a s", "t a s", "ve tıc a s", "ve tic a s", "tıcareta s"})
_DISTINCT_ISIN_PREFIXES = (
    "TRE",
    "TRA",
    "TRT",
    "TRF",
    "TRB",
    "TRD",
    "TRN",
    "TRS",
    "TRP",
    "TRQ",
    "TRY",
)


@dataclass(frozen=True)
class ReviewItem:
    id: str
    left_entity_id: str
    left_code: str | None
    left_name: str
    right_entity_id: str
    right_code: str | None
    right_name: str
    match_method: str
    match_score: float
    status: str
    decided_at: str | None
    note: str | None


@dataclass(frozen=True)
class AliasItem:
    id: str
    source_entity_id: str
    canonical_entity_id: str
    canonical_code: str | None
    alias_text: str
    match_method: str
    match_score: float | None
    is_active: bool
    created_at: str


def _ensure_db(paths: WorkspacePaths) -> None:
    if not paths.db_path.exists():
        raise ConfigError(
            f"Veritabanı bulunamadı: {paths.db_path}. Önce `mergen init` çalıştırın."
        )


def _pair_review_id(left_id: str, right_id: str) -> str:
    ordered = sorted((left_id, right_id))
    return deterministic_id("rev", ordered[0], ordered[1])


def scan_review_candidates(paths: WorkspacePaths, *, min_score: float = 82.0) -> int:
    """Deterministically detect ambiguous duplicate company entities into `entity_reviews`."""
    _ensure_db(paths)
    conn = open_write_connection(paths.db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, primary_code, canonical_name, normalized_name
            FROM entities
            WHERE entity_type = 'company'
            ORDER BY id ASC
            """
        ).fetchall()
        existing_ids = {
            str(r[0]) for r in conn.execute("SELECT id FROM entity_reviews").fetchall()
        }
        # Map each entity to its primary ISIN alias if present (distinct ISINs may be OCR glitches).
        isin_by_eid: dict[str, str] = {}
        for r in conn.execute(
            """
            SELECT canonical_entity_id, alias_text FROM entity_aliases
            WHERE is_active = 1 AND alias_text LIKE 'TR%'
            ORDER BY created_at ASC
            """
        ).fetchall():
            isin_by_eid.setdefault(str(r[0]), str(r[1]))

        candidates: list[tuple[str, str, str, str, float]] = []
        for left, right in combinations(rows, 2):
            l_id, l_code = str(left["id"]), str(left["primary_code"] or "").upper()
            r_id, r_code = str(right["id"]), str(right["primary_code"] or "").upper()
            l_norm = str(left["normalized_name"] or "").strip()
            r_norm = str(right["normalized_name"] or "").strip()

            rev_id = _pair_review_id(l_id, r_id)
            if rev_id in existing_ids:
                continue

            # Never auto-suggest merging two distinct valid Turkish ISINs (equities, bonds, funds).
            l_isin = isin_by_eid.get(l_id, "")
            r_isin = isin_by_eid.get(r_id, "")
            if (
                len(l_isin) == 12
                and len(r_isin) == 12
                and l_isin != r_isin
                and l_isin.startswith(_DISTINCT_ISIN_PREFIXES)
                and r_isin.startswith(_DISTINCT_ISIN_PREFIXES)
            ):
                continue

            method = ""
            score = 0.0
            if l_code and r_code and l_code == r_code:
                method = "exact_code"
                score = 100.0
            elif (
                len(l_norm) >= 6
                and len(r_norm) >= 6
                and l_norm not in _NOISE_NORM_NAMES
                and r_norm not in _NOISE_NORM_NAMES
            ):
                ratio = float(fuzz.token_set_ratio(l_norm, r_norm))
                if ratio >= min_score and l_norm[:3] == r_norm[:3]:
                    method = "rapidfuzz"
                    score = round(ratio, 1)

            if not method:
                continue
            candidates.append((rev_id, l_id, r_id, method, score))

        if not candidates:
            return 0

        conn.execute("BEGIN IMMEDIATE;")
        for rev_id, l_id, r_id, method, score in candidates:
            conn.execute(
                """
                INSERT OR IGNORE INTO entity_reviews
                    (id, left_entity_id, right_entity_id, match_method, match_score, status)
                VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (rev_id, l_id, r_id, method, score / 100.0),
            )
        conn.execute("COMMIT;")
        return len(candidates)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def list_reviews(
    paths: WorkspacePaths,
    *,
    status: ReviewFilter = "pending",
    limit: int = 50,
) -> list[ReviewItem]:
    """List entity merge review items filtered by status."""
    _ensure_db(paths)
    ro = open_readonly_connection(paths.db_path)
    try:
        where_clause = "" if status == "all" else "WHERE r.status = ?"
        params: tuple[object, ...] = (limit,) if status == "all" else (status, limit)
        rows = ro.execute(
            f"""
            SELECT r.id, r.left_entity_id, l.primary_code AS left_code,
                   l.canonical_name AS left_name,
                   r.right_entity_id, ri.primary_code AS right_code,
                   ri.canonical_name AS right_name,
                   r.match_method, r.match_score, r.status, r.decided_at, r.note
            FROM entity_reviews r
            JOIN entities l ON l.id = r.left_entity_id
            JOIN entities ri ON ri.id = r.right_entity_id
            {where_clause}
            ORDER BY r.match_score DESC, r.id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [
            ReviewItem(
                id=str(r["id"]),
                left_entity_id=str(r["left_entity_id"]),
                left_code=str(r["left_code"]) if r["left_code"] else None,
                left_name=str(r["left_name"]),
                right_entity_id=str(r["right_entity_id"]),
                right_code=str(r["right_code"]) if r["right_code"] else None,
                right_name=str(r["right_name"]),
                match_method=str(r["match_method"]),
                match_score=float(r["match_score"]),
                status=str(r["status"]),
                decided_at=str(r["decided_at"]) if r["decided_at"] else None,
                note=str(r["note"]) if r["note"] else None,
            )
            for r in rows
        ]
    finally:
        ro.close()


def decide_review(
    paths: WorkspacePaths,
    review_id: str,
    *,
    decision: ReviewDecision,
    note: str | None = None,
) -> ReviewItem:
    """Approve (creating a reversible `manual_review` alias) or reject a review candidate."""
    _ensure_db(paths)
    conn = open_write_connection(paths.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM entity_reviews WHERE id = ?",
            (review_id.strip(),),
        ).fetchone()
        if row is None:
            raise ConfigError(f"İnceleme kaydı bulunamadı: {review_id!r}")

        now = utc_now_iso()
        left_id = str(row["left_entity_id"])
        right_id = str(row["right_entity_id"])
        right_ent = EntityRepository(conn).get_by_id(right_id)
        if right_ent is None:
            raise ConfigError(f"Hedef varlık bulunamadı: {right_id}")

        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            UPDATE entity_reviews
            SET status = ?, decided_at = ?, note = ?
            WHERE id = ?
            """,
            (decision, now, note, str(row["id"])),
        )
        if decision == "approved":
            alias = EntityAlias.create(
                source_entity_id=right_id,
                canonical_entity_id=left_id,
                alias_text=right_ent.canonical_name,
                match_method="manual_review",
                match_score=float(row["match_score"]),
                created_at=now,
            )
            EntityRepository(conn).add_alias(alias)
        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    target_id = review_id.strip()
    items = [
        item
        for item in list_reviews(paths, status="all", limit=10_000)
        if item.id == target_id
    ]
    if not items:
        raise ConfigError(f"Güncellenen inceleme kaydı okunamadı: {review_id!r}")
    return items[0]


def unmerge_alias(
    paths: WorkspacePaths,
    alias_or_review_id: str,
    *,
    note: str | None = None,
) -> AliasItem:
    """Losslessly deactivate a merged alias (`is_active = 0`) by alias ID or review ID."""
    _ensure_db(paths)
    target = alias_or_review_id.strip()
    conn = open_write_connection(paths.db_path)
    try:
        alias_row = conn.execute(
            "SELECT * FROM entity_aliases WHERE id = ?",
            (target,),
        ).fetchone()
        linked_review_id: str | None = None

        if alias_row is None:
            rev_row = conn.execute(
                "SELECT * FROM entity_reviews WHERE id = ?",
                (target,),
            ).fetchone()
            if rev_row is None:
                raise ConfigError(f"Alias veya inceleme kaydı bulunamadı: {target!r}")
            linked_review_id = str(rev_row["id"])
            alias_row = conn.execute(
                """
                SELECT * FROM entity_aliases
                WHERE source_entity_id = ? AND canonical_entity_id = ? AND is_active = 1
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(rev_row["right_entity_id"]), str(rev_row["left_entity_id"])),
            ).fetchone()
            if alias_row is None:
                raise ConfigError(f"Bu inceleme kaydına ait aktif alias bulunamadı: {target!r}")

        alias_id = str(alias_row["id"])
        src_id = str(alias_row["source_entity_id"])
        canon_id = str(alias_row["canonical_entity_id"])
        if src_id == canon_id:
            raise ConfigError(
                "Varlığın kendi doğal alias kaydı `unmerge` ile kapatılamaz."
            )

        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "UPDATE entity_aliases SET is_active = 0 WHERE id = ?",
            (alias_id,),
        )
        if linked_review_id is not None:
            conn.execute(
                "UPDATE entity_reviews SET status = 'rejected', decided_at = ?, note = ? "
                "WHERE id = ?",
                (now, note or "unmerge", linked_review_id),
            )
        else:
            conn.execute(
                """
                UPDATE entity_reviews SET status = 'rejected', decided_at = ?, note = ?
                WHERE left_entity_id = ? AND right_entity_id = ? AND status = 'approved'
                """,
                (now, note or "unmerge", canon_id, src_id),
            )
        conn.execute("COMMIT;")

        ent = EntityRepository(conn).get_by_id(canon_id)
        return AliasItem(
            id=alias_id,
            source_entity_id=src_id,
            canonical_entity_id=canon_id,
            canonical_code=ent.primary_code if ent else None,
            alias_text=str(alias_row["alias_text"]),
            match_method=str(alias_row["match_method"]),
            match_score=(
                float(alias_row["match_score"]) if alias_row["match_score"] is not None else None
            ),
            is_active=False,
            created_at=str(alias_row["created_at"]),
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def add_manual_alias(
    paths: WorkspacePaths,
    isin_or_code: str,
    ticker: str,
    *,
    canonical_name: str | None = None,
) -> AliasItem:
    """Attach a manual `ISIN -> ticker` correction and update primary_code reversibly."""
    _ensure_db(paths)
    lookup = isin_or_code.strip().upper()
    clean_ticker = ticker.strip().upper()
    if not lookup or not clean_ticker:
        raise ConfigError("ISIN/kod ve yeni ticker boş olamaz.")

    conn = open_write_connection(paths.db_path)
    try:
        ent_row = conn.execute(
            """
            SELECT e.* FROM entity_aliases a
            JOIN entities e ON e.id = a.canonical_entity_id
            WHERE UPPER(a.alias_text) = ? AND a.is_active = 1
            ORDER BY a.created_at ASC LIMIT 1
            """,
            (lookup,),
        ).fetchone()
        if ent_row is None:
            ent_row = conn.execute(
                "SELECT * FROM entities WHERE UPPER(primary_code) = ? ORDER BY id ASC LIMIT 1",
                (lookup,),
            ).fetchone()
        if ent_row is None:
            raise ConfigError(f"Varlık bulunamadı: {isin_or_code!r}")

        ent_id = str(ent_row["id"])
        new_name = (canonical_name or str(ent_row["canonical_name"])).strip()
        new_norm = normalize_name_tr(new_name)
        now = utc_now_iso()
        alias = EntityAlias.create(
            source_entity_id=ent_id,
            canonical_entity_id=ent_id,
            alias_text=clean_ticker,
            match_method="manual_review",
            match_score=1.0,
            created_at=now,
        )

        conn.execute("BEGIN IMMEDIATE;")
        EntityRepository(conn).add_alias(alias)
        conn.execute(
            """
            UPDATE entities
            SET primary_code = ?, canonical_name = ?, normalized_name = ?
            WHERE id = ?
            """,
            (clean_ticker, new_name, new_norm, ent_id),
        )
        conn.execute("DELETE FROM entities_fts WHERE entity_id = ?", (ent_id,))
        conn.execute(
            """
            INSERT INTO entities_fts (entity_id, canonical_name, normalized_name, primary_code)
            VALUES (?, ?, ?, ?)
            """,
            (ent_id, new_name, new_norm, clean_ticker),
        )
        conn.execute("COMMIT;")

        return AliasItem(
            id=alias.id,
            source_entity_id=ent_id,
            canonical_entity_id=ent_id,
            canonical_code=clean_ticker,
            alias_text=clean_ticker,
            match_method="manual_review",
            match_score=1.0,
            is_active=True,
            created_at=now,
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def list_aliases(
    paths: WorkspacePaths,
    *,
    query: str | None = None,
    include_inactive: bool = False,
    limit: int = 50,
) -> list[AliasItem]:
    """List active (or all) entity aliases optionally filtered by code/text."""
    _ensure_db(paths)
    ro = open_readonly_connection(paths.db_path)
    try:
        clauses: list[str] = []
        params: list[object] = []
        if not include_inactive:
            clauses.append("a.is_active = 1")
        if query:
            like = f"%{query.strip().upper()}%"
            clauses.append(
                "(UPPER(a.alias_text) LIKE ? OR UPPER(COALESCE(e.primary_code,'')) LIKE ?)"
            )
            params.extend([like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = ro.execute(
            f"""
            SELECT a.*, e.primary_code AS canonical_code
            FROM entity_aliases a
            JOIN entities e ON e.id = a.canonical_entity_id
            {where}
            ORDER BY a.is_active DESC, a.created_at DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        return [
            AliasItem(
                id=str(r["id"]),
                source_entity_id=str(r["source_entity_id"]),
                canonical_entity_id=str(r["canonical_entity_id"]),
                canonical_code=str(r["canonical_code"]) if r["canonical_code"] else None,
                alias_text=str(r["alias_text"]),
                match_method=str(r["match_method"]),
                match_score=float(r["match_score"]) if r["match_score"] is not None else None,
                is_active=bool(r["is_active"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
    finally:
        ro.close()
