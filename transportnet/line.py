import math


class Line:
    """
        Public transport line
    """

    def __init__(self, net, codes, end_codes=None):
        # route configuration
        self.net = net
        self.nodes = []

        if len(codes) < 2:
            raise ValueError("Line should contain at least 2 nodes.")

        existing_stops = set(self.net.stops)
        for code in codes:
            if net.contains_node(code):
                nd = self.net.get_node(code)
                nd.is_stop = True
                self.nodes.append(nd)
                if nd not in existing_stops:
                    self.net.stops.append(nd)
                    existing_stops.add(nd)
            else:
                raise ValueError(f"No such node in the net: {code}")

        for idx in range(len(self.nodes) - 1):
            out_node = self.nodes[idx]
            in_node = self.nodes[idx + 1]
            if not net.contains_link(out_node, in_node):
                raise ValueError(
                    f"No such link in the net: {out_node.code} - {in_node.code}"
                )

        # collection of vehicles operating on the line
        self.vehicles = []
        # schedule parameters [min]
        self.nodes_sequence = []
        self.same_back_direction = True  # True: self.nodes is one-way, vehicle returns along reverse path
        self.schedule_shift = 0
        self.end_stop_duration = 5
        self.intermediate_stop_duration = 1

        if end_codes is None or len(end_codes) < 2:
            self.end_stops = [self.nodes[0], self.nodes[-1]]
        else:
            first_end = self.net.get_node(end_codes[0])
            last_end = self.net.get_node(end_codes[-1])
            if first_end is None or last_end is None:
                raise ValueError(f"Invalid end_codes for line: {end_codes}")
            self.end_stops = [first_end, last_end]

        # mean velocity of vehicles on the line [km/h]
        self.velocity = 25
        # non-stop OSM nodes inserted during Dijkstra dynamic rerouting
        self.dijkstra_nodes = []
        # name of the line
        self.name = ''

    def __str__(self):
        return 'Line: ' + ' '.join(str(nd.code) for nd in self.nodes)

    @staticmethod
    def _collapse_consecutive(seq):
        """
            Collapses consecutive identical Node references (zero-length self-hops
            when adjacent GTFS stops project to the same OSM node).
        """
        if not seq:
            return []
        collapsed = [seq[0]]
        for nd in seq[1:]:
            if nd is not collapsed[-1]:
                collapsed.append(nd)
        if len(collapsed) < 2 and len(seq) >= 2:
            return [seq[0], seq[-1]]
        return collapsed

    def _has_closing_link(self):
        if len(self.nodes) < 2:
            return False
        lnk = self.net.get_link(self.nodes[-1], self.nodes[0])
        return lnk is not None and math.isfinite(lnk.weight)

    def _build_cycle_walk(self):
        """
            Constructs the ordered node walk for one full operational cycle.
            For looping services, walk[0] is walk[-1].
        """
        if len(self.nodes) < 2:
            return list(self.nodes)

        base = self._collapse_consecutive(self.nodes)
        if len(base) < 2:
            return base

        if self.same_back_direction:
            # Outbound base[0 -> -1] followed by inbound base[-2 -> 0]
            walk = base + list(reversed(base[:-1]))
            return self._collapse_consecutive(walk)

        # same_back_direction == False: self.nodes already encodes the two-way trace
        if base[0] is not base[-1] and self._has_closing_link():
            walk = base + [base[0]]
            return self._collapse_consecutive(walk)

        return base

    def _get_step_weight(self, out_node, in_node):
        """
            Returns link weight [km] between out_node and in_node.
            Falls back to the reverse link weight only if reverse links have not yet
            been added during incremental same_back_direction line construction.
        """
        if out_node is in_node:
            return 0.0
        lnk = self.net.get_link(out_node, in_node)
        if lnk is not None:
            return lnk.weight
        if self.same_back_direction:
            rev_lnk = self.net.get_link(in_node, out_node)
            if rev_lnk is not None:
                return rev_lnk.weight
        return float('inf')

    @property
    def line_length(self):
        """
            Returns the total physical length of one full operational cycle [km]
        """
        walk = self._build_cycle_walk()
        length = 0.0
        for idx in range(len(walk) - 1):
            length += self._get_step_weight(walk[idx], walk[idx + 1])
        return length

    @property
    def trace_string(self):
        """
            Returns the line trace as a string containing the codes of its nodes
        """
        return ' - '.join(str(nd.code) for nd in self.nodes)

    @property
    def turnaround_time(self):
        """
            Returns the full cycle turnaround duration [min], consistent with define_schedule()
        """
        if self.velocity <= 0:
            raise ValueError("Line velocity must be positive.")

        walk = self._build_cycle_walk()
        if len(walk) < 2:
            return 0.0

        drive_time = 60.0 * self.line_length / self.velocity

        end_stops_set = set(self.end_stops)
        detour_set = set(self.dijkstra_nodes) - end_stops_set

        # If walk is a closed cycle (walk[0] is walk[-1]), each node in walk[:-1]
        # is departed once per cycle; otherwise dwell occurs at internal nodes walk[1:-1]
        # plus the two endpoints.
        cycle_nodes = walk[:-1] if walk[0] is walk[-1] else walk
        dwell_time = 0.0
        for nd in cycle_nodes:
            if nd in end_stops_set:
                dwell_time += self.end_stop_duration
            elif nd not in detour_set:
                dwell_time += self.intermediate_stop_duration

        return drive_time + dwell_time

    @property
    def turns_number(self):
        """
            Returns the number of full cycles required to cover the simulation duration
        """
        tp = self.turnaround_time
        if tp <= 0 or not math.isfinite(tp):
            return 1
        effective_duration = max(0.0, float(self.net.duration) - min(0.0, float(self.schedule_shift)))
        return max(1, int(effective_duration / tp) + 1)

    @property
    def nodes_reversed(self):
        """
            Returns the list of the line nodes in reverse order
        """
        return list(reversed(self.nodes))

    def define_sequence(self, turns=None):
        """
            Populates self.nodes_sequence with `turns` full operational cycles
        """
        if turns is None:
            turns = self.turns_number
        turns = max(1, int(turns))

        walk = self._build_cycle_walk()
        if len(walk) < 2:
            self.nodes_sequence = walk[:]
            return

        if walk[0] is walk[-1]:
            # Closed loop: stitch `turns` full cycles without duplicating boundary nodes
            nds = walk[:-1] * turns + [walk[-1]]
        else:
            # Non-looping one-way trace: vehicle can only traverse once
            nds = walk[:]

        self.nodes_sequence = nds

    def define_schedule(self):
        """
            Defines stop arrival/departure schedules for all vehicles on the line.
            Accumulates exact floating-point travel times across non-stop detour nodes
            (dijkstra_nodes) and records stop events only at actual stops.
        """
        if not self.vehicles:
            self.nodes_sequence = []
            return
        if self.velocity <= 0:
            raise ValueError("Line velocity must be positive.")

        tp = self.turnaround_time
        if not math.isfinite(tp) or tp <= 0:
            raise ValueError(
                f"Line {self.name} has non-finite or zero turnaround time ({tp}); "
                f"check for unrerouted blocked links."
            )

        interval = max(1.0, float(round(tp / len(self.vehicles), 0)))
        self.define_sequence(self.turns_number)

        if not self.nodes_sequence:
            return

        end_stops_set = set(self.end_stops)
        detour_set = set(self.dijkstra_nodes) - end_stops_set

        t0 = float(self.schedule_shift)
        for vhcl in self.vehicles:
            vhcl.schedule = []
            vhcl.last_move = None

            exact_st = t0
            first_node = self.nodes_sequence[0]
            t_prev = int(round(exact_st))
            vhcl.schedule.append((t_prev, first_node))

            for idx in range(1, len(self.nodes_sequence)):
                prev_node = self.nodes_sequence[idx - 1]
                curr_node = self.nodes_sequence[idx]

                # Add dwell/layover time at prev_node for all nodes after initial departure
                if idx > 1:
                    if prev_node in end_stops_set:
                        exact_st += self.end_stop_duration
                    elif prev_node not in detour_set:
                        exact_st += self.intermediate_stop_duration

                weight = self._get_step_weight(prev_node, curr_node)
                if not math.isfinite(weight):
                    raise ValueError(
                        f"Line {self.name} traverses blocked or missing link "
                        f"{prev_node.code} -> {curr_node.code}."
                    )
                exact_st += 60.0 * weight / self.velocity

                # Emit schedule event only at actual transit stops (skipping non-stop detour nodes)
                if curr_node not in detour_set:
                    t_curr = max(t_prev, int(round(exact_st)))
                    if (t_curr, curr_node) != vhcl.schedule[-1]:
                        vhcl.schedule.append((t_curr, curr_node))
                        t_prev = t_curr

            t0 += interval

    def add_vehicles(self, vehicles):
        """
            Adds vehicles to run on the line
        """
        for vhcl in vehicles:
            vhcl.line = self
            self.vehicles.append(vhcl)

    def contains_node(self, nd):
        if nd in self.end_stops:
            return nd in self.nodes
        return nd in self.nodes and nd not in self.dijkstra_nodes

    def run(self):
        """
            Runs one simulation step for all vehicles on the line
        """
        for vhcl in self.vehicles:
            vhcl.move()

    def reset(self):
        self.nodes_sequence = []
        self.schedule_shift = 0