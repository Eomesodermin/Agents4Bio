"""Deterministic 2D biological claims network layout and compact JSON payload builder."""

from __future__ import annotations

import collections
import heapq
import math
from typing import Any

MAP_NETWORK_SCHEMA_VERSION = 1
MAP_NETWORK_MAX_NODES = 1500
MAP_NETWORK_MAX_LINKS = 4000
MAP_NETWORK_SAMPLE_PAPERS = 3

_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))
_DIR_CODES = {
    "increase": 0,
    "decrease": 1,
    "null": 2,
}


def _direction_code(link: dict[str, Any]) -> int:
    if not link.get("directions_agree"):
        return 3
    dirs = link.get("directions") or []
    if not dirs:
        return 3
    return _DIR_CODES.get(str(dirs[0]), 3)


def _node_select_key(nid: str, nd: dict[str, Any], deg: int, in_edge: bool) -> tuple[Any, ...]:
    n_papers = int(nd.get("n_papers") or 0)
    n_claims = int(nd.get("n_claims") or 0)
    has_reg = 1 if nd.get("has_registry_id") else 0
    return (
        -(1 if in_edge else 0),
        -(1 if n_papers >= 2 else 0),
        -n_papers,
        -has_reg,
        -deg,
        -n_claims,
        nid,
    )


def _link_select_key(lk: dict[str, Any], deg_by_node: dict[str, int]) -> tuple[Any, ...]:
    is_edge = lk.get("status") == "edge"
    n_papers = int(lk.get("n_papers") or 0)
    n_claims = int(lk.get("n_claims") or 0)
    src = str(lk["source"])
    tgt = str(lk["target"])
    return (
        0 if is_edge else 1,
        -n_papers,
        -n_claims,
        -(deg_by_node.get(src, 0) + deg_by_node.get(tgt, 0)),
        str(lk.get("key") or ""),
    )


def _initial_component_coords(comp: list[int], adj: list[list[int]]) -> tuple[list[float], list[float]]:
    n = len(comp)
    pos_in_comp = {u: i for i, u in enumerate(comp)}
    root = max(comp, key=lambda u: (len(adj[u]), -u))

    dist = [-1] * n
    order: list[int] = []
    q: collections.deque[int] = collections.deque()
    r_pos = pos_in_comp[root]
    dist[r_pos] = 0
    q.append(root)
    while q:
        u = q.popleft()
        order.append(u)
        du = dist[pos_in_comp[u]]
        for v in sorted(adj[u]):
            vp = pos_in_comp.get(v)
            if vp is not None and dist[vp] == -1:
                dist[vp] = du + 1
                q.append(v)

    xs = [0.0] * n
    ys = [0.0] * n
    ring_counts: dict[int, int] = collections.Counter(dist)
    seen_in_ring: dict[int, int] = collections.Counter()
    for rank, u in enumerate(order):
        pi = pos_in_comp[u]
        d = dist[pi]
        if d == 0:
            xs[pi] = 0.0
            ys[pi] = 0.0
            continue
        cnt = max(1, ring_counts[d])
        slot = seen_in_ring[d]
        seen_in_ring[d] = slot + 1
        angle = (2.0 * math.pi * slot) / cnt + d * _GOLDEN_ANGLE
        radius = max(38.0 * d, (cnt * 18.0) / (2.0 * math.pi)) + (slot % 3) * 5.0 + 0.02 * rank
        xs[pi] = radius * math.cos(angle)
        ys[pi] = radius * math.sin(angle)
    return xs, ys


def _layout_component(comp: list[int], adj: list[list[int]]) -> list[tuple[float, float]]:
    n = len(comp)
    if n == 0:
        return []
    if n == 1:
        return [(0.0, 0.0)]
    if n == 2:
        return [(-18.0, 0.0), (18.0, 0.0)]

    pos_in_comp = {u: i for i, u in enumerate(comp)}
    local_edges: list[tuple[int, int]] = []
    for i, u in enumerate(comp):
        for v in adj[u]:
            j = pos_in_comp.get(v)
            if j is not None and i < j:
                local_edges.append((i, j))

    xs, ys = _initial_component_coords(comp, adj)
    k = max(28.0, 42.0 * (1.0 + 0.12 * math.log1p(n)))
    k2 = k * k
    cell_size = 1.25 * k
    cutoff2 = cell_size * cell_size
    n_iters = 70 if n <= 150 else (45 if n <= 400 else 30)
    t_start = max(36.0, k * 1.4)

    for step in range(n_iters):
        temp = t_start * (1.0 - step / n_iters) + 0.5
        dx = [0.0] * n
        dy = [0.0] * n

        if n <= 90:
            for i in range(n):
                xi, yi = xs[i], ys[i]
                for j in range(i + 1, n):
                    rx = xi - xs[j]
                    ry = yi - ys[j]
                    d2 = rx * rx + ry * ry
                    if d2 < 1e-4:
                        ang = ((i * 73 + j * 37) % 360) * (math.pi / 180.0)
                        rx = 0.5 * math.cos(ang)
                        ry = 0.5 * math.sin(ang)
                        d2 = 0.25
                    if d2 > cutoff2 * 4.0:
                        continue
                    f = k2 / d2
                    fx = rx * f
                    fy = ry * f
                    dx[i] += fx
                    dy[i] += fy
                    dx[j] -= fx
                    dy[j] -= fy
        else:
            grid: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
            for i in range(n):
                gx = int(math.floor(xs[i] / cell_size))
                gy = int(math.floor(ys[i] / cell_size))
                grid[(gx, gy)].append(i)
            for i in range(n):
                xi, yi = xs[i], ys[i]
                gx = int(math.floor(xi / cell_size))
                gy = int(math.floor(yi / cell_size))
                for nx in (gx - 1, gx, gx + 1):
                    for ny in (gy - 1, gy, gy + 1):
                        bucket = grid.get((nx, ny))
                        if not bucket:
                            continue
                        stride = max(1, len(bucket) // 24)
                        for j in bucket[::stride]:
                            if j <= i:
                                continue
                            rx = xi - xs[j]
                            ry = yi - ys[j]
                            d2 = rx * rx + ry * ry
                            if d2 < 1e-4:
                                ang = ((i * 73 + j * 37) % 360) * (math.pi / 180.0)
                                rx = 0.5 * math.cos(ang)
                                ry = 0.5 * math.sin(ang)
                                d2 = 0.25
                            elif d2 > cutoff2:
                                continue
                            f = (k2 * stride) / d2
                            fx = rx * f
                            fy = ry * f
                            dx[i] += fx
                            dy[i] += fy
                            dx[j] -= fx
                            dy[j] -= fy

        for i, j in local_edges:
            ax = xs[i] - xs[j]
            ay = ys[i] - ys[j]
            d = math.hypot(ax, ay)
            if d > 1e-6:
                f = (d * d) / k / d
                fx = ax * f
                fy = ay * f
                dx[i] -= fx
                dy[i] -= fy
                dx[j] += fx
                dy[j] += fy

        # Gentle centering gravity keeps disconnected sub-branches compact
        for i in range(n):
            dx[i] -= xs[i] * 0.045
            dy[i] -= ys[i] * 0.045
            disp = math.hypot(dx[i], dy[i])
            if disp > 1e-6:
                step_d = min(disp, temp)
                xs[i] += (dx[i] / disp) * step_d
                ys[i] += (dy[i] / disp) * step_d

    return list(zip(xs, ys))


def _pack_components(
    components: list[list[int]],
    comp_coords: list[list[tuple[float, float]]],
) -> dict[int, tuple[float, float]]:
    if not components:
        return {}

    centered_list: list[list[tuple[float, float]]] = []
    radii: list[float] = []
    for comp, local_pts in zip(components, comp_coords):
        n = len(comp)
        cx = sum(x for x, _ in local_pts) / n
        cy = sum(y for _, y in local_pts) / n
        centered = [(x - cx, y - cy) for x, y in local_pts]
        rad = max((math.hypot(x, y) for x, y in centered), default=0.0) + 24.0
        centered_list.append(centered)
        radii.append(rad)

    max_rad = max(radii)
    total_area = sum((2.0 * r) ** 2 for r in radii)
    target_w = max(2.0 * max_rad, 1.45 * math.sqrt(total_area))

    out: dict[int, tuple[float, float]] = {}
    cur_x = 0.0
    cur_y = 0.0
    row_h = 0.0
    for comp, centered, rad in zip(components, centered_list, radii):
        diam = 2.0 * rad
        if cur_x > 0.0 and cur_x + diam > target_w:
            cur_y += row_h
            cur_x = 0.0
            row_h = 0.0
        px = cur_x + rad
        py = cur_y + rad
        cur_x += diam
        if diam > row_h:
            row_h = diam
        for u, (lx, ly) in zip(comp, centered):
            out[u] = (px + lx, py + ly)

    min_x = min(x for x, _ in out.values())
    max_x = max(x for x, _ in out.values())
    min_y = min(y for _, y in out.values())
    max_y = max(y for _, y in out.values())
    mid_x = 0.5 * (min_x + max_x)
    mid_y = 0.5 * (min_y + max_y)

    centered_out: dict[int, tuple[float, float]] = {}
    for u, (x, y) in out.items():
        rx = round(x - mid_x, 1)
        ry = round(y - mid_y, 1)
        if not (math.isfinite(rx) and math.isfinite(ry)):
            raise ValueError(f"non-finite network coordinate computed for node index {u}")
        centered_out[u] = (rx, ry)
    return centered_out


def _select_connected_nodes(
    connected_ids: set[str],
    nodes_by_id: dict[str, dict[str, Any]],
    deg_full: dict[str, int],
    edge_nodes: set[str],
    raw_links: list[dict[str, Any]],
    max_nodes: int,
) -> set[str]:
    """Select up to `max_nodes` deterministically while expanding along dense links."""
    if len(connected_ids) <= max_nodes:
        return set(connected_ids)

    base_key = {
        nid: _node_select_key(nid, nodes_by_id[nid], deg_full[nid], nid in edge_nodes)
        for nid in connected_ids
    }
    adj_sets: dict[str, set[str]] = collections.defaultdict(set)
    for lk in raw_links:
        src = str(lk["source"])
        tgt = str(lk["target"])
        if src != tgt and src in connected_ids and tgt in connected_ids:
            adj_sets[src].add(tgt)
            adj_sets[tgt].add(src)
    adj = {nid: sorted(neighs) for nid, neighs in adj_sets.items()}

    in_deg: dict[str, int] = collections.Counter()
    heap: list[tuple[int, tuple[Any, ...], str]] = [(0, base_key[nid], nid) for nid in sorted(connected_ids)]
    heapq.heapify(heap)

    selected: set[str] = set()
    while len(selected) < max_nodes and heap:
        neg_in, _bkey, nid = heapq.heappop(heap)
        if nid in selected or -neg_in != in_deg[nid]:
            continue
        selected.add(nid)
        for nb in adj.get(nid, ()):
            if nb not in selected:
                in_deg[nb] += 1
                heapq.heappush(heap, (-in_deg[nb], base_key[nb], nb))
    return selected


def build_map_network_payload(
    cm: dict[str, Any],
    *,
    max_nodes: int = MAP_NETWORK_MAX_NODES,
    max_links: int = MAP_NETWORK_MAX_LINKS,
) -> dict[str, Any]:
    """Build deterministic compact graph JSON payload (`map/graph.json`) from validated `claims_map.json`."""
    if max_nodes <= 0 or max_links <= 0:
        raise ValueError("max_nodes and max_links must be positive")

    raw_nodes = cm.get("nodes") or []
    raw_links = cm.get("links") or []
    nodes_by_id = {str(nd["id"]): nd for nd in raw_nodes}

    deg_full: dict[str, int] = collections.Counter()
    connected_ids: set[str] = set()
    edge_nodes: set[str] = set()
    for lk in raw_links:
        src = str(lk["source"])
        tgt = str(lk["target"])
        if src in nodes_by_id and tgt in nodes_by_id:
            deg_full[src] += 1
            deg_full[tgt] += 1
            connected_ids.add(src)
            connected_ids.add(tgt)
            if lk.get("status") == "edge":
                edge_nodes.add(src)
                edge_nodes.add(tgt)

    if not connected_ids or not raw_links:
        return {
            "v": MAP_NETWORK_SCHEMA_VERSION,
            "meta": {
                "total_nodes": len(raw_nodes),
                "total_links": len(raw_links),
                "shown_nodes": 0,
                "shown_links": 0,
                "components": 0,
                "multi_paper_nodes": 0,
                "edges_2plus": 0,
                "truncated": False,
            },
            "nodes": [],
            "links": [],
        }

    selected_ids = _select_connected_nodes(connected_ids, nodes_by_id, deg_full, edge_nodes, raw_links, max_nodes)

    cand_links = [
        lk
        for lk in raw_links
        if str(lk["source"]) in selected_ids and str(lk["target"]) in selected_ids
    ]
    if len(cand_links) > max_links:
        cand_links = sorted(cand_links, key=lambda lk: _link_select_key(lk, deg_full))[:max_links]
    else:
        cand_links = sorted(cand_links, key=lambda lk: _link_select_key(lk, deg_full))

    active_deg: dict[str, int] = collections.Counter()
    for lk in cand_links:
        active_deg[str(lk["source"])] += 1
        active_deg[str(lk["target"])] += 1

    active_nids = sorted(
        active_deg.keys(),
        key=lambda nid: (
            -(int(nodes_by_id[nid].get("n_papers") or 0)),
            -active_deg[nid],
            -(int(nodes_by_id[nid].get("n_claims") or 0)),
            str(nodes_by_id[nid].get("label") or "").lower(),
            nid,
        ),
    )
    idx_by_id = {nid: idx for idx, nid in enumerate(active_nids)}
    n_active = len(active_nids)

    adj: list[list[int]] = [[] for _ in range(n_active)]
    for lk in cand_links:
        u = idx_by_id[str(lk["source"])]
        v = idx_by_id[str(lk["target"])]
        if u != v:
            adj[u].append(v)
            adj[v].append(u)

    visited = [False] * n_active
    raw_comps: list[list[int]] = []
    for start in range(n_active):
        if visited[start]:
            continue
        comp: list[int] = []
        q: collections.deque[int] = collections.deque([start])
        visited[start] = True
        while q:
            u = q.popleft()
            comp.append(u)
            for v in adj[u]:
                if not visited[v]:
                    visited[v] = True
                    q.append(v)
        comp.sort()
        raw_comps.append(comp)

    raw_comps.sort(
        key=lambda comp: (
            -len(comp),
            -sum(int(nodes_by_id[active_nids[u]].get("n_papers") or 0) for u in comp),
            comp[0],
        )
    )
    comp_id_by_idx = [0] * n_active
    for cid, comp in enumerate(raw_comps):
        for u in comp:
            comp_id_by_idx[u] = cid

    comp_coords = [_layout_component(comp, adj) for comp in raw_comps]
    coords_by_idx = _pack_components(raw_comps, comp_coords)

    node_rows: list[list[Any]] = []
    for idx, nid in enumerate(active_nids):
        nd = nodes_by_id[nid]
        has_reg = 1 if nd.get("has_registry_id") else 0
        key_val = str(nd.get("key") or "") if has_reg else ""
        px, py = coords_by_idx[idx]
        node_rows.append(
            [
                idx,
                str(nd.get("label") or ""),
                str(nd.get("kind") or "other"),
                key_val,
                has_reg,
                int(nd.get("n_papers") or 0),
                int(nd.get("n_claims") or 0),
                active_deg[nid],
                comp_id_by_idx[idx],
                px,
                py,
            ]
        )

    link_rows: list[list[Any]] = []
    for lk in cand_links:
        u = idx_by_id[str(lk["source"])]
        v = idx_by_id[str(lk["target"])]
        status = 1 if lk.get("status") == "edge" else 0
        directed = 1 if lk.get("directed") else 0
        agree = 1 if lk.get("directions_agree", True) else 0
        rule_short = "datasets" if lk.get("independence_rule") == "different_datasets" else "papers"
        sample_papers = [str(p["paper_id"]) for p in (lk.get("papers") or [])[:MAP_NETWORK_SAMPLE_PAPERS]]
        link_rows.append(
            [
                u,
                v,
                status,
                directed,
                _direction_code(lk),
                agree,
                int(lk.get("n_papers") or 0),
                int(lk.get("n_claims") or 0),
                str(lk.get("predicate_family_label") or lk.get("predicate_family") or "relates to"),
                rule_short,
                sample_papers,
            ]
        )

    return {
        "v": MAP_NETWORK_SCHEMA_VERSION,
        "meta": {
            "total_nodes": len(raw_nodes),
            "total_links": len(raw_links),
            "shown_nodes": len(node_rows),
            "shown_links": len(link_rows),
            "components": len(raw_comps),
            "multi_paper_nodes": sum(1 for row in node_rows if row[5] >= 2),
            "edges_2plus": sum(1 for row in link_rows if row[2] == 1),
            "truncated": len(node_rows) < len(connected_ids) or len(link_rows) < len(raw_links),
        },
        "nodes": node_rows,
        "links": link_rows,
    }
