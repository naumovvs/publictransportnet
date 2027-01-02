#!/usr/bin/env python3
"""Structured, reproducible experiment runner for the Krakow public transit digital twin.

Fixes and methodological improvements over the legacy experiment notebooks:
1. Proper physical vs. ghost-link separation (`is_ghost=True` for stop-to-stop corridors
   and tuple-keyed `n.ghost_links[(u, v)] = path_codes`), preventing Dijkstra detours
   from teleporting across other bus lines' shortcut links.
2. Accurate road-detour pathfinding and distance evaluation (`n.define_distance(path, source=...)`),
   fixing the omitted first-edge length bug and enabling valid 1-edge physical detours.
3. Complete multi-segment rerouting via `n.block_link(...)` across all occurrences of severed
   corridors on each affected line (both outbound and inbound), with terminal end-stop
   preservation and full routing-cache invalidation (`n.clear_routing_caches()`).
4. Common Random Numbers (CRN) / paired Monte Carlo protocol: passenger arrival streams and
   OD pairs are generated once per `(loc, iteration)` with deterministic seeds and replayed
   identically across baseline (W0) and all disruption/ablation scenarios (W2, W4, W6).
5. Comprehensive statistical logging (`return_details=True` + per-leg/per-line diagnostics),
   capturing survivorship/stranding metrics, censored all-reachable wait times, ride & total
   travel times, capacity denials, local vs. spillover wait times, and paired hypothesis tests.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
import logging
import math
import random
import sys
import time
from pathlib import Path
from typing import Any

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy import stats as sp_stats


LOGGER = logging.getLogger("krakow_experiment")


# ---------------------------------------------------------------------------
# Configuration & Data Structures
# ---------------------------------------------------------------------------

DEFAULT_SCENARIOS: dict[str, tuple[int, int] | None] = {
    "W0": None,          # Undisrupted baseline network
    "W2": (764, 1520),   # Localized disruption (2 intersecting lines: 109, 100)
    "W4": (4908, 1652),  # Medium disruption (4 intersecting lines: 501, 110, 193, 163)
    "W6": (1617, 218),   # Severe disruption (6 intersecting lines: 501, 442, 193, 163, 142, 172)
}


@dataclass
class ExperimentConfig:
    """Configuration parameters for the Krakow Monte Carlo disruption experiment."""

    data_dir: Path = Path(".")
    repo_root: Path = Path("../..")
    output_dir: Path = Path("results_cleansed")

    scenarios: dict[str, tuple[int, int] | None] = field(
        default_factory=lambda: dict(DEFAULT_SCENARIOS)
    )
    bidirectional_block: bool = False
    window_radius: int = 1
    max_fallback_radius: int = 4
    preserve_end_stops: bool = True
    include_no_skip_ablation: bool = False

    # Fleet & operational parameters
    vehicle_capacity: int = 110
    target_headway_min: float = 15.0
    line_velocity_kmh: float = 25.0
    intermediate_dwell_min: float = 1.0
    end_stop_dwell_min: float = 5.0

    # Stochastic demand & Monte Carlo parameters
    loc_values: tuple[int, ...] = tuple(range(2, 22, 2))
    demand_law: int = 0          # 0: Uniform [loc, loc + scale], 2: Exponential
    demand_scale: float = 2.0
    sim_duration_min: int = 180
    base_early_shift_min: float = 60.0
    jitter_half_width_min: float = 15.0
    n_iterations: int = 100
    master_seed: int = 20260401

    allow_reverse_corridor_fallback: bool = True
    make_plots: bool = True
    verbose: bool = True


@dataclass(frozen=True)
class PassengerRequest:
    """Single pre-generated stochastic trip request for paired scenario replay."""

    appearance_time: float
    origin_code: int
    target_code: int


@dataclass
class BaselineLineSnapshot:
    """Immutable snapshot of a transit line's baseline W0 topology."""

    name: str
    nodes: list[Any]
    end_stops: list[Any]
    cycle_length_km: float
    active_stops_count: int
    stop_visits_per_cycle: int
    turnaround_min: float
    headway_min: float
    vehicles_count: int


# ---------------------------------------------------------------------------
# Environment & Helper Utilities
# ---------------------------------------------------------------------------

def _import_transportnet(repo_root: Path):
    """Imports `transportnet` and `stochastic` after adding `repo_root` to `sys.path`."""
    resolved_root = repo_root.resolve()
    if str(resolved_root) not in sys.path:
        sys.path.insert(0, str(resolved_root))

    from stochastic import stochastic
    from transportnet import line, net, passenger, vehicle

    return net, line, vehicle, passenger, stochastic


def _haversine_km(lat1: float | None, lon1: float | None, lat2: float | None, lon2: float | None) -> float:
    """Fallback great-circle distance [km] if two stops lie in disconnected OSM components."""
    if None in (lat1, lon1, lat2, lon2):
        return 0.5
    r_earth = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2.0) ** 2
    return 2.0 * r_earth * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _line_sort_key(line_name: str) -> tuple[int, int | str]:
    stripped = line_name.strip()
    if stripped.isdigit():
        return (0, int(stripped))
    return (1, stripped)


def _count_active_stops(ln: Any) -> int:
    end_set = set(ln.end_stops)
    detour_set = set(ln.dijkstra_nodes) - end_set
    return len({nd.code for nd in ln.nodes if nd not in detour_set})


def _count_stop_visits_per_cycle(ln: Any) -> int:
    walk = ln._build_cycle_walk()
    if not walk:
        return 0
    cycle_nodes = walk[:-1] if (len(walk) >= 2 and walk[0] is walk[-1]) else walk
    end_set = set(ln.end_stops)
    detour_set = set(ln.dijkstra_nodes) - end_set
    return sum(1 for nd in cycle_nodes if (nd in end_set or nd not in detour_set))


def _format_progress_bar(done: int, total: int, width: int = 24) -> str:
    """Renders an ASCII progress bar like `[############------------]  50/100 ( 50.0%)`."""
    safe_total = max(1, total)
    ratio = min(1.0, max(0.0, done / safe_total))
    filled = int(round(width * ratio))
    bar = "#" * filled + "-" * (width - filled)
    pct = 100.0 * ratio
    num_w = len(str(safe_total))
    return f"[{bar}] {done:{num_w}d}/{safe_total} ({pct:5.1f}%)"


def _format_elapsed(seconds: float) -> str:
    """Formats elapsed time [s] into `Xs` or `MM:SS` / `HH:MM:SS`."""
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    total_sec = int(round(seconds))
    hrs, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


# ---------------------------------------------------------------------------
# Network Construction (In-Memory Coding + Clean Ghost-Link Registration)
# ---------------------------------------------------------------------------

def build_krakow_network(cfg: ExperimentConfig) -> tuple[Any, dict[str, Any]]:
    """Builds the Krakow digital twin without polluting the directory with `*_coded.txt` files."""
    net_mod, line_mod, vehicle_mod, _, _ = _import_transportnet(cfg.repo_root)
    from transportnet import node as node_mod

    net_file = cfg.data_dir / "krakow_net.txt"
    nodes_file = cfg.data_dir / "nodes.txt"
    lines_dir = cfg.data_dir / "lines"

    if not net_file.exists() or not nodes_file.exists() or not lines_dir.exists():
        raise FileNotFoundError(
            f"Expected 'krakow_net.txt', 'nodes.txt', and 'lines/' inside {cfg.data_dir.resolve()}"
        )

    df_net = pd.read_csv(
        net_file,
        names=["start_name", "end_name", "distance"],
        sep="\t",
        header=None,
    ).dropna(subset=["start_name", "end_name", "distance"])
    df_net["start_name"] = df_net["start_name"].astype(int)
    df_net["end_name"] = df_net["end_name"].astype(int)
    df_net["distance"] = df_net["distance"].astype(float)

    # Preserve exact 1-based sorted OSM node coding so edge IDs (764-1520, etc.) match the paper
    osm_nodes = sorted(set(df_net["start_name"]).union(set(df_net["end_name"])))
    graph_codes: dict[int, int] = {osm_id: idx for idx, osm_id in enumerate(osm_nodes, start=1)}
    graph_encodes: dict[int, int] = {idx: osm_id for osm_id, idx in graph_codes.items()}

    df_nodes = pd.read_csv(
        nodes_file,
        names=["node_name", "lat", "lon"],
        sep="\t",
        header=None,
    ).dropna(subset=["node_name", "lat", "lon"])
    df_nodes["node_name"] = df_nodes["node_name"].astype(int)
    coords_by_osm: dict[int, tuple[float, float]] = {
        int(row.node_name): (float(row.lat), float(row.lon))
        for row in df_nodes.itertuples(index=False)
    }

    n = net_mod.Net()

    # 1. Instantiate physical OSM nodes in deterministic coded order
    for coded_id in range(1, len(osm_nodes) + 1):
        osm_id = graph_encodes[coded_id]
        nd = node_mod.Node(code=coded_id, name=str(osm_id))
        if osm_id in coords_by_osm:
            nd.latitude, nd.longitude = coords_by_osm[osm_id]
        n.nodes.append(nd)
        n.nodes_dict[coded_id] = nd

    # 2. Load physical directed OSM road links (`is_ghost=False`)
    for row in df_net.itertuples(index=False):
        u_code = graph_codes[int(row.start_name)]
        v_code = graph_codes[int(row.end_name)]
        n.add_link(
            u_code,
            v_code,
            weight=float(row.distance),
            directed=True,
            is_ghost=False,
        )

    physical_links_count = len(n.links)

    # 3. Discover & group transit line files (ignoring legacy `*_coded.txt` artifacts)
    raw_line_files = [
        p for p in lines_dir.glob("*.txt")
        if "_coded" not in p.name and "#" in p.name
    ]
    line_files_by_num: dict[str, dict[str, Path]] = {}
    for p in raw_line_files:
        line_num, suffix = p.stem.split("#", maxsplit=1)
        line_files_by_num.setdefault(line_num, {})[suffix] = p

    audit_info: dict[str, Any] = {
        "physical_nodes": len(n.nodes),
        "physical_links": physical_links_count,
        "lines_loaded": 0,
        "reverse_corridor_fallbacks": [],
        "disconnected_corridor_fallbacks": [],
        "asymmetric_turnaround_gaps": [],
        "closing_loop_links_added": [],
    }

    def ensure_stop_to_stop_link(src_code: int, tgt_code: int, line_num: str, hint_dist_km: float | None = None) -> None:
        """Registers a stop-to-stop corridor link with `is_ghost=True` if no direct physical link exists."""
        if src_code == tgt_code:
            n.add_link(src_code, tgt_code, weight=0.0, directed=True, is_ghost=True)
            return

        src_nd = n.get_node(src_code)
        tgt_nd = n.get_node(tgt_code)
        existing = n.get_link(src_nd, tgt_nd)

        if existing is not None:
            if not getattr(existing, "is_ghost", False):
                n.ghost_links[(src_code, tgt_code)] = [src_code, tgt_code]
            return

        path_nodes = n.define_path(src_nd, tgt_nd, include_source=True)
        if path_nodes:
            dist_km = round(n.define_distance(path_nodes), 4)
            path_codes = [nd.code for nd in path_nodes]
        else:
            rev_nodes = (
                n.define_path(tgt_nd, src_nd, include_source=True)
                if cfg.allow_reverse_corridor_fallback
                else []
            )
            if rev_nodes:
                dist_km = round(n.define_distance(rev_nodes), 4)
                path_codes = [nd.code for nd in reversed(rev_nodes)]
                audit_info["reverse_corridor_fallbacks"].append(
                    {"line": line_num, "src": src_code, "tgt": tgt_code, "dist_km": dist_km}
                )
            else:
                dist_km = round(
                    hint_dist_km
                    if (hint_dist_km is not None and hint_dist_km > 0)
                    else _haversine_km(src_nd.latitude, src_nd.longitude, tgt_nd.latitude, tgt_nd.longitude),
                    4,
                )
                path_codes = [src_code, tgt_code]
                audit_info["disconnected_corridor_fallbacks"].append(
                    {"line": line_num, "src": src_code, "tgt": tgt_code, "dist_km": dist_km}
                )

        track = [
            (n.get_node(c).latitude, n.get_node(c).longitude)
            for c in path_codes
            if n.get_node(c).latitude is not None
        ]
        n.add_link(
            src_code,
            tgt_code,
            weight=dist_km,
            directed=True,
            track=track,
            is_ghost=True,
        )
        n.ghost_links[(src_code, tgt_code)] = path_codes

    # 4. Build all transit lines in deterministic order
    for line_num in sorted(line_files_by_num.keys(), key=_line_sort_key):
        variants = line_files_by_num[line_num]
        if len(variants) > 1 and "1" in variants and "0" in variants:
            df_0 = pd.read_csv(variants["1"], sep="\t", names=["start", "end", "dist"], header=None)
            df_1 = pd.read_csv(variants["0"], sep="\t", names=["start", "end", "dist"], header=None)

            starts_0 = [graph_codes[int(x)] for x in df_0["start"]]
            ends_0 = [graph_codes[int(x)] for x in df_0["end"]]
            starts_1 = [graph_codes[int(x)] for x in df_1["start"]]
            ends_1 = [graph_codes[int(x)] for x in df_1["end"]]

            if ends_0[-1] != starts_1[0]:
                audit_info["asymmetric_turnaround_gaps"].append(
                    {"line": line_num, "dir1_last_end": ends_0[-1], "dir0_first_start": starts_1[0]}
                )

            line_stops = starts_0 + starts_1 + [ends_1[-1]]
            endpoints = [starts_0[0], starts_1[0]]
        else:
            only_file = variants.get("0") or next(iter(variants.values()))
            df_0 = pd.read_csv(only_file, sep="\t", names=["start", "end", "dist"], header=None)

            start_list = [graph_codes[int(x)] for x in df_0["start"]]
            end_list = [graph_codes[int(x)] for x in df_0["end"]]
            reversed_starts = end_list[::-1]
            reversed_ends = start_list[::-1]

            line_stops = start_list + reversed_starts + [reversed_ends[-1]]
            endpoints = [start_list[0], reversed_starts[0]]

        for idx in range(len(line_stops) - 1):
            ensure_stop_to_stop_link(line_stops[idx], line_stops[idx + 1], line_num)

        if line_stops[0] != line_stops[-1]:
            ensure_stop_to_stop_link(line_stops[-1], line_stops[0], line_num)
            line_stops.append(line_stops[0])
            audit_info["closing_loop_links_added"].append(line_num)

        ln = line_mod.Line(n, line_stops, endpoints)
        ln.same_back_direction = False
        ln.velocity = cfg.line_velocity_kmh
        ln.intermediate_stop_duration = cfg.intermediate_dwell_min
        ln.end_stop_duration = cfg.end_stop_dwell_min
        ln.name = str(line_num)

        tp = ln.turnaround_time
        vehicles_num = 1 if tp <= cfg.target_headway_min else int(tp // cfg.target_headway_min)
        ln.vehicles_number = vehicles_num
        ln.add_vehicles([vehicle_mod.Vehicle(cfg.vehicle_capacity) for _ in range(vehicles_num)])

        n.lines.append(ln)

    n.populate_ghost_paths()
    n.clear_routing_caches()

    audit_info["lines_loaded"] = len(n.lines)
    audit_info["transit_stops"] = len(n.stops)
    audit_info["total_links_with_ghosts"] = len(n.links)
    audit_info["total_fleet_vehicles"] = sum(len(ln.vehicles) for ln in n.lines)

    LOGGER.debug(
        "Loaded Krakow network: %d physical nodes, %d physical links, %d transit stops, %d lines (%d vehicles).",
        audit_info["physical_nodes"],
        audit_info["physical_links"],
        audit_info["transit_stops"],
        audit_info["lines_loaded"],
        audit_info["total_fleet_vehicles"],
    )
    return n, audit_info


# ---------------------------------------------------------------------------
# Snapshot / Reset & Dynamic 4-Phase Dijkstra Rerouting
# ---------------------------------------------------------------------------

def snapshot_baseline_lines(n: Any) -> dict[str, BaselineLineSnapshot]:
    """Captures baseline W0 stop sequences, lengths, turnaround times, and headways."""
    intervals = n.line_intervals
    snapshots: dict[str, BaselineLineSnapshot] = {}
    for ln in n.lines:
        snapshots[ln.name] = BaselineLineSnapshot(
            name=ln.name,
            nodes=ln.nodes[:],
            end_stops=ln.end_stops[:],
            cycle_length_km=float(ln.line_length),
            active_stops_count=_count_active_stops(ln),
            stop_visits_per_cycle=_count_stop_visits_per_cycle(ln),
            turnaround_min=float(ln.turnaround_time),
            headway_min=float(intervals[ln.name]),
            vehicles_count=len(ln.vehicles),
        )
    return snapshots


def _remove_temporary_detour_links(n: Any) -> None:
    """Removes any temporary ghost links and dummy waypoint nodes created during a prior scenario."""
    temp_link_keys = getattr(n, "_temp_detour_link_keys", set())
    for key in list(temp_link_keys):
        lnk = n.links_dict.pop(key, None)
        n._original_link_weights.pop(key, None)
        n.ghost_links.pop(key, None)
        if lnk is not None:
            if lnk in n.links:
                n.links.remove(lnk)
            if lnk in lnk.out_node.out_links:
                lnk.out_node.out_links.remove(lnk)
            if lnk in lnk.in_node.in_links:
                lnk.in_node.in_links.remove(lnk)
    n._temp_detour_link_keys = set()

    temp_node_codes = getattr(n, "_temp_detour_node_codes", set())
    for code in list(temp_node_codes):
        nd = n.nodes_dict.pop(code, None)
        if nd is not None and nd in n.nodes:
            n.nodes.remove(nd)
    n._temp_detour_node_codes = set()


def restore_baseline_network(n: Any, snapshots: dict[str, BaselineLineSnapshot]) -> None:
    """Restores all physical/ghost link weights, line traces, and routing caches to exact W0."""
    _remove_temporary_detour_links(n)
    n.restore_links()
    for ln in n.lines:
        snap = snapshots[ln.name]
        ln.nodes = snap.nodes[:]
        ln.end_stops = snap.end_stops[:]
        ln.dijkstra_nodes = []
        ln.reset()
    n.clear_routing_caches()


def apply_disruption_and_reroute(
    n: Any,
    snapshots: dict[str, BaselineLineSnapshot],
    scenario_name: str,
    blocked_edge: tuple[int, int] | None,
    cfg: ExperimentConfig,
    window_radius_override: int | None = None,
    serve_detour_stops: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Applies edge severing and 4-phase Dijkstra trace reconstruction across all affected lines.

    Guarantees:
    1. Zero state leakage across lines or scenarios: instead of overwriting shared stop-to-stop
       ghost links in `n.links_dict` (which previously unblocked shared corridors for later lines
       in the loop, dropping 1 line in W2 and 4 lines in W6!), any non-stop detour waypoint that
       collides with an opposite-direction stop of the SAME line is routed through an isolated
       virtual waypoint node (`code < 0`), which is cleanly purged by `restore_baseline_network()`.
    2. Clear separation of detour-added stops vs. pruned original stops:
       - `serve_detour_stops=False` (primary `W2`, `W4`, `W6` scenarios): all internal detour
         nodes are non-stop navigational waypoints (`added_detour_stop_visits = 0`,
         `skipped_stop_visits_per_cycle >= 0`).
       - `serve_detour_stops=True` (`W2_noskip`, `W4_noskip`, `W6_noskip` controls with `r=0`):
         zero original stops are pruned (`r=0`), AND buses stop at existing physical transit stops
         (`nd in n.stops`) encountered along the detour street (`added_detour_stop_visits >= 0`).
    """
    restore_baseline_network(n, snapshots)

    if blocked_edge is None:
        return [], []

    radius = cfg.window_radius if window_radius_override is None else window_radius_override
    src_code, tgt_code = blocked_edge

    # Phase 1: Block physical road link(s) + all traversing stop-to-stop ghost corridors
    blocked_phys_edges = n.block_link(src_code, tgt_code, bidirectional=cfg.bidirectional_block)
    if not blocked_phys_edges:
        raise ValueError(f"Scenario {scenario_name}: blocked edge {blocked_edge} not found in network.")

    if not hasattr(n, "_temp_detour_link_keys"):
        n._temp_detour_link_keys = set()
    if not hasattr(n, "_temp_detour_node_codes"):
        n._temp_detour_node_codes = set()
    next_virtual_code = -1

    dijkstra_cache: dict[tuple[int, int], tuple[float, list[int]]] = {}
    affected_lines: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    all_transit_stop_codes = {nd.code for nd in n.stops}

    def register_temp_ghost_step(u_code: int, v_code: int, weight_km: float) -> None:
        existed_before = (u_code, v_code) in n.links_dict
        n.add_link(u_code, v_code, weight=weight_km, directed=True, is_ghost=True)
        if not existed_before:
            n._temp_detour_link_keys.add((u_code, v_code))

    def query_physical_detour(u_code: int, v_code: int) -> tuple[float, list[int]]:
        pair = (u_code, v_code)
        if pair not in dijkstra_cache:
            u_nd = n.get_node(u_code)
            v_nd = n.get_node(v_code)
            path_nodes = n.define_path(u_nd, v_nd, include_source=False)
            dist = n.define_distance(path_nodes, source=u_nd)
            dijkstra_cache[pair] = (dist, [nd.code for nd in path_nodes])
        return dijkstra_cache[pair]

    for ln in n.lines:
        snap = snapshots[ln.name]
        nodes_line = [nd.code for nd in ln.nodes]
        original_stop_codes = set(nodes_line)
        end_stop_codes = {nd.code for nd in ln.end_stops}

        # Per-position flag: True = scheduled stop visit, False = non-stop navigational waypoint
        is_stop_visit = [True] * len(nodes_line)

        skipped_stops: list[int] = []
        added_detour_stops: list[int] = []
        rerouted_segments = 0
        widened_window_used = False

        max_guards = len(nodes_line) * 2
        guard = 0
        while guard < max_guards:
            guard += 1
            blocked_idx = None
            for idx in range(len(nodes_line) - 1):
                u_nd = n.get_node(nodes_line[idx])
                v_nd = n.get_node(nodes_line[idx + 1])
                if u_nd is v_nd:
                    continue
                lnk = n.get_link(u_nd, v_nd)
                if lnk is None or not math.isfinite(lnk.weight):
                    blocked_idx = idx
                    break

            if blocked_idx is None:
                break

            a, b = blocked_idx, blocked_idx + 1
            best_choice: tuple[int, int, float, list[int]] | None = None

            # Phase 2 & 3: Anchor point windowing + cached physical-graph Dijkstra
            search_radii = (
                [0] + list(range(1, cfg.max_fallback_radius + 1))
                if radius == 0
                else [radius] + list(range(max(1, radius + 1), cfg.max_fallback_radius + 1))
            )

            for r_try in search_radii:
                for protect_terminals in ([True, False] if cfg.preserve_end_stops else [False]):
                    idx_f_start = max(0, a - r_try)
                    idx_s_end = min(len(nodes_line) - 1, b + r_try)

                    min_dist = float("inf")
                    candidate: tuple[int, int, float, list[int]] | None = None

                    for idx_f in range(idx_f_start, a + 1):
                        if not is_stop_visit[idx_f]:
                            continue
                        nd_f = nodes_line[idx_f]
                        for idx_s in range(b, idx_s_end + 1):
                            if not is_stop_visit[idx_s]:
                                continue
                            nd_s = nodes_line[idx_s]
                            if nd_f == nd_s:
                                continue

                            interior = set(nodes_line[idx_f + 1 : idx_s])
                            if protect_terminals and (interior & end_stop_codes):
                                continue

                            dist, path_codes = query_physical_detour(nd_f, nd_s)
                            if math.isfinite(dist) and 0.0 < dist < min_dist:
                                min_dist = dist
                                candidate = (idx_f, idx_s, dist, path_codes)

                    if candidate is not None:
                        if r_try > radius:
                            widened_window_used = True
                        best_choice = candidate
                        break
                if best_choice is not None:
                    break

            if best_choice is None:
                raise RuntimeError(
                    f"Scenario {scenario_name}: no finite physical detour found on line {ln.name} "
                    f"around blocked step {nodes_line[a]} -> {nodes_line[b]}."
                )

            min_a, min_b, min_dist, min_path = best_choice
            bypassed = [
                nodes_line[k]
                for k in range(min_a + 1, min_b)
                if is_stop_visit[k] and nodes_line[k] in original_stop_codes
            ]
            skipped_stops.extend(bypassed)

            anchor_target_flag = is_stop_visit[min_b]
            internal_codes = min_path[:-1]

            if serve_detour_stops:
                # `*_noskip` control: stop at every physical transit stop encountered on the detour
                internal_flags = [(c in all_transit_stop_codes) for c in internal_codes]
                added_detour_stops.extend([c for c in internal_codes if c in all_transit_stop_codes])
            else:
                # Express detour: all internal detour nodes are non-stop navigational waypoints
                internal_flags = [False] * len(internal_codes)

            nodes_line[min_a + 1 : min_b + 1] = min_path
            is_stop_visit[min_a + 1 : min_b + 1] = internal_flags + [anchor_target_flag]
            rerouted_segments += 1

        if rerouted_segments > 0:
            # Resolve node-set collision WITHOUT mutating any existing stop-to-stop ghost link!
            # If an internal non-stop waypoint (`flag == False`) shares a node ID with an active
            # scheduled stop elsewhere on `ln` (`flag == True`, e.g., on the opposite direction),
            # replace that waypoint occurrence with an isolated virtual waypoint node (`v_code < 0`)
            # carrying the exact incoming/outgoing physical edge weights.
            active_stop_codes = {c for c, flag in zip(nodes_line, is_stop_visit) if flag}

            for idx in range(1, len(nodes_line) - 1):
                c = nodes_line[idx]
                if not is_stop_visit[idx] and c in active_stop_codes:
                    prev_c = nodes_line[idx - 1]
                    next_c = nodes_line[idx + 1]
                    w_in = n.get_link(n.get_node(prev_c), n.get_node(c)).weight
                    w_out = n.get_link(n.get_node(c), n.get_node(next_c)).weight

                    virt_code = next_virtual_code
                    next_virtual_code -= 1

                    register_temp_ghost_step(prev_c, virt_code, w_in)
                    register_temp_ghost_step(virt_code, next_c, w_out)
                    n._temp_detour_node_codes.add(virt_code)

                    orig_nd = n.get_node(c)
                    virt_nd = n.get_node(virt_code)
                    virt_nd.latitude = orig_nd.latitude
                    virt_nd.longitude = orig_nd.longitude
                    virt_nd.is_stop = False

                    nodes_line[idx] = virt_code

            affected_lines.append(ln.name)
            ln.nodes = [n.get_node(c) for c in nodes_line]

            current_nodes_set = set(ln.nodes)
            ln.end_stops = [
                es if es in current_nodes_set else ln.nodes[len(ln.nodes) // 2]
                for es in ln.end_stops
            ]

            waypoint_codes = sorted({c for c, flag in zip(nodes_line, is_stop_visit) if not flag})
            ln.dijkstra_nodes = [n.get_node(c) for c in waypoint_codes]

            new_length = float(ln.line_length)
            new_active_stops = _count_active_stops(ln)
            new_stop_visits = _count_stop_visits_per_cycle(ln)
            new_tp = float(ln.turnaround_time)
            new_headway = float(n.line_intervals[ln.name])

            diagnostics.append(
                {
                    "scenario": scenario_name,
                    "blocked_edge": f"{src_code} -> {tgt_code}",
                    "bidirectional": cfg.bidirectional_block,
                    "window_radius": radius,
                    "serve_detour_stops": serve_detour_stops,
                    "widened_window_used": widened_window_used,
                    "line_name": ln.name,
                    "vehicles_count": snap.vehicles_count,
                    "rerouted_segments_count": rerouted_segments,
                    "baseline_cycle_length_km": round(snap.cycle_length_km, 4),
                    "rerouted_cycle_length_km": round(new_length, 4),
                    "delta_length_km": round(new_length - snap.cycle_length_km, 4),
                    "pct_delta_length": round(
                        100.0 * (new_length - snap.cycle_length_km) / snap.cycle_length_km, 3
                    ) if snap.cycle_length_km > 0 else 0.0,
                    "baseline_stop_visits_per_cycle": snap.stop_visits_per_cycle,
                    "rerouted_stop_visits_per_cycle": new_stop_visits,
                    "pruned_original_stop_visits": len(skipped_stops),
                    "added_detour_stop_visits": len(added_detour_stops),
                    "skipped_stop_visits_per_cycle": snap.stop_visits_per_cycle - new_stop_visits,
                    "baseline_unique_stops": snap.active_stops_count,
                    "rerouted_unique_stops": new_active_stops,
                    "unique_stops_dropped": snap.active_stops_count - new_active_stops,
                    "skipped_stop_codes": ";".join(str(c) for c in skipped_stops),
                    "added_detour_stop_codes": ";".join(str(c) for c in added_detour_stops),
                    "detour_waypoints_count": len(ln.dijkstra_nodes),
                    "baseline_turnaround_min": round(snap.turnaround_min, 3),
                    "rerouted_turnaround_min": round(new_tp, 3),
                    "delta_turnaround_min": round(new_tp - snap.turnaround_min, 3),
                    "baseline_headway_min": round(snap.headway_min, 2),
                    "rerouted_headway_min": round(new_headway, 2),
                    "delta_headway_min": round(new_headway - snap.headway_min, 2),
                    "dijkstra_cache_entries": len(dijkstra_cache),
                }
            )

    n.clear_routing_caches()
    LOGGER.debug(
        "Scenario %s (edge %s -> %s, r=%d, serve_detour_stops=%s): rerouted %d lines %s.",
        scenario_name,
        src_code,
        tgt_code,
        radius,
        serve_detour_stops,
        len(affected_lines),
        affected_lines,
    )
    return affected_lines, diagnostics


# ---------------------------------------------------------------------------
# Paired Stochastic Demand Generation & Application
# ---------------------------------------------------------------------------

def _draw_interval(rng: random.Random, law: int, loc: float, scale: float) -> float:
    if law == 0:
        val = rng.uniform(loc, loc + scale)
    elif law == 1:
        val = rng.gauss(loc, scale)
    elif law == 2:
        r = rng.random()
        while r == 0.0 or r == 1.0:
            r = rng.random()
        val = -scale * math.log(r)
    else:
        val = rng.uniform(loc, loc + scale)
    return max(0.1, round(val, 1))


def pregenerate_paired_demand(
    baseline_stop_codes: list[int],
    cfg: ExperimentConfig,
) -> dict[tuple[int, int], tuple[int, float, list[PassengerRequest]]]:
    """Pre-generates deterministic passenger streams per `(loc, iter_idx)` for paired CRN comparison."""
    valid_targets = {
        src: [t for t in baseline_stop_codes if t != src]
        for src in baseline_stop_codes
    }

    demand_bank: dict[tuple[int, int], tuple[int, float, list[PassengerRequest]]] = {}
    for loc in cfg.loc_values:
        for iter_idx in range(cfg.n_iterations):
            iter_seed = int(cfg.master_seed + loc * 100_000 + iter_idx)
            rng = random.Random(iter_seed)

            jittered_shift = round(
                cfg.base_early_shift_min
                + rng.uniform(-cfg.jitter_half_width_min, cfg.jitter_half_width_min),
                4,
            )

            requests: list[PassengerRequest] = []
            for src_code in baseline_stop_codes:
                targets = valid_targets[src_code]
                if not targets:
                    continue
                step = _draw_interval(rng, cfg.demand_law, float(loc), cfg.demand_scale)
                t_arr = round(jittered_shift + step, 4)
                while t_arr <= cfg.sim_duration_min:
                    tgt_code = rng.choice(targets)
                    requests.append(
                        PassengerRequest(
                            appearance_time=t_arr,
                            origin_code=src_code,
                            target_code=tgt_code,
                        )
                    )
                    step = _draw_interval(rng, cfg.demand_law, float(loc), cfg.demand_scale)
                    t_arr = round(t_arr + step, 4)

            demand_bank[(loc, iter_idx)] = (iter_seed, jittered_shift, requests)

    return demand_bank


def apply_demand_to_network(
    n: Any,
    passenger_cls: Any,
    baseline_stops: list[Any],
    requests: list[PassengerRequest],
) -> None:
    """Instantiates `Passenger` objects on `n` and routes them on the current transit graph."""
    for nd in n.nodes:
        nd.reset()

    n.demand = []
    n.stops_dict = {baseline_stops[i]: i for i in range(len(baseline_stops))}
    n._build_transit_graph(baseline_stops)

    for req in requests:
        src_nd = n.nodes_dict[req.origin_code]
        tgt_nd = n.nodes_dict[req.target_code]

        psg = passenger_cls(net=n)
        psg.m_appearance = req.appearance_time
        psg.origin_node = src_nd

        dests, reachable = n.define_destinations(
            src_nd, tgt_nd, baseline_stops, return_reachability=True
        )
        psg.destination_nodes = dests
        psg.is_reachable = reachable
        psg.reset()

        if reachable:
            src_nd.pass_out.append(psg)
        n.demand.append(psg)


# ---------------------------------------------------------------------------
# Comprehensive KPI Extraction (Global, Local Subnetwork, Per-Line, Censored)
# ---------------------------------------------------------------------------

def compute_subnetwork_metrics(n: Any, target_lines: set[str]) -> dict[str, float]:
    """Computes local boarding wait, user trip wait, spillover wait, ride time, and denials on `target_lines`."""
    if not target_lines:
        return {
            "local_leg_boarding_wait_time": np.nan,
            "local_leg_ride_time": np.nan,
            "local_boardings_completed": 0.0,
            "local_user_total_wait_time": np.nan,
            "local_user_travel_time": np.nan,
            "local_users_completed": 0.0,
            "non_affected_user_total_wait_time": np.nan,
            "non_affected_users_completed": 0.0,
            "affected_lines_boarding_denials": 0.0,
            "affected_lines_max_occupancy": 0.0,
        }

    completed = [p for p in n.demand if p.is_reachable and p.service_finished]

    leg_boarding_waits: list[float] = []
    leg_rides: list[float] = []
    affected_user_waits: list[float] = []
    affected_user_travels: list[float] = []
    unaffected_user_waits: list[float] = []

    for psg in completed:
        used_target = False
        for idx, vhcl in enumerate(psg.used_vehicles):
            if vhcl.line is None or idx >= len(psg.m_boarding):
                continue
            b_t = psg.m_boarding[idx]
            d_t = psg.m_disembarkation[idx]
            if b_t < 0:
                continue

            if vhcl.line.name in target_lines:
                used_target = True
                if idx == 0:
                    w_leg = max(0.0, b_t - psg.m_appearance)
                else:
                    prev_d = psg.m_disembarkation[idx - 1]
                    w_leg = max(0.0, b_t - prev_d) if prev_d >= 0 else 0.0
                leg_boarding_waits.append(w_leg)

                if d_t >= b_t:
                    leg_rides.append(d_t - b_t)

        if used_target:
            affected_user_waits.append(psg.wait_time)
            affected_user_travels.append(psg.travel_time)
        else:
            unaffected_user_waits.append(psg.wait_time)

    target_vehicles = [
        v for ln in n.lines if ln.name in target_lines for v in ln.vehicles
    ]
    denials = sum(v.boarding_denials for v in target_vehicles)
    max_occ = max((v.max_occupancy for v in target_vehicles), default=0)

    return {
        "local_leg_boarding_wait_time": float(np.mean(leg_boarding_waits)) if leg_boarding_waits else np.nan,
        "local_leg_ride_time": float(np.mean(leg_rides)) if leg_rides else np.nan,
        "local_boardings_completed": float(len(leg_boarding_waits)),
        "local_user_total_wait_time": float(np.mean(affected_user_waits)) if affected_user_waits else np.nan,
        "local_user_travel_time": float(np.mean(affected_user_travels)) if affected_user_travels else np.nan,
        "local_users_completed": float(len(affected_user_waits)),
        "non_affected_user_total_wait_time": (
            float(np.mean(unaffected_user_waits)) if unaffected_user_waits else np.nan
        ),
        "non_affected_users_completed": float(len(unaffected_user_waits)),
        "affected_lines_boarding_denials": float(denials),
        "affected_lines_max_occupancy": float(max_occ),
    }


def extract_per_line_metrics(
    n: Any,
    scenario: str,
    loc: int,
    iter_idx: int,
    lines_of_interest: set[str],
) -> list[dict[str, Any]]:
    """Extracts per-line boarding wait time, ride time, boardings, denials, and peak occupancy."""
    completed = [p for p in n.demand if p.is_reachable and p.service_finished]
    waits_by_line: dict[str, list[float]] = {ln.name: [] for ln in n.lines if ln.name in lines_of_interest}
    rides_by_line: dict[str, list[float]] = {ln.name: [] for ln in n.lines if ln.name in lines_of_interest}

    for psg in completed:
        for idx, vhcl in enumerate(psg.used_vehicles):
            if vhcl.line is None or vhcl.line.name not in waits_by_line or idx >= len(psg.m_boarding):
                continue
            b_t = psg.m_boarding[idx]
            d_t = psg.m_disembarkation[idx]
            if b_t < 0:
                continue
            if idx == 0:
                w_leg = max(0.0, b_t - psg.m_appearance)
            else:
                prev_d = psg.m_disembarkation[idx - 1]
                w_leg = max(0.0, b_t - prev_d) if prev_d >= 0 else 0.0
            waits_by_line[vhcl.line.name].append(w_leg)
            if d_t >= b_t:
                rides_by_line[vhcl.line.name].append(d_t - b_t)

    rows: list[dict[str, Any]] = []
    for ln in n.lines:
        if ln.name not in lines_of_interest:
            continue
        w_vals = waits_by_line[ln.name]
        r_vals = rides_by_line[ln.name]
        rows.append(
            {
                "scenario": scenario,
                "loc": loc,
                "iteration": iter_idx,
                "line_name": ln.name,
                "completed_boardings": len(w_vals),
                "mean_leg_boarding_wait_min": float(np.mean(w_vals)) if w_vals else np.nan,
                "mean_leg_ride_time_min": float(np.mean(r_vals)) if r_vals else np.nan,
                "boarding_denials": int(sum(v.boarding_denials for v in ln.vehicles)),
                "max_vehicle_occupancy": int(max((v.max_occupancy for v in ln.vehicles), default=0)),
            }
        )
    return rows


def collect_iteration_kpis(
    n: Any,
    stats: dict[str, Any],
    scenario: str,
    loc: int,
    iter_idx: int,
    iter_seed: int,
    jittered_shift: float,
    sim_duration: float,
    affected_sets_by_scenario: dict[str, set[str]],
) -> dict[str, Any]:
    """Combines `Net.simulate(return_details=True)` stats with censored & subnetwork diagnostics."""
    all_demand = n.demand
    reachable = [p for p in all_demand if p.is_reachable]
    completed = [p for p in reachable if p.service_finished]

    if completed:
        comp_waits = np.array([p.wait_time for p in completed], dtype=float)
        iqr_wait = float(np.percentile(comp_waits, 75) - np.percentile(comp_waits, 25))
        p90_wait = float(np.percentile(comp_waits, 90))
    else:
        iqr_wait = 0.0
        p90_wait = 0.0

    # Right-censored wait across ALL reachable trips (eliminates completion survivorship bias)
    reachable_waits = np.array([p.wait_time for p in reachable], dtype=float) if reachable else np.array([0.0])

    # Full-demand penalized wait (assigns `sim_duration - m_appearance` to stranded unreachable trips)
    penalized_waits = np.array(
        [
            p.wait_time if p.is_reachable else max(0.0, sim_duration - p.m_appearance)
            for p in all_demand
        ],
        dtype=float,
    ) if all_demand else np.array([0.0])

    all_vehicles = [v for ln in n.lines for v in ln.vehicles]
    mean_peak_occ = float(np.mean([v.max_occupancy for v in all_vehicles])) if all_vehicles else 0.0

    row: dict[str, Any] = {
        "scenario": scenario,
        "loc": loc,
        "iteration": iter_idx,
        "seed": iter_seed,
        "jittered_shift_min": jittered_shift,
        **stats,
        "unserved_reachable_rate": (
            stats["unserved_reachable_passengers"] / stats["reachable_passengers"]
            if stats["reachable_passengers"] > 0 else 0.0
        ),
        "iqr_wait_time": iqr_wait,
        "p90_wait_time": p90_wait,
        "avg_wait_all_reachable": float(reachable_waits.mean()),
        "avg_wait_penalized_all_demand": float(penalized_waits.mean()),
        "mean_peak_vehicle_occupancy": mean_peak_occ,
    }

    # Attach scenario-own local metrics (and for W0, attach local baselines for every disrupted scenario!)
    own_target = affected_sets_by_scenario.get(scenario, set())
    row.update(compute_subnetwork_metrics(n, own_target))

    for sc_key, sc_lines in affected_sets_by_scenario.items():
        if not sc_lines:
            continue
        sub = compute_subnetwork_metrics(n, sc_lines)
        row[f"sub_{sc_key}_leg_boarding_wait"] = sub["local_leg_boarding_wait_time"]
        row[f"sub_{sc_key}_leg_ride_time"] = sub["local_leg_ride_time"]
        row[f"sub_{sc_key}_user_total_wait"] = sub["local_user_total_wait_time"]
        row[f"sub_{sc_key}_non_affected_user_wait"] = sub["non_affected_user_total_wait_time"]
        row[f"sub_{sc_key}_boarding_denials"] = sub["affected_lines_boarding_denials"]

    return row


# ---------------------------------------------------------------------------
# Statistical Aggregation & Paired Hypothesis Testing (Wk vs. W0)
# ---------------------------------------------------------------------------

def _paired_test_metrics(x_wk: np.ndarray, x_w0: np.ndarray, prefix: str) -> dict[str, float]:
    """Computes paired mean difference, 95% CI, % change, paired t-test, Wilcoxon test, and Cohen's dz."""
    valid_mask = np.isfinite(x_wk) & np.isfinite(x_w0)
    a = x_wk[valid_mask]
    b = x_w0[valid_mask]
    n_obs = len(a)
    if n_obs == 0:
        return {
            f"{prefix}_delta_mean": np.nan,
            f"{prefix}_delta_ci95_half": np.nan,
            f"{prefix}_pct_change": np.nan,
            f"{prefix}_t_pvalue": np.nan,
            f"{prefix}_wilcoxon_pvalue": np.nan,
            f"{prefix}_cohens_dz": np.nan,
        }

    diffs = a - b
    mean_diff = float(np.mean(diffs))
    base_mean = float(np.mean(b))
    pct_change = (100.0 * mean_diff / base_mean) if base_mean != 0 else np.nan

    if n_obs > 1:
        sd_diff = float(np.std(diffs, ddof=1))
        se_diff = sd_diff / math.sqrt(n_obs)
        t_crit = float(sp_stats.t.ppf(0.975, df=n_obs - 1))
        ci_half = t_crit * se_diff
        cohens_dz = (mean_diff / sd_diff) if sd_diff > 0 else 0.0

        if sd_diff > 0:
            _, t_pval = sp_stats.ttest_rel(a, b)
            t_pval = float(t_pval)
        else:
            t_pval = 1.0

        nonzero_diffs = diffs[diffs != 0.0]
        if len(nonzero_diffs) >= 2:
            try:
                method_mode = "approx" if len(nonzero_diffs) >= 25 else "exact"
                _, w_pval = sp_stats.wilcoxon(nonzero_diffs, method=method_mode)
                w_pval = float(w_pval)
            except ValueError:
                w_pval = 1.0
        else:
            w_pval = 1.0
    else:
        ci_half = np.nan
        cohens_dz = np.nan
        t_pval = np.nan
        w_pval = np.nan

    return {
        f"{prefix}_delta_mean": mean_diff,
        f"{prefix}_delta_ci95_half": ci_half,
        f"{prefix}_pct_change": pct_change,
        f"{prefix}_t_pvalue": t_pval,
        f"{prefix}_wilcoxon_pvalue": w_pval,
        f"{prefix}_cohens_dz": cohens_dz,
    }


def build_summary_table(
    iter_df: pd.DataFrame,
    affected_sets_by_scenario: dict[str, set[str]],
) -> pd.DataFrame:
    """Aggregates Monte Carlo runs into publication-ready summary statistics and paired tests vs. W0."""
    w0_df = iter_df[iter_df["scenario"] == "W0"].sort_values(["loc", "iteration"])
    summary_rows: list[dict[str, Any]] = []

    kpi_cols = [
        "avg_wait_time",
        "avg_origin_wait_time",
        "avg_transfer_wait_time",
        "avg_wait_all_reachable",
        "avg_wait_penalized_all_demand",
        "p95_wait_time",
        "avg_ride_time",
        "avg_travel_time",
        "avg_transfers",
        "completion_rate",
        "reachable_completion_rate",
        "stranded_rate",
        "unserved_reachable_rate",
        "total_boarding_denials",
        "max_vehicle_occupancy",
    ]

    for (scenario, loc), grp in iter_df.groupby(["scenario", "loc"], sort=False):
        grp_sorted = grp.sort_values("iteration")
        n_obs = len(grp_sorted)
        t_crit = float(sp_stats.t.ppf(0.975, df=n_obs - 1)) if n_obs > 1 else np.nan

        row: dict[str, Any] = {
            "scenario": scenario,
            "loc": int(loc),
            "n_iterations": n_obs,
            "mean_total_demand": float(grp_sorted["total_demand"].mean()),
        }

        for col in kpi_cols:
            vals = grp_sorted[col].to_numpy(dtype=float)
            m = float(np.nanmean(vals))
            s = float(np.nanstd(vals, ddof=1)) if n_obs > 1 else 0.0
            ci = (t_crit * s / math.sqrt(n_obs)) if n_obs > 1 else np.nan
            row[f"{col}_mean"] = m
            row[f"{col}_std"] = s
            row[f"{col}_ci95_half"] = ci

        # Determine which subnetwork column family compares this scenario against W0
        base_sc_key = scenario.replace("_noskip", "")
        has_sub = base_sc_key in affected_sets_by_scenario and len(affected_sets_by_scenario[base_sc_key]) > 0

        if has_sub:
            for sub_metric in ("leg_boarding_wait", "leg_ride_time", "user_total_wait", "non_affected_user_wait"):
                c_name = f"sub_{base_sc_key}_{sub_metric}"
                vals = grp_sorted[c_name].to_numpy(dtype=float)
                valid_n = int(np.isfinite(vals).sum())
                m = float(np.nanmean(vals)) if valid_n > 0 else np.nan
                s = float(np.nanstd(vals, ddof=1)) if valid_n > 1 else 0.0
                t_c = float(sp_stats.t.ppf(0.975, df=valid_n - 1)) if valid_n > 1 else np.nan
                ci = (t_c * s / math.sqrt(valid_n)) if valid_n > 1 else np.nan
                row[f"local_{sub_metric}_mean"] = m
                row[f"local_{sub_metric}_std"] = s
                row[f"local_{sub_metric}_ci95_half"] = ci
                row[f"w0_local_{sub_metric}_mean"] = np.nan

        if scenario != "W0" and not w0_df.empty:
            w0_loc = w0_df[w0_df["loc"] == loc].sort_values("iteration")
            if len(w0_loc) == len(grp_sorted):
                row.update(
                    _paired_test_metrics(
                        grp_sorted["avg_wait_time"].to_numpy(dtype=float),
                        w0_loc["avg_wait_time"].to_numpy(dtype=float),
                        prefix="global_wait",
                    )
                )
                row.update(
                    _paired_test_metrics(
                        grp_sorted["avg_wait_all_reachable"].to_numpy(dtype=float),
                        w0_loc["avg_wait_all_reachable"].to_numpy(dtype=float),
                        prefix="reachable_wait",
                    )
                )
                row.update(
                    _paired_test_metrics(
                        grp_sorted["avg_travel_time"].to_numpy(dtype=float),
                        w0_loc["avg_travel_time"].to_numpy(dtype=float),
                        prefix="travel_time",
                    )
                )
                row.update(
                    _paired_test_metrics(
                        grp_sorted["completion_rate"].to_numpy(dtype=float),
                        w0_loc["completion_rate"].to_numpy(dtype=float),
                        prefix="completion_rate",
                    )
                )
                if has_sub:
                    for sub_metric in ("leg_boarding_wait", "leg_ride_time", "user_total_wait", "non_affected_user_wait"):
                        c_name = f"sub_{base_sc_key}_{sub_metric}"
                        w0_vals = w0_loc[c_name].to_numpy(dtype=float)
                        row[f"w0_local_{sub_metric}_mean"] = (
                            float(np.nanmean(w0_vals)) if np.isfinite(w0_vals).any() else np.nan
                        )
                        row.update(
                            _paired_test_metrics(
                                grp_sorted[c_name].to_numpy(dtype=float),
                                w0_vals,
                                prefix=f"local_{sub_metric}",
                            )
                        )

        summary_rows.append(row)

    return pd.DataFrame(summary_rows)


# ---------------------------------------------------------------------------
# Publication-Grade Visualization (with 95% Confidence Bands)
# ---------------------------------------------------------------------------

def generate_publication_plots(summary_df: pd.DataFrame, output_dir: Path) -> list[Path]:
    """Generates standardized global and local wait-time comparison figures with 95% CIs."""
    plots_dir = output_dir / "figures"
    plots_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []

    disrupted_scenarios = [s for s in summary_df["scenario"].unique() if s != "W0"]
    w0_sub = summary_df[summary_df["scenario"] == "W0"].sort_values("loc")
    if w0_sub.empty or not disrupted_scenarios:
        return saved_paths

    # 1. Global Average Waiting Time (Completed vs. Censored All-Reachable)
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), sharex=True)
    palette = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b"]

    for ax, (col, title) in zip(
        axes,
        [
            ("avg_wait_time", "Completed Trips Global Wait Time"),
            ("avg_wait_all_reachable", "All-Reachable Trips Wait Time (Censored)"),
        ],
    ):
        locs_0 = w0_sub["loc"].to_numpy()
        m_0 = w0_sub[f"{col}_mean"].to_numpy()
        ci_0 = w0_sub[f"{col}_ci95_half"].fillna(0.0).to_numpy()
        ax.plot(locs_0, m_0, marker="o", color="black", linewidth=2.0, label="Baseline (W0)")
        ax.fill_between(locs_0, m_0 - ci_0, m_0 + ci_0, color="black", alpha=0.12)

        for idx, sc in enumerate(disrupted_scenarios):
            sc_sub = summary_df[summary_df["scenario"] == sc].sort_values("loc")
            locs_s = sc_sub["loc"].to_numpy()
            m_s = sc_sub[f"{col}_mean"].to_numpy()
            ci_s = sc_sub[f"{col}_ci95_half"].fillna(0.0).to_numpy()
            color = palette[idx % len(palette)]
            ax.plot(locs_s, m_s, marker="s", linestyle="--", color=color, linewidth=1.8, label=sc)
            ax.fill_between(locs_s, m_s - ci_s, m_s + ci_s, color=color, alpha=0.14)

        ax.set_title(title, fontsize=11)
        ax.set_xlabel("Demand interval location parameter (loc) [min]")
        ax.set_ylabel("Average waiting time [min/pax]")
        ax.grid(True, linestyle="--", alpha=0.5)
        ax.legend(fontsize=8.5)

    fig.tight_layout()
    global_fig_path = plots_dir / "global_wait_times_with_ci95.png"
    fig.savefig(global_fig_path, dpi=200)
    plt.close(fig)
    saved_paths.append(global_fig_path)

    # 2. Local Subnetwork Boarding Wait Time per Disrupted Scenario vs. Paired W0 Subnetwork
    primary_disrupted = [s for s in disrupted_scenarios if not s.endswith("_noskip")]
    if primary_disrupted:
        fig, axes = plt.subplots(
            1, len(primary_disrupted), figsize=(5.0 * len(primary_disrupted), 4.6), sharey=False
        )
        if len(primary_disrupted) == 1:
            axes = [axes]

        for ax, sc in zip(axes, primary_disrupted):
            sc_sub = summary_df[summary_df["scenario"] == sc].sort_values("loc")
            locs_s = sc_sub["loc"].to_numpy()
            w0_local = sc_sub["w0_local_leg_boarding_wait_mean"].to_numpy()
            wk_local = sc_sub["local_leg_boarding_wait_mean"].to_numpy()
            ci_local = sc_sub["local_leg_boarding_wait_ci95_half"].fillna(0.0).to_numpy()

            ax.plot(locs_s, w0_local, marker="o", color="black", linewidth=1.9, label=f"W0 ({sc} lines)")
            ax.plot(locs_s, wk_local, marker="s", linestyle="--", color="#d62728", linewidth=1.9, label=sc)
            ax.fill_between(locs_s, wk_local - ci_local, wk_local + ci_local, color="#d62728", alpha=0.16)

            ax.set_title(f"Local Boarding Wait: {sc} vs. W0", fontsize=11)
            ax.set_xlabel("Location parameter (loc) [min]")
            ax.set_ylabel("Local boarding wait [min/boarding]")
            ax.grid(True, linestyle="--", alpha=0.5)
            ax.legend(fontsize=8.5)

        fig.tight_layout()
        local_fig_path = plots_dir / "local_subnetwork_wait_times_with_ci95.png"
        fig.savefig(local_fig_path, dpi=200)
        plt.close(fig)
        saved_paths.append(local_fig_path)

    return saved_paths


# ---------------------------------------------------------------------------
# End-to-End Orchestrator
# ---------------------------------------------------------------------------

def run_full_experiment(cfg: ExperimentConfig) -> dict[str, Any]:
    """Executes network parameterization, scenario rerouting, paired Monte Carlo runs, and exports."""
    t_exp_start = time.perf_counter()
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    _, _, _, passenger_mod, _ = _import_transportnet(cfg.repo_root)

    def log_print(msg: str = "", **kwargs: Any) -> None:
        if cfg.verbose:
            print(msg, flush=True, **kwargs)

    # 1. Build baseline digital twin & snapshot W0 state
    log_print("[1/5] Building Krakow digital twin network...")
    t0 = time.perf_counter()
    n, audit_info = build_krakow_network(cfg)
    snapshots = snapshot_baseline_lines(n)

    baseline_stops = sorted(n.stops, key=lambda nd: nd.code)
    baseline_stop_codes = [nd.code for nd in baseline_stops]
    log_print(
        f"      Loaded {audit_info['physical_nodes']:,} physical nodes, "
        f"{audit_info['physical_links']:,} road links, {audit_info['transit_stops']} transit stops, "
        f"{audit_info['lines_loaded']} bus lines ({audit_info['total_fleet_vehicles']} vehicles) "
        f"in {_format_elapsed(time.perf_counter() - t0)}."
    )

    # 2. Pre-inspect all scenarios to record affected line sets & topological diagnostics
    log_print("[2/5] Auditing disruption scenarios & Dijkstra detours...")
    scenario_plan: list[tuple[str, tuple[int, int] | None, int, bool]] = []
    for sc_name, edge in cfg.scenarios.items():
        scenario_plan.append((sc_name, edge, cfg.window_radius, False))
        if cfg.include_no_skip_ablation and edge is not None:
            scenario_plan.append((f"{sc_name}_noskip", edge, 0, True))

    affected_sets_by_scenario: dict[str, set[str]] = {}
    all_topology_diagnostics: list[dict[str, Any]] = []
    all_affected_lines_union: set[str] = set()

    for sc_name, edge, w_rad, serve_stops in scenario_plan:
        aff_lines, diag_rows = apply_disruption_and_reroute(
            n,
            snapshots,
            sc_name,
            edge,
            cfg,
            window_radius_override=w_rad,
            serve_detour_stops=serve_stops,
        )
        affected_sets_by_scenario[sc_name] = set(aff_lines)
        all_affected_lines_union.update(aff_lines)
        all_topology_diagnostics.extend(diag_rows)
        if edge is None:
            log_print(f"      - {sc_name}: baseline network intact")
        else:
            log_print(
                f"      - {sc_name} (edge {edge[0]} -> {edge[1]}, r={w_rad}, "
                f"serve_detour_stops={serve_stops}): "
                f"rerouted {len(aff_lines)} lines {aff_lines}"
            )

    restore_baseline_network(n, snapshots)

    # 3. Pre-generate paired demand streams once across all `(loc, iteration)` pairs
    total_streams = len(cfg.loc_values) * cfg.n_iterations
    log_print(
        f"[3/5] Pre-generating {total_streams:,} paired passenger demand streams "
        f"({len(cfg.loc_values)} loc levels x {cfg.n_iterations} iterations, seed={cfg.master_seed})..."
    )
    t0 = time.perf_counter()
    demand_bank = pregenerate_paired_demand(baseline_stop_codes, cfg)
    log_print(f"      Demand bank ready in {_format_elapsed(time.perf_counter() - t0)}.")

    # 4. Run paired Monte Carlo simulations scenario-by-scenario (maximizing transit-graph cache reuse)
    total_runs = len(scenario_plan) * len(cfg.loc_values) * cfg.n_iterations
    log_print(
        f"[4/5] Running paired Monte Carlo simulations "
        f"({len(scenario_plan)} scenarios x {len(cfg.loc_values)} loc levels x "
        f"{cfg.n_iterations} iterations = {total_runs:,} runs)..."
    )

    iteration_rows: list[dict[str, Any]] = []
    per_line_rows: list[dict[str, Any]] = []
    w0_mean_wait_by_loc: dict[int, float] = {}
    overall_done = 0
    t_sim_start = time.perf_counter()

    for sc_idx, (sc_name, edge, w_rad, serve_stops) in enumerate(scenario_plan, start=1):
        apply_disruption_and_reroute(
            n,
            snapshots,
            sc_name,
            edge,
            cfg,
            window_radius_override=w_rad,
            serve_detour_stops=serve_stops,
        )
        n._build_transit_graph(baseline_stops)
        log_print(f"\n  --- Scenario {sc_name} ({sc_idx}/{len(scenario_plan)}) ---")

        for loc in cfg.loc_values:
            t_blk_start = time.perf_counter()
            last_bar_print = 0.0
            max_line_len = 0
            block_waits: list[float] = []
            block_comps: list[float] = []

            for iter_idx in range(cfg.n_iterations):
                iter_seed, jittered_shift, requests = demand_bank[(loc, iter_idx)]
                apply_demand_to_network(n, passenger_mod.Passenger, baseline_stops, requests)

                _, _, stats = n.simulate(
                    duration=cfg.sim_duration_min,
                    time_step=1,
                    return_details=True,
                )

                row = collect_iteration_kpis(
                    n=n,
                    stats=stats,
                    scenario=sc_name,
                    loc=loc,
                    iter_idx=iter_idx,
                    iter_seed=iter_seed,
                    jittered_shift=jittered_shift,
                    sim_duration=float(cfg.sim_duration_min),
                    affected_sets_by_scenario=affected_sets_by_scenario,
                )
                iteration_rows.append(row)
                block_waits.append(float(row["avg_wait_time"]))
                block_comps.append(float(row["completion_rate"]))

                if all_affected_lines_union:
                    per_line_rows.extend(
                        extract_per_line_metrics(
                            n=n,
                            scenario=sc_name,
                            loc=loc,
                            iter_idx=iter_idx,
                            lines_of_interest=all_affected_lines_union,
                        )
                    )

                done_in_block = iter_idx + 1
                overall_done += 1

                if cfg.verbose:
                    now = time.perf_counter()
                    if (
                        done_in_block == 1
                        or done_in_block == cfg.n_iterations
                        or (now - last_bar_print) >= 0.05
                    ):
                        last_bar_print = now
                        bar_str = _format_progress_bar(done_in_block, cfg.n_iterations)
                        run_mean_w = float(np.mean(block_waits))
                        run_comp_pct = 100.0 * float(np.mean(block_comps))
                        sim_elapsed = max(1e-6, now - t_sim_start)
                        eta_sec = (total_runs - overall_done) * (sim_elapsed / overall_done)
                        status_line = (
                            f"  [{sc_name:<9s} | loc={loc:2d}] {bar_str} | "
                            f"wait={run_mean_w:.2f}m | comp={run_comp_pct:.1f}% | "
                            f"ETA={_format_elapsed(eta_sec)}"
                        )
                        max_line_len = max(max_line_len, len(status_line))
                        print("\r" + status_line.ljust(max_line_len), end="", flush=True)

            w_mean = float(np.mean(block_waits)) if block_waits else 0.0
            w_std = float(np.std(block_waits, ddof=1)) if len(block_waits) > 1 else 0.0
            comp_pct = 100.0 * float(np.mean(block_comps)) if block_comps else 0.0
            blk_elapsed = time.perf_counter() - t_blk_start

            if sc_name == "W0":
                w0_mean_wait_by_loc[loc] = w_mean
                delta_txt = ""
            elif loc in w0_mean_wait_by_loc:
                delta_val = w_mean - w0_mean_wait_by_loc[loc]
                delta_txt = f" | dW0={delta_val:+.2f}m"
            else:
                delta_txt = ""

            if cfg.verbose:
                done_bar = _format_progress_bar(cfg.n_iterations, cfg.n_iterations)
                final_line = (
                    f"  [{sc_name:<9s} | loc={loc:2d}] {done_bar} | "
                    f"mean={w_mean:.2f}±{w_std:.2f}m{delta_txt} | "
                    f"comp={comp_pct:.1f}% | {_format_elapsed(blk_elapsed)}"
                )
                max_line_len = max(max_line_len, len(final_line))
                print("\r" + final_line.ljust(max_line_len), flush=True)

    restore_baseline_network(n, snapshots)

    # 5. Assemble DataFrames & export CSV / JSON artifacts
    log_print("\n[5/5] Computing paired statistics, saving CSV/JSON artifacts, and generating plots...")
    topology_df = pd.DataFrame(all_topology_diagnostics)
    iter_df = pd.DataFrame(iteration_rows)
    per_line_df = pd.DataFrame(per_line_rows)
    summary_df = build_summary_table(iter_df, affected_sets_by_scenario)

    topology_csv = cfg.output_dir / "scenario_topology_diagnostics.csv"
    iter_csv = cfg.output_dir / "iteration_metrics.csv"
    per_line_csv = cfg.output_dir / "per_line_iteration_metrics.csv"
    summary_csv = cfg.output_dir / "summary_comparison_stats.csv"
    metadata_json = cfg.output_dir / "experiment_metadata_and_audit.json"

    topology_df.to_csv(topology_csv, index=False)
    iter_df.to_csv(iter_csv, index=False)
    per_line_df.to_csv(per_line_csv, index=False)
    summary_df.to_csv(summary_csv, index=False)

    cfg_serializable = {
        k: (str(v) if isinstance(v, Path) else v)
        for k, v in asdict(cfg).items()
    }
    with open(metadata_json, "w", encoding="utf-8") as f:
        json.dump(
            {
                "config": cfg_serializable,
                "network_audit": audit_info,
                "affected_lines_by_scenario": {
                    k: sorted(v, key=_line_sort_key) for k, v in affected_sets_by_scenario.items()
                },
            },
            f,
            indent=2,
        )

    plot_paths: list[Path] = []
    if cfg.make_plots:
        plot_paths = generate_publication_plots(summary_df, cfg.output_dir)

    total_time_str = _format_elapsed(time.perf_counter() - t_exp_start)
    log_print(f"      Finished in {total_time_str}. All outputs saved to: {cfg.output_dir.resolve()}")
    return {
        "topology_df": topology_df,
        "iteration_df": iter_df,
        "per_line_df": per_line_df,
        "summary_df": summary_df,
        "audit_info": audit_info,
        "plot_paths": plot_paths,
    }


# ---------------------------------------------------------------------------
# Command-Line Interface
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> ExperimentConfig:
    parser = argparse.ArgumentParser(
        description="Run paired Monte Carlo disruption experiments on the Krakow transit digital twin."
    )
    parser.add_argument("--data-dir", type=Path, default=Path("."), help="Folder with krakow_net.txt, nodes.txt, lines/")
    parser.add_argument("--repo-root", type=Path, default=Path("../.."), help="Repository root containing transportnet/")
    parser.add_argument("--output-dir", type=Path, default=Path("results_cleansed"), help="Output directory for CSVs & plots")
    parser.add_argument("--iterations", type=int, default=100, help="Monte Carlo iterations per demand level (default: 100)")
    parser.add_argument("--sim-duration", type=int, default=180, help="Simulation duration in minutes (default: 180)")
    parser.add_argument("--loc-min", type=int, default=2, help="Minimum demand interval loc [min] (default: 2)")
    parser.add_argument("--loc-max", type=int, default=20, help="Maximum demand interval loc [min] (default: 20)")
    parser.add_argument("--loc-step", type=int, default=2, help="Step for demand interval loc [min] (default: 2)")
    parser.add_argument("--demand-law", type=int, default=0, choices=[0, 1, 2], help="0=Uniform, 1=Normal, 2=Exponential")
    parser.add_argument("--scale", type=float, default=2.0, help="Stochastic interval scale parameter (default: 2.0)")
    parser.add_argument("--base-shift", type=float, default=60.0, help="Base early_shift initialization [min] (default: 60)")
    parser.add_argument("--jitter", type=float, default=15.0, help="Uniform jitter half-width [min] (default: 15)")
    parser.add_argument("--vehicle-capacity", type=int, default=110, help="Passenger capacity per bus (default: 110)")
    parser.add_argument("--target-headway", type=float, default=15.0, help="Target baseline dispatch interval [min] (default: 15)")
    parser.add_argument("--velocity", type=float, default=25.0, help="Mean vehicle velocity [km/h] (default: 25)")
    parser.add_argument("--window-radius", type=int, default=1, help="Anchor window radius around blocked segment (default: 1)")
    parser.add_argument("--bidirectional", action="store_true", help="Block both directions of the disrupted road segment")
    parser.add_argument("--include-no-skip-ablation", action="store_true", help="Also run r=0 no-stop-skip ablation controls")
    parser.add_argument("--no-preserve-end-stops", action="store_true", help="Allow anchor windowing to splice out terminal end stops")
    parser.add_argument("--no-plots", action="store_true", help="Skip generating PNG summary figures")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress messages and iteration progress bars")
    parser.add_argument("--seed", type=int, default=20260401, help="Master RNG seed for paired demand generation")

    args = parser.parse_args(argv)
    return ExperimentConfig(
        data_dir=args.data_dir,
        repo_root=args.repo_root,
        output_dir=args.output_dir,
        bidirectional_block=args.bidirectional,
        window_radius=args.window_radius,
        preserve_end_stops=not args.no_preserve_end_stops,
        include_no_skip_ablation=args.include_no_skip_ablation,
        vehicle_capacity=args.vehicle_capacity,
        target_headway_min=args.target_headway,
        line_velocity_kmh=args.velocity,
        loc_values=tuple(range(args.loc_min, args.loc_max + 1, args.loc_step)),
        demand_law=args.demand_law,
        demand_scale=args.scale,
        sim_duration_min=args.sim_duration,
        base_early_shift_min=args.base_shift,
        jitter_half_width_min=args.jitter,
        n_iterations=args.iterations,
        master_seed=args.seed,
        make_plots=not args.no_plots,
        verbose=not args.quiet,
    )


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = parse_args(argv)
    run_full_experiment(cfg)


if __name__ == "__main__":
    main()
