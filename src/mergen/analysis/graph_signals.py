"""Pure official-graph analytics (`networkx`) and single-item co-occurrence detection.

Architectural invariant:
- Only verified official `edges` rows enter the graph; statistical/ML outputs NEVER enter `edges`.
- Co-occurrence operates strictly on single-item disclosures, structured `[TABLO]` rows, or
  prose decisions — flattened multi-row PDF table blobs are skipped to avoid neighbor leaks.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations

import networkx as nx

from mergen.analysis.event_chain import (
    ChainTarget,
    RawEventInput,
    _is_flattened_table,
    _is_structured_table_event,
    _match_prepared,
    _prepare_event_text,
    _prepare_target,
    _strip_table_marker,
    normalize_tr_text,
)


@dataclass(frozen=True)
class GraphEdgeInput:
    """DB-detached snapshot of a verified official row from the `edges` table."""

    edge_id: str
    src_entity_id: str
    dst_entity_id: str
    relation_type: str
    valid_from: str
    valid_to: str | None
    published_at: str


@dataclass(frozen=True)
class EntityLabel:
    """Lightweight display metadata for graph nodes."""

    entity_id: str
    code: str
    name: str
    entity_type: str


@dataclass(frozen=True)
class GraphNodeMetric:
    """Official-graph centrality summary for a single entity."""

    entity_id: str
    code: str
    name: str
    entity_type: str
    degree: int
    degree_centrality: float
    betweenness_centrality: float
    relation_types: tuple[str, ...]


@dataclass(frozen=True)
class ShortestOfficialPath:
    """Shortest path connecting two entities via verified official `edges` only."""

    src_code: str
    dst_code: str
    path_codes: tuple[str, ...]
    edge_relations: tuple[str, ...]
    hops: int


@dataclass(frozen=True)
class CoOccurrenceSample:
    """Single-event citation proving two entities appeared in the same item/row."""

    event_id: str
    event_date: str
    title: str
    source_url: str


@dataclass(frozen=True)
class CoOccurrencePair:
    """Two entities appearing together inside the same single official event or table row."""

    left_entity_id: str
    left_code: str
    right_entity_id: str
    right_code: str
    event_count: int
    samples: tuple[CoOccurrenceSample, ...] = ()


@dataclass(frozen=True)
class GraphSignalsReport:
    """Combined Phase 3B pure graph & single-item co-occurrence output."""

    node_count: int
    edge_count: int
    connected_components: int
    active_as_of: str | None
    top_nodes: tuple[GraphNodeMetric, ...]
    shared_holdings: tuple[tuple[str, tuple[str, ...]], ...]
    co_occurrences: tuple[CoOccurrencePair, ...]
    sample_paths: tuple[ShortestOfficialPath, ...] = ()


def _is_edge_visible(
    edge: GraphEdgeInput,
    *,
    as_of: str | None,
    active_only: bool,
) -> bool:
    if as_of is not None:
        if edge.published_at[:10] > as_of[:10]:
            return False
        if active_only:
            if edge.valid_from[:10] > as_of[:10]:
                return False
            if edge.valid_to is not None and edge.valid_to[:10] < as_of[:10]:
                return False
    elif active_only and edge.valid_to is not None:
        return False
    return True


def build_official_graph(
    edges: list[GraphEdgeInput],
    entity_labels: dict[str, EntityLabel],
    *,
    as_of: str | None = None,
    active_only: bool = True,
) -> nx.Graph:
    """Build an undirected `networkx` graph strictly from verified official `edges`."""
    graph: nx.Graph = nx.Graph()
    for edge in edges:
        if not _is_edge_visible(edge, as_of=as_of, active_only=active_only):
            continue
        if edge.src_entity_id == edge.dst_entity_id:
            continue
        for eid in (edge.src_entity_id, edge.dst_entity_id):
            if eid not in graph:
                meta = entity_labels.get(eid)
                graph.add_node(
                    eid,
                    code=meta.code if meta else eid[:8],
                    name=meta.name if meta else eid[:8],
                    entity_type=meta.entity_type if meta else "unknown",
                )
        if graph.has_edge(edge.src_entity_id, edge.dst_entity_id):
            data = graph[edge.src_entity_id][edge.dst_entity_id]
            data["relations"].add(edge.relation_type)
            data["edge_ids"].add(edge.edge_id)
        else:
            graph.add_edge(
                edge.src_entity_id,
                edge.dst_entity_id,
                relations={edge.relation_type},
                edge_ids={edge.edge_id},
            )
    return graph


def compute_graph_metrics(
    graph: nx.Graph,
    entity_labels: dict[str, EntityLabel],
    *,
    top_k: int = 10,
) -> list[GraphNodeMetric]:
    """Compute degree and betweenness centrality over the official graph."""
    n_nodes = graph.number_of_nodes()
    if n_nodes == 0:
        return []
    deg_cent = nx.degree_centrality(graph) if n_nodes > 1 else {n: 0.0 for n in graph.nodes()}
    btw_cent = (
        nx.betweenness_centrality(graph, normalized=True)
        if n_nodes > 2
        else {n: 0.0 for n in graph.nodes()}
    )

    metrics: list[GraphNodeMetric] = []
    for node_id in graph.nodes():
        meta = entity_labels.get(node_id)
        rels: set[str] = set()
        for _, _, attrs in graph.edges(node_id, data=True):
            rels.update(attrs.get("relations") or ())
        metrics.append(
            GraphNodeMetric(
                entity_id=str(node_id),
                code=meta.code if meta else str(graph.nodes[node_id].get("code", node_id)),
                name=meta.name if meta else str(graph.nodes[node_id].get("name", node_id)),
                entity_type=(
                    meta.entity_type
                    if meta
                    else str(graph.nodes[node_id].get("entity_type", "unknown"))
                ),
                degree=int(graph.degree(node_id)),
                degree_centrality=round(float(deg_cent.get(node_id, 0.0)), 4),
                betweenness_centrality=round(float(btw_cent.get(node_id, 0.0)), 4),
                relation_types=tuple(sorted(rels)),
            )
        )

    metrics.sort(key=lambda m: (-m.degree, -m.betweenness_centrality, m.code))
    return metrics[:top_k]


def find_shortest_official_path(
    graph: nx.Graph,
    src_entity_id: str,
    dst_entity_id: str,
    entity_labels: dict[str, EntityLabel],
) -> ShortestOfficialPath | None:
    """Return shortest official path connecting two entities, or None if disconnected."""
    if src_entity_id not in graph or dst_entity_id not in graph:
        return None
    if not nx.has_path(graph, src_entity_id, dst_entity_id):
        return None
    node_path: list[str] = [str(n) for n in nx.shortest_path(graph, src_entity_id, dst_entity_id)]
    codes = tuple(
        entity_labels[n].code if n in entity_labels else n[:8] for n in node_path
    )
    rels: list[str] = []
    for u, v in zip(node_path, node_path[1:], strict=False):
        rel_set = graph[u][v].get("relations") or set()
        rels.append("/".join(sorted(rel_set)) if rel_set else "RELATED")
    return ShortestOfficialPath(
        src_code=codes[0],
        dst_code=codes[-1],
        path_codes=codes,
        edge_relations=tuple(rels),
        hops=max(0, len(node_path) - 1),
    )


def find_shared_holdings(
    edges: list[GraphEdgeInput],
    entity_labels: dict[str, EntityLabel],
    *,
    as_of: str | None = None,
    active_only: bool = True,
) -> list[tuple[str, tuple[str, ...]]]:
    """Identify companies held via `HOLDS` by two or more distinct funds (Faz 4 ready)."""
    holders: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        if edge.relation_type != "HOLDS":
            continue
        if not _is_edge_visible(edge, as_of=as_of, active_only=active_only):
            continue
        src_meta = entity_labels.get(edge.src_entity_id)
        if src_meta is not None and src_meta.entity_type != "fund":
            continue
        fund_code = src_meta.code if src_meta else edge.src_entity_id[:8]
        holders[edge.dst_entity_id].add(fund_code)

    shared: list[tuple[str, tuple[str, ...]]] = []
    for company_id, fund_codes in holders.items():
        if len(fund_codes) >= 2:
            c_meta = entity_labels.get(company_id)
            c_code = c_meta.code if c_meta else company_id[:8]
            shared.append((c_code, tuple(sorted(fund_codes))))
    shared.sort(key=lambda item: (-len(item[1]), item[0]))
    return shared


def find_single_item_co_occurrences(
    events: list[RawEventInput],
    targets: list[ChainTarget],
    *,
    as_of: str | None = None,
    auto_threshold: float = 88.0,
    min_count: int = 1,
    max_pairs: int = 20,
    max_samples_per_pair: int = 3,
) -> list[CoOccurrencePair]:
    """Find pairs of targets appearing inside the SAME single event or structured table row.

    Multi-row flattened PDF tables are skipped intentionally so neighboring rows cannot
    produce false co-occurrences (e.g., two unrelated issuers in the same bulletin section).
    """
    prepared = [_prepare_target(t) for t in targets]
    pair_events: dict[tuple[str, str], dict[str, CoOccurrenceSample]] = defaultdict(dict)
    target_by_id = {t.entity_id: t for t in targets}

    for ev in sorted(events, key=lambda e: (e.published_at, e.event_id)):
        if as_of is not None and ev.published_at[:10] > as_of[:10]:
            continue
        is_table_ev = _is_structured_table_event(ev.title)
        if not is_table_ev and ev.event_type in ("bulletin_item", "regulatory_decision"):
            raw_norm = normalize_tr_text(ev.raw_excerpt)
            if _is_flattened_table(raw_norm):
                continue

        clean_title = _strip_table_marker(ev.title) if is_table_ev else ev.title
        blob = f"{clean_title}\n{ev.summary}\n{ev.raw_excerpt}"
        ev_prep = _prepare_event_text(blob)

        matched_ids: list[str] = []
        if ev.entity_id and ev.entity_id in target_by_id:
            matched_ids.append(ev.entity_id)
        for pt in prepared:
            eid = pt.target.entity_id
            if eid in matched_ids:
                continue
            match = _match_prepared(ev_prep, pt, auto_threshold=auto_threshold)
            if match is not None and match.status == "matched":
                matched_ids.append(eid)

        if len(matched_ids) < 2:
            continue

        sample = CoOccurrenceSample(
            event_id=ev.event_id,
            event_date=ev.effective_date or ev.published_at,
            title=clean_title,
            source_url=ev.source_url,
        )
        for left_id, right_id in combinations(sorted(set(matched_ids)), 2):
            pair_events[(left_id, right_id)].setdefault(ev.event_id, sample)

    pairs: list[CoOccurrencePair] = []
    for (left_id, right_id), sample_map in pair_events.items():
        cnt = len(sample_map)
        if cnt < min_count:
            continue
        left_t = target_by_id[left_id]
        right_t = target_by_id[right_id]
        ordered_samples = sorted(
            sample_map.values(), key=lambda s: (s.event_date, s.event_id)
        )[:max_samples_per_pair]
        pairs.append(
            CoOccurrencePair(
                left_entity_id=left_id,
                left_code=left_t.ticker,
                right_entity_id=right_id,
                right_code=right_t.ticker,
                event_count=cnt,
                samples=tuple(ordered_samples),
            )
        )

    pairs.sort(key=lambda p: (-p.event_count, p.left_code, p.right_code))
    return pairs[:max_pairs]


def compute_graph_signals(
    *,
    edges: list[GraphEdgeInput],
    entity_labels: dict[str, EntityLabel],
    events: list[RawEventInput],
    targets: list[ChainTarget],
    as_of: str | None = None,
    active_only: bool = True,
    path_queries: list[tuple[str, str]] | None = None,
    auto_threshold: float = 88.0,
    top_k: int = 10,
    max_pairs: int = 20,
) -> GraphSignalsReport:
    """Compute Phase 3B official-graph metrics and single-item co-occurrences."""
    graph = build_official_graph(edges, entity_labels, as_of=as_of, active_only=active_only)
    top_nodes = tuple(compute_graph_metrics(graph, entity_labels, top_k=top_k))
    shared = tuple(find_shared_holdings(edges, entity_labels, as_of=as_of, active_only=active_only))
    co_occ = tuple(
        find_single_item_co_occurrences(
            events,
            targets,
            as_of=as_of,
            auto_threshold=auto_threshold,
            max_pairs=max_pairs,
        )
    )
    paths: list[ShortestOfficialPath] = []
    for src_id, dst_id in path_queries or []:
        found = find_shortest_official_path(graph, src_id, dst_id, entity_labels)
        if found is not None:
            paths.append(found)

    components = nx.number_connected_components(graph) if graph.number_of_nodes() > 0 else 0
    return GraphSignalsReport(
        node_count=graph.number_of_nodes(),
        edge_count=graph.number_of_edges(),
        connected_components=components,
        active_as_of=as_of,
        top_nodes=top_nodes,
        shared_holdings=shared,
        co_occurrences=co_occ,
        sample_paths=tuple(paths),
    )
