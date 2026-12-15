"""Two-hop personalized PageRank over authorized, current L0 evidence only."""

from dataclasses import replace
from time import monotonic
from uuid import UUID

from mem_plugin.engine.models import SearchFilters, SearchHit
from mem_plugin.engine.ports import GraphRepository


def pagerank(
    seeds: dict[UUID, float], edges: dict[UUID, dict[UUID, float]]
) -> dict[UUID, float] | None:
    total = sum(seeds.values())
    restart = {key: value / total for key, value in seeds.items()}
    transitions = {}
    for source, neighbors in edges.items():
        weight = sum(neighbors.values())
        transitions[source] = {dst: w / weight for dst, w in neighbors.items()}
        for dst in neighbors:
            restart.setdefault(dst, 0.0)
    scores = restart
    for _ in range(64):
        reset = 0.2 + 0.8 * sum(v for k, v in scores.items() if k not in transitions)
        updated = {key: reset * r for key, r in restart.items()}
        for source, neighbors in transitions.items():
            for dst, probability in neighbors.items():
                updated[dst] += 0.8 * scores[source] * probability
        if sum(abs(updated[k] - scores[k]) for k in scores) < 1e-5:
            return updated
        scores = updated
    return None


def expand(graph: GraphRepository, hits: list[SearchHit], filters: SearchFilters, k: int):
    deadline = monotonic() + 0.1
    seeds = [hit.node.id for hit in hits if hit.node.level == 0][:5]
    if not seeds:
        return hits, None
    paths = {key: (key,) for key in seeds}
    relations = {key: () for key in seeds}
    frontier = seeds
    nodes, edges = {}, {}
    for _ in range(2):
        if not frontier:
            break
        pending = []
        for src, node, relation, weight in graph.neighbors(tuple(frontier), filters):
            edges.setdefault(src, {})[node.id] = weight
            if node.id not in paths:
                nodes[node.id] = node
                paths[node.id] = (*paths[src], node.id)
                relations[node.id] = (*relations[src], relation)
                pending.append(node.id)
        if monotonic() > deadline:
            return hits, "graph_timeout"
        frontier = pending
    if not edges:
        return hits, None
    scores = pagerank({key: 1 / rank for rank, key in enumerate(seeds, 1)}, edges)
    if scores is None:
        return hits, "graph_not_converged"
    combined = {h.node.id: h for h in hits}
    for rank, key in enumerate(sorted(scores, key=lambda key: (-scores[key], key)), 1):
        hit = combined.get(key)
        if hit is None:
            hit = SearchHit(nodes[key], 0.0, (), path=paths[key], path_relations=relations[key])
        combined[key] = replace(
            hit,
            score=hit.score + 0.5 / (k + rank),
            channels=(*hit.channels, "graph"),
            channel_scores={**hit.channel_scores, "graph": scores[key]},
        )
    first = hits[0].node.id
    return sorted(combined.values(), key=lambda h: (h.node.id != first, -h.score, h.node.id)), None
