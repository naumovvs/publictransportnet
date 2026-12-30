import heapq
import math
import random
import numpy as np

from stochastic import stochastic
from transportnet import line
from transportnet import link
from transportnet import node
from transportnet import passenger


class Net:
    """
        Net as the integrated physical-street + transit graph model
    """

    def __init__(self):
        # network model time
        self.time = 0
        # duration of the network simulation [minutes]
        self.duration = 0
        # network geography
        self.nodes = []
        self.links = []
        self.lines = []
        self.nodes_dict = {}
        # transport demand
        self.demand = []
        # ghost links dictionary: (out_code, in_code) -> [osm_node_code, ...]
        self.ghost_links = {}
        # stops list and lookup
        self.stops = []
        self.stops_dict = {}
        # dictionary of links keyed by (out_code, in_code) for O(1) lookup
        self.links_dict = {}
        self._original_link_weights = {}
        # routing caches
        self.dijkstra_lines_routes = {}
        self.dijkstra_routes = {}
        self._route_cache = {}
        self._transit_signature = None
        self._transit_adj = {}
        self._cached_transfer_nodes = None
        self._cached_transfer_sig = None
        # detailed KPIs from the most recent simulate() call
        self.last_run_stats = {}

    @property
    def total_wait_time(self):
        return sum(p.wait_time for p in self.demand)

    @property
    def sum_vehicles_time(self):
        total = 0
        for ln in self.lines:
            for v in ln.vehicles:
                if len(v.schedule) >= 2:
                    total += v.schedule[-1][0] - v.schedule[0][0]
        return total

    @property
    def transfer_nodes(self):
        sig = tuple(
            (
                id(ln),
                len(ln.nodes),
                tuple(d.code for d in ln.dijkstra_nodes),
                tuple(e.code for e in ln.end_stops),
            )
            for ln in self.lines
        )
        if self._cached_transfer_nodes is not None and self._cached_transfer_sig == sig:
            return self._cached_transfer_nodes

        node_line_counts = {}
        for ln in self.lines:
            detour_set = set(ln.dijkstra_nodes) - set(ln.end_stops)
            active_stops = {nd for nd in ln.nodes if nd not in detour_set}
            for nd in active_stops:
                node_line_counts[nd] = node_line_counts.get(nd, 0) + 1

        self._cached_transfer_nodes = [nd for nd, cnt in node_line_counts.items() if cnt > 1]
        self._cached_transfer_sig = sig
        return self._cached_transfer_nodes

    @property
    def line_intervals(self):
        """
            Returns a dictionary mapping each line (by its name) to its dispatch interval in minutes,
            matching Line.define_schedule().
        """
        intervals = {}
        for ln in self.lines:
            if len(ln.vehicles) > 0:
                tp = ln.turnaround_time
                if math.isfinite(tp) and tp > 0:
                    intervals[ln.name] = max(1.0, float(round(tp / len(ln.vehicles), 0)))
                else:
                    intervals[ln.name] = float('inf')
            else:
                intervals[ln.name] = float('inf')
        return intervals

    def contains_node(self, node_code):
        return node_code in self.nodes_dict

    def get_node(self, code):
        return self.nodes_dict.get(code, None)

    def contains_link(self, out_node, in_node):
        if out_node is None or in_node is None:
            return False
        return (out_node.code, in_node.code) in self.links_dict

    def get_link(self, out_node, in_node):
        if out_node is None or in_node is None:
            return None
        return self.links_dict.get((out_node.code, in_node.code), None)

    def add_link(self, out_code, in_code, weight=0, directed=False, track=None, is_ghost=False):
        """
            Adds or updates a link.
            - Physical OSM links (`is_ghost=False`) are never overwritten by stop-to-stop ghost links.
            - Duplicate physical parallel edges from MultiDiGraph retain the minimum weight.
            - Zero-length self-loops (`out_code == in_code`) are stored as ghost links so
              Line.__init__ compatibility is preserved while road Dijkstra ignores them.
        """
        if track is None:
            track = []

        if out_code == in_code:
            is_ghost = True
            weight = 0.0

        if not self.contains_node(out_code):
            out_node = node.Node(out_code)
            self.nodes.append(out_node)
            self.nodes_dict[out_code] = out_node
        else:
            out_node = self.get_node(out_code)

        if not self.contains_node(in_code):
            in_node = node.Node(in_code)
            self.nodes.append(in_node)
            self.nodes_dict[in_code] = in_node
        else:
            in_node = self.get_node(in_code)

        key = (out_node.code, in_node.code)
        if key in self.links_dict:
            lnk = self.links_dict[key]
            existing_ghost = getattr(lnk, 'is_ghost', False)
            if existing_ghost and not is_ghost:
                # Upgrade ghost link to physical OSM link
                lnk.weight = weight
                lnk.track = track
                lnk.is_ghost = False
                if math.isfinite(weight):
                    self._original_link_weights[key] = weight
            elif not existing_ghost and not is_ghost:
                # Parallel physical OSM edge: keep shorter edge length
                if weight < lnk.weight:
                    lnk.weight = weight
                    lnk.track = track
                    if math.isfinite(weight):
                        self._original_link_weights[key] = weight
            elif existing_ghost and is_ghost:
                lnk.weight = weight
                lnk.track = track
                if math.isfinite(weight):
                    self._original_link_weights[key] = weight
        else:
            new_link = link.Link(out_node, in_node, weight)
            new_link.track = track
            new_link.is_ghost = bool(is_ghost)

            out_node.out_links.append(new_link)
            in_node.in_links.append(new_link)

            self.links.append(new_link)
            self.links_dict[key] = new_link
            if math.isfinite(weight):
                self._original_link_weights[key] = weight

        if not directed and out_code != in_code:
            self.add_link(in_code, out_code, weight, True, track[::-1], is_ghost=is_ghost)

    def get_corridor_osm_codes(self, out_code, in_code):
        """
            Returns the physical OSM node-code sequence [out_code, ..., in_code]
            connecting out_code to in_code on the physical street network.
        """
        if out_code == in_code:
            return [out_code]

        key = (out_code, in_code)
        if key in self.ghost_links and self.ghost_links[key]:
            return self.ghost_links[key]

        out_nd = self.get_node(out_code)
        in_nd = self.get_node(in_code)
        if out_nd is None or in_nd is None:
            return []

        lnk = self.get_link(out_nd, in_nd)
        if lnk is not None and not getattr(lnk, 'is_ghost', False) and math.isfinite(lnk.weight):
            return [out_code, in_code]

        path_nodes = self.define_path(out_nd, in_nd, include_source=True)
        codes = [nd.code for nd in path_nodes]
        if codes:
            self.ghost_links[key] = codes
        return codes

    def populate_ghost_paths(self):
        """
            Precomputes and caches the undisrupted physical OSM path for every
            stop-to-stop ghost link currently in the network.
        """
        for (u_code, v_code), lnk in list(self.links_dict.items()):
            if u_code == v_code:
                continue
            if getattr(lnk, 'is_ghost', False) and (u_code, v_code) not in self.ghost_links:
                out_nd = self.nodes_dict[u_code]
                in_nd = self.nodes_dict[v_code]
                path_nodes = self.define_path(out_nd, in_nd, include_source=True)
                self.ghost_links[(u_code, v_code)] = [nd.code for nd in path_nodes]

    def block_link(self, out_code, in_code, bidirectional=False):
        """
            Blocks a physical OSM road link (or stop-to-stop corridor) by setting its weight
            to infinity AND blocking every stop-to-stop ghost link whose physical OSM path
            traverses the blocked physical edge(s). Clears all routing caches.
            Returns the set of blocked physical (u_code, v_code) edge tuples.
        """
        # Ensure all ghost links have their baseline physical OSM paths cached first
        self.populate_ghost_paths()

        pairs_to_block = [(out_code, in_code)]
        if bidirectional and out_code != in_code:
            pairs_to_block.append((in_code, out_code))

        blocked_phys_edges = set()
        for u_c, v_c in pairs_to_block:
            u_nd = self.get_node(u_c)
            v_nd = self.get_node(v_c)
            if u_nd is None or v_nd is None:
                continue

            direct_lnk = self.get_link(u_nd, v_nd)
            if direct_lnk is not None and not getattr(direct_lnk, 'is_ghost', False):
                blocked_phys_edges.add((u_c, v_c))
            else:
                osm_codes = self.get_corridor_osm_codes(u_c, v_c)
                for idx in range(len(osm_codes) - 1):
                    blocked_phys_edges.add((osm_codes[idx], osm_codes[idx + 1]))
                if direct_lnk is not None:
                    direct_lnk.weight = float('inf')

        # 1. Block the physical OSM link(s)
        for u_c, v_c in blocked_phys_edges:
            p_lnk = self.links_dict.get((u_c, v_c))
            if p_lnk is not None:
                p_lnk.weight = float('inf')

        # 2. Block every stop-to-stop ghost link whose physical OSM path crosses a blocked edge
        for (gh_u, gh_v), gh_lnk in self.links_dict.items():
            if gh_u == gh_v or not getattr(gh_lnk, 'is_ghost', False):
                continue
            codes = self.ghost_links.get((gh_u, gh_v), [])
            for idx in range(len(codes) - 1):
                if (codes[idx], codes[idx + 1]) in blocked_phys_edges:
                    gh_lnk.weight = float('inf')
                    break

        self.clear_routing_caches()
        return blocked_phys_edges

    def restore_links(self):
        """
            Restores all link weights to their original finite values and clears caches.
        """
        for key, w in self._original_link_weights.items():
            if key in self.links_dict:
                self.links_dict[key].weight = w
        self.clear_routing_caches()

    def clear_routing_caches(self):
        self.dijkstra_routes = {}
        self.dijkstra_lines_routes = {}
        self._route_cache = {}
        self._transit_signature = None
        self._transit_adj = {}
        self._cached_transfer_nodes = None
        self._cached_transfer_sig = None

    def get_line(self, line_num):
        for ln in self.lines:
            if ln.name == line_num:
                return ln
        return None

    def generate(self, nodes_num, links_num, s_weight):
        nodes_num = max(2, nodes_num)
        links_num = max(1, min(links_num, nodes_num * (nodes_num - 1)))

        self.nodes = []
        self.nodes_dict = {}
        for i in range(1, nodes_num + 1):
            nd = node.Node(i)
            self.nodes.append(nd)
            self.nodes_dict[i] = nd

        l_num = 0
        while l_num < links_num:
            out_node = random.choice(self.nodes)
            in_node = random.choice(self.nodes)
            while out_node is in_node:
                in_node = random.choice(self.nodes)
            if not self.contains_link(out_node, in_node):
                self.add_link(out_node.code, in_node.code, s_weight.get_value(), True)
                l_num += 1

    def gen_lines(self, lines_num, s_stops_num):
        for _ in range(lines_num):
            stops_num = max(2, int(s_stops_num.get_value()))
            stops = []
            stop = random.choice(self.nodes)
            while len(stop.out_links) == 0:
                stop = random.choice(self.nodes)
            stops.append(stop.code)
            for _ in range(stops_num - 1):
                candidates = [
                    lnk.in_node for lnk in stop.out_links
                    if len(lnk.in_node.out_links) > 0 and lnk.in_node.code not in stops
                ]
                if not candidates:
                    break
                stop = random.choice(candidates)
                stops.append(stop.code)
            if len(stops) >= 2:
                self.lines.append(line.Line(self, stops))

    # ------------------------------------------------------------------
    # Physical road-graph shortest paths (excludes ghost links!)
    # ------------------------------------------------------------------

    def dijkstra(self, source):
        """
            Sparse heap-based Dijkstra on physical OSM road links (`is_ghost == False`).
            Returns a dict mapping `node_code -> predecessor_Node` (memory-safe for any node ID).
        """
        if source in self.dijkstra_routes:
            return self.dijkstra_routes[source]

        distance = {source.code: 0.0}
        previous = {source.code: None}
        heap = [(0.0, source.code, source)]

        while heap:
            dist_u, u_code, u = heapq.heappop(heap)
            if dist_u > distance.get(u_code, float('inf')):
                continue

            for lnk in u.out_links:
                if getattr(lnk, 'is_ghost', False):
                    continue
                v = lnk.in_node
                if v is u:
                    continue
                w = lnk.weight
                if w is None or not math.isfinite(w) or w < 0:
                    continue
                v_code = v.code
                alt = dist_u + w
                if alt < distance.get(v_code, float('inf')):
                    distance[v_code] = alt
                    previous[v_code] = u
                    heapq.heappush(heap, (alt, v_code, v))

        return previous

    def define_path(self, source, target, include_source=False):
        """
            Target-stopped sparse Dijkstra on physical OSM road links (`is_ghost == False`).
            Terminates as soon as `target` is popped from the heap and caches nothing.
        """
        if source is None or target is None:
            return []
        if source is target:
            return [source] if include_source else []

        target_code = target.code
        distance = {source.code: 0.0}
        previous = {}
        heap = [(0.0, source.code, source)]

        while heap:
            dist_u, u_code, u = heapq.heappop(heap)
            if u_code == target_code:
                break
            if dist_u > distance.get(u_code, float('inf')):
                continue

            for lnk in u.out_links:
                if getattr(lnk, 'is_ghost', False):
                    continue
                v = lnk.in_node
                if v is u:
                    continue
                w = lnk.weight
                if w is None or not math.isfinite(w) or w < 0:
                    continue
                v_code = v.code
                alt = dist_u + w
                if alt < distance.get(v_code, float('inf')):
                    distance[v_code] = alt
                    previous[v_code] = u
                    heapq.heappush(heap, (alt, v_code, v))

        if target_code not in previous:
            return []

        path = []
        curr = target
        visited = set()
        while curr is not source:
            if curr.code in visited:
                return []
            visited.add(curr.code)
            path.append(curr)
            curr = previous.get(curr.code)
            if curr is None:
                return []

        if include_source:
            path.append(source)
        path.reverse()
        return path

    def define_distance(self, path, source=None):
        """
            Computes total road length [km] along `path`.
            Pass `source` when `path` excludes the origin node so the first edge is counted.
            Returns float('inf') if `path` is empty or contains a missing/blocked link.
        """
        if not path:
            return float('inf')

        dist = 0.0
        if source is not None and path[0] is not source:
            first_lnk = self.get_link(source, path[0])
            if first_lnk is None or not math.isfinite(first_lnk.weight):
                return float('inf')
            dist += first_lnk.weight

        for i in range(len(path) - 1):
            lnk = self.get_link(path[i], path[i + 1])
            if lnk is None or not math.isfinite(lnk.weight):
                return float('inf')
            dist += lnk.weight
        return dist

    # ------------------------------------------------------------------
    # Expanded transit-leg graph (synchronized with Line & Vehicle)
    # ------------------------------------------------------------------

    def _extract_line_legs(self, ln):
        if len(ln.nodes) < 2 or len(ln.vehicles) == 0:
            return []

        walk = ln._build_cycle_walk()
        if len(walk) < 2:
            return []

        end_stops_set = set(ln.end_stops)

        if walk[0] is walk[-1]:
            if walk[0] not in end_stops_set:
                rotated = False
                for idx, nd in enumerate(walk[:-1]):
                    if nd in end_stops_set:
                        walk = walk[idx:-1] + walk[:idx] + [nd]
                        rotated = True
                        break
                if not rotated:
                    walk = walk[:-1] + walk

        legs = []
        current_leg = [walk[0]]
        for nxt in walk[1:]:
            prev = current_leg[-1]
            w = ln._get_step_weight(prev, nxt)
            if not math.isfinite(w):
                if len(current_leg) >= 2:
                    legs.append(current_leg)
                current_leg = [nxt]
                continue

            current_leg.append(nxt)
            if nxt in end_stops_set:
                if len(current_leg) >= 2:
                    legs.append(current_leg)
                current_leg = [nxt]

        if len(current_leg) >= 2:
            legs.append(current_leg)

        return legs

    def _compute_transit_signature(self, stops_codes):
        line_sigs = []
        for ln in self.lines:
            walk = ln._build_cycle_walk()
            fin_weight_sum = 0.0
            inf_count = 0
            for i in range(len(walk) - 1):
                w = ln._get_step_weight(walk[i], walk[i + 1])
                if not math.isfinite(w):
                    inf_count += 1
                else:
                    fin_weight_sum += w
            line_sigs.append((
                id(ln),
                len(ln.nodes),
                len(ln.vehicles),
                ln.same_back_direction,
                ln.velocity,
                ln.intermediate_stop_duration,
                ln.end_stop_duration,
                tuple(d.code for d in ln.dijkstra_nodes),
                tuple(e.code for e in ln.end_stops),
                round(fin_weight_sum, 4),
                inf_count,
            ))
        return (stops_codes, tuple(line_sigs))

    def _build_transit_graph(self, stops=None):
        if stops is None:
            stops = self.stops
        stops_set = set(stops)
        stops_codes = tuple(sorted(nd.code for nd in stops_set))
        sig = self._compute_transit_signature(stops_codes)

        if self._transit_signature == sig:
            return

        self.dijkstra_lines_routes = {}
        self._route_cache = {}
        adj = {('stop', nd.code): [] for nd in stops_set}

        leg_id = 0
        for ln in self.lines:
            if len(ln.vehicles) == 0 or ln.velocity <= 0:
                continue

            legs = self._extract_line_legs(ln)
            if not legs:
                continue

            turn_t = ln.turnaround_time
            if not math.isfinite(turn_t) or turn_t <= 0:
                turn_t = 15.0 * len(ln.vehicles)
            headway = max(1.0, float(round(turn_t / len(ln.vehicles), 0)))
            boarding_cost = 0.5 * headway

            end_stops_set = set(ln.end_stops)
            detour_set = set(ln.dijkstra_nodes) - end_stops_set

            for leg in legs:
                for i, nd in enumerate(leg):
                    leg_state = ('leg', leg_id, i)
                    adj[leg_state] = []

                    if nd in stops_set and nd not in detour_set:
                        stop_state = ('stop', nd.code)
                        if i < len(leg) - 1:
                            adj[stop_state].append((leg_state, boarding_cost))
                        if i > 0:
                            adj[leg_state].append((stop_state, 0.0))

                    if i < len(leg) - 1:
                        nxt = leg[i + 1]
                        w = ln._get_step_weight(nd, nxt)
                        if math.isfinite(w):
                            if nd in end_stops_set:
                                dwell = float(ln.end_stop_duration)
                            elif nd in detour_set:
                                dwell = 0.0
                            else:
                                dwell = float(ln.intermediate_stop_duration)
                            ride_t = 60.0 * w / ln.velocity + dwell
                            adj[leg_state].append((('leg', leg_id, i + 1), ride_t))

                leg_id += 1

        self._transit_adj = adj
        self._transit_signature = sig

    def dijkstra_lines(self, source, stops=None):
        self._build_transit_graph(stops)
        if source in self.dijkstra_lines_routes:
            return self.dijkstra_lines_routes[source]

        start_state = ('stop', source.code)
        if start_state not in self._transit_adj:
            self.dijkstra_lines_routes[source] = {}
            return {}

        distance = {start_state: 0.0}
        previous = {start_state: None}
        heap = [(0.0, 0, start_state)]
        counter = 1

        adj = self._transit_adj
        while heap:
            dist_u, _, u_state = heapq.heappop(heap)
            if dist_u > distance[u_state]:
                continue

            for v_state, w in adj.get(u_state, ()):
                alt = dist_u + w
                if alt < distance.get(v_state, float('inf')):
                    distance[v_state] = alt
                    previous[v_state] = u_state
                    heapq.heappush(heap, (alt, counter, v_state))
                    counter += 1

        self.dijkstra_lines_routes[source] = previous
        return previous

    def define_path_lines(self, source, target, stops=None):
        if source is None or target is None or source is target:
            return []

        previous = self.dijkstra_lines(source, stops)
        target_state = ('stop', target.code)
        if target_state not in previous:
            return []

        stop_codes = []
        state = target_state
        while state is not None:
            if state[0] == 'stop':
                stop_codes.append(state[1])
            state = previous.get(state)

        stop_codes.reverse()
        if not stop_codes or stop_codes[0] != source.code:
            return []
        return [self.nodes_dict[c] for c in stop_codes[1:]]

    def define_destinations(self, source, target, stops=None, return_reachability=False):
        if stops is None:
            stops = self.stops
        self._build_transit_graph(stops)

        cache_key = (source.code, target.code)
        if cache_key in self._route_cache:
            dests, reachable = self._route_cache[cache_key]
            return (dests[:], reachable) if return_reachability else dests[:]

        dests = self.define_path_lines(source, target, stops)
        if not dests:
            result = ([target], False)
        else:
            result = (dests, True)

        self._route_cache[cache_key] = result
        return (result[0][:], result[1]) if return_reachability else result[0][:]

    # ------------------------------------------------------------------
    # Demand generation
    # ------------------------------------------------------------------

    def gen_demand(self, duration, stops=None, is_stochastic=True, early_shift=0):
        """
            Generates passenger demand for trips in the network.
            For stochastic demand, arrivals are generated over (early_shift, duration]
            exclusively at genuine transit stops with initialized `s_interval`.
        """
        if stops is None:
            if is_stochastic:
                stops = [nd for nd in self.stops if nd.s_interval is not None]
            else:
                stops = list(self.stops)

        for nd in self.nodes:
            nd.reset()

        self.demand = []
        self.stops_dict = {stops[i]: i for i in range(len(stops))}
        self._build_transit_graph(stops)

        valid_targets = {source: [t for t in stops if t is not source] for source in stops}

        if is_stochastic:
            for source in stops:
                if source.s_interval is None:
                    continue
                targets = valid_targets[source]
                if not targets:
                    continue
                step = max(0.1, round(source.s_interval.get_value(), 1))
                time = early_shift + step
                while time <= duration:
                    new_passenger = passenger.Passenger(net=self)
                    new_passenger.m_appearance = time
                    new_passenger.origin_node = source

                    target = random.choice(targets)
                    dests, reachable = self.define_destinations(
                        source, target, stops, return_reachability=True
                    )
                    new_passenger.destination_nodes = dests
                    new_passenger.is_reachable = reachable
                    new_passenger.reset()

                    if reachable:
                        source.pass_out.append(new_passenger)
                    self.demand.append(new_passenger)

                    step = max(0.1, round(source.s_interval.get_value(), 1))
                    time += step
        else:
            max_idx_direct = max((len(nd.direct_out) for nd in stops), default=0)
            running_direct_out = [
                sum(nd.direct_out[i] for nd in stops if i < len(nd.direct_out))
                for i in range(max_idx_direct)
            ]

            max_idx_back = max((len(nd.back_out) for nd in stops), default=0)
            running_back_out = [
                sum(nd.back_out[i] for nd in stops if i < len(nd.back_out))
                for i in range(max_idx_back)
            ]

            for nd in stops:
                targets = valid_targets[nd]
                if not targets:
                    continue

                time = 0
                for din in nd.direct_in:
                    if din > 0:
                        st = stochastic.Stochastic(law=2, scale=60.0 / din)
                        t = st.get_value()
                        while t <= 60:
                            t += st.get_value()
                            new_passenger = passenger.Passenger(net=self)
                            new_passenger.m_appearance = time + t
                            new_passenger.origin_node = nd

                            destination_node = random.choice(targets)
                            find_next = True
                            while find_next:
                                idx = min(time // 60, len(nd.direct_in) - 1)
                                if running_direct_out[idx] - nd.direct_out[idx] >= 1:
                                    if destination_node.direct_out[idx] > 0:
                                        destination_node.direct_out[idx] -= 1
                                        running_direct_out[idx] -= 1
                                        find_next = False
                                    else:
                                        destination_node = random.choice(targets)
                                else:
                                    find_next = False

                            dests, reachable = self.define_destinations(
                                nd, destination_node, stops, return_reachability=True
                            )
                            new_passenger.destination_nodes = dests
                            new_passenger.is_reachable = reachable
                            new_passenger.reset()
                            if reachable:
                                nd.pass_out.append(new_passenger)
                            self.demand.append(new_passenger)
                        time += 60

                time = 0
                for bin_val in nd.back_in:
                    if bin_val > 0:
                        st = stochastic.Stochastic(law=2, scale=60.0 / bin_val)
                        t = st.get_value()
                        while t <= 60:
                            t += st.get_value()
                            new_passenger = passenger.Passenger(net=self)
                            new_passenger.m_appearance = time + t
                            new_passenger.origin_node = nd

                            destination_node = random.choice(targets)
                            find_next = True
                            while find_next:
                                idx = min(time // 60, len(nd.back_in) - 1)
                                if running_back_out[idx] - nd.back_out[idx] >= 1:
                                    if destination_node.back_out[idx] > 0:
                                        destination_node.back_out[idx] -= 1
                                        running_back_out[idx] -= 1
                                        find_next = False
                                    else:
                                        destination_node = random.choice(targets)
                                else:
                                    find_next = False

                            dests, reachable = self.define_destinations(
                                nd, destination_node, stops, return_reachability=True
                            )
                            new_passenger.destination_nodes = dests
                            new_passenger.is_reachable = reachable
                            new_passenger.reset()
                            if reachable:
                                nd.pass_out.append(new_passenger)
                            self.demand.append(new_passenger)
                    time += 60

    def gen_demand_lines(self, duration, stops_to_gen, is_stochastic=True, early_shift=0):
        self.gen_demand(
            duration=duration,
            stops=stops_to_gen,
            is_stochastic=is_stochastic,
            early_shift=early_shift,
        )

    @property
    def od_matrix(self):
        od = {}
        for origin in self.nodes:
            for destination in self.nodes:
                od[(origin.code, destination.code)] = 0
        for psg in self.demand:
            od[(psg.origin_node.code, psg.destination_nodes[-1].code)] += 1
        return od

    def print_od_matrix(self):
        od = self.od_matrix
        res = 'OD\t'
        for nd in self.nodes:
            res += str(nd.code) + '\t'
        res += '\n'
        for origin in self.nodes:
            res += str(origin.code) + '\t'
            for destination in self.nodes:
                res += str(od[(origin.code, destination.code)]) + '\t'
            res += '\n'
        print(res)

    # ------------------------------------------------------------------
    # Simulation engine & KPI reporting
    # ------------------------------------------------------------------

    def simulate(self, duration=8 * 60, time_step=1, return_details=False):
        self.duration = duration

        for ln in self.lines:
            if len(ln.vehicles) == 0:
                continue
            ln.define_schedule()
            for v in ln.vehicles:
                v.reset()

        self.time = 0
        while self.time <= self.duration:
            for ln in self.lines:
                if len(ln.vehicles) > 0:
                    ln.run()
            self.time += time_step

        all_vehicles = [v for ln in self.lines for v in ln.vehicles]
        total_boarding_denials = sum(v.boarding_denials for v in all_vehicles)
        max_vehicle_occupancy = max((v.max_occupancy for v in all_vehicles), default=0)

        total_demand = len(self.demand)
        reachable_passengers = [p for p in self.demand if p.is_reachable]
        unreachable_passengers = [p for p in self.demand if p.is_stranded]
        completed_passengers = [p for p in reachable_passengers if p.service_finished]
        unserved_reachable = len(reachable_passengers) - len(completed_passengers)

        if completed_passengers:
            wait_times = np.array([p.wait_time for p in completed_passengers], dtype=float)
            origin_waits = np.array([p.origin_wait_time for p in completed_passengers], dtype=float)
            transfer_waits = np.array([p.transfer_wait_time for p in completed_passengers], dtype=float)
            ride_times = np.array([p.ride_time for p in completed_passengers], dtype=float)
            travel_times = np.array([p.travel_time for p in completed_passengers], dtype=float)
            transfers = np.array([p.transits_number for p in completed_passengers], dtype=float)
            wait_per_boarding = wait_times / (transfers + 1.0)

            direct_waits = wait_times[transfers == 0]
            multi_leg_waits = wait_times[transfers > 0]

            avg_wait = float(wait_times.mean())
            stats = {
                'total_demand': total_demand,
                'reachable_passengers': len(reachable_passengers),
                'unreachable_passengers': len(unreachable_passengers),
                'completed_passengers': len(completed_passengers),
                'unserved_reachable_passengers': unserved_reachable,
                'completion_rate': len(completed_passengers) / total_demand if total_demand else 0.0,
                'reachable_completion_rate': (
                    len(completed_passengers) / len(reachable_passengers)
                    if reachable_passengers else 0.0
                ),
                'stranded_rate': len(unreachable_passengers) / total_demand if total_demand else 0.0,
                'avg_wait_time': avg_wait,
                'avg_origin_wait_time': float(origin_waits.mean()),
                'avg_transfer_wait_time': float(transfer_waits.mean()),
                'median_wait_time': float(np.median(wait_times)),
                'std_wait_time': float(np.std(wait_times, ddof=1)) if len(wait_times) > 1 else 0.0,
                'p95_wait_time': float(np.percentile(wait_times, 95)),
                'avg_ride_time': float(ride_times.mean()),
                'avg_travel_time': float(travel_times.mean()),
                'avg_transfers': float(transfers.mean()),
                'avg_wait_per_boarding': float(wait_per_boarding.mean()),
                'direct_trip_share': float((transfers == 0).mean()),
                'direct_avg_wait': float(direct_waits.mean()) if len(direct_waits) else 0.0,
                'transfer_trip_avg_wait': float(multi_leg_waits.mean()) if len(multi_leg_waits) else 0.0,
                'total_boarding_denials': int(total_boarding_denials),
                'max_vehicle_occupancy': int(max_vehicle_occupancy),
            }
        else:
            avg_wait = 0.0
            stats = {
                'total_demand': total_demand,
                'reachable_passengers': len(reachable_passengers),
                'unreachable_passengers': len(unreachable_passengers),
                'completed_passengers': 0,
                'unserved_reachable_passengers': unserved_reachable,
                'completion_rate': 0.0,
                'reachable_completion_rate': 0.0,
                'stranded_rate': len(unreachable_passengers) / total_demand if total_demand else 0.0,
                'avg_wait_time': 0.0,
                'avg_origin_wait_time': 0.0,
                'avg_transfer_wait_time': 0.0,
                'median_wait_time': 0.0,
                'std_wait_time': 0.0,
                'p95_wait_time': 0.0,
                'avg_ride_time': 0.0,
                'avg_travel_time': 0.0,
                'avg_transfers': 0.0,
                'avg_wait_per_boarding': 0.0,
                'direct_trip_share': 0.0,
                'direct_avg_wait': 0.0,
                'transfer_trip_avg_wait': 0.0,
                'total_boarding_denials': int(total_boarding_denials),
                'max_vehicle_occupancy': int(max_vehicle_occupancy),
            }

        self.last_run_stats = stats

        line_travel_times = {ln: [] for ln in self.lines}
        for psg in completed_passengers:
            for i, vhcl in enumerate(psg.used_vehicles):
                if vhcl.line not in line_travel_times or i >= len(psg.m_boarding):
                    continue
                b_time = psg.m_boarding[i]
                d_time = psg.m_disembarkation[i]
                if b_time < 0:
                    continue
                if d_time >= b_time:
                    time_on_line = d_time - b_time
                else:
                    time_on_line = self.duration - b_time
                line_travel_times[vhcl.line].append(time_on_line)

        avg_line_travel_times = {
            ln: (sum(times) / len(times) if times else 0.0)
            for ln, times in line_travel_times.items()
        }

        for v in all_vehicles:
            v.servicing.clear()
            v.serviced_passengers.clear()
        for nd in self.nodes:
            nd.pass_in.clear()

        if return_details:
            return avg_wait, avg_line_travel_times, stats
        return avg_wait, avg_line_travel_times

    def reset(self):
        for nd in self.nodes:
            nd.reset()
        for psg in self.demand:
            psg.reset()
            if psg.is_reachable and psg.origin_node is not None:
                psg.origin_node.pass_out.append(psg)
        for ln in self.lines:
            ln.reset()

    # ------------------------------------------------------------------
    # File I/O
    # ------------------------------------------------------------------

    def load_from_file(self, file_name, load_tracks=False):
        with open(file_name, 'r', encoding='utf-8') as f:
            for data_line in f:
                stripped = data_line.strip()
                if not stripped:
                    continue
                data = stripped.split('\t')
                track = []
                if load_tracks and len(data) > 3 and data[3]:
                    coords = data[3].split(':')
                    for idx in range(0, len(coords), 2):
                        track.append((float(coords[idx]), float(coords[idx + 1])))
                self.add_link(
                    int(data[0]),
                    int(data[1]),
                    weight=float(data[2]),
                    directed=True,
                    track=track,
                    is_ghost=False,
                )

    def load_nodes_from_file(self, file_name):
        self.nodes = []
        self.nodes_dict = {}
        with open(file_name, 'r', encoding='utf-8') as f:
            for data_line in f:
                stripped = data_line.strip()
                if not stripped:
                    continue
                data = stripped.split('\t')
                code = int(data[0])
                if code in self.nodes_dict:
                    continue
                next_node = node.Node(code=code, name=data[1])
                next_node.latitude = float(data[2])
                next_node.longitude = float(data[3])
                self.nodes.append(next_node)
                self.nodes_dict[code] = next_node

    def print_characteristics(self):
        print("Links list:")
        for lnk in self.links:
            print(f"{lnk.out_node.code} - {lnk.in_node.code}: {round(lnk.weight, 2)}, ")
        print("Lines list:")
        for ln in self.lines:
            print(ln.trace_string, round(ln.line_length, 2))