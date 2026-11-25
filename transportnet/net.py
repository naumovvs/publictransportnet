import random
import numpy as np
# import threading as th
from stochastic import stochastic
from transportnet import line
from transportnet import link
from transportnet import node
from transportnet import passenger


class Net:
    """
        Net as the graph model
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
        # ghost links dictionary
        self.ghost_links = {}
        #stops list
        self.stops = []
        ###stops dict for dijkstra
        self.stops_dict = {}
        ###dictionary of links to spped up get_link function
        self.links_dict = {}
        ###dijkstra function optimisation
        self.dijkstra_lines_routes = {}
        self.dijkstra_routes = {}

    @property
    def total_wait_time(self):
        return sum([p.wait_time for p in self.demand])

    @property
    def sum_vehicles_time(self):
        sum_vehicles_time = 0
        for ln in self.lines:
            for v in ln.vehicles:
                sum_vehicles_time += v.schedule[-1][0] - v.schedule[0][0]
        return sum_vehicles_time

    # @property
    # def transfer_nodes(self):
    #     transfers = []
    #     for a_line in self.lines:
    #         for nd in a_line.nodes:
    #             for other_line in self.lines:
    #                 if a_line is not other_line and \
    #                                 nd in other_line.nodes and\
    #                                 nd not in transfers:
    #                     transfers.append(nd)
    #     return transfers

    @property
    def transfer_nodes(self):
        # Return the cached list if it exists to avoid recalculating
        if hasattr(self, '_cached_transfer_nodes'):
            return self._cached_transfer_nodes
            
        transfers = set()
        for a_line in self.lines:
            for nd in a_line.nodes:
                for other_line in self.lines:
                    if a_line is not other_line and nd in other_line.nodes:
                        transfers.add(nd)
                        
        self._cached_transfer_nodes = list(transfers)
        return self._cached_transfer_nodes

    @property
    def line_intervals(self):
        """
            Returns a dictionary mapping each line (by its name) to its dispatch interval in minutes.
            to its dispatch interval in minutes.
        """
        intervals = {}
        for ln in self.lines:
            if len(ln.vehicles) > 0:
                # The interval calculation matches the logic in ln.define_schedule()
                interval = round(ln.turnaround_time / len(ln.vehicles), 0)
                intervals[ln.name] = interval
            else:
                # If a line has no vehicles, the interval is technically infinite
                intervals[ln.name] = float('inf')
                
        return intervals

    def contains_node(self, node_code):
        """"
            Determines if the network contains a node with the specified code in O(1) time
        """
        return node_code in self.nodes_dict

    def get_node(self, code):
        """"
            Returns the node with the specified code in O(1) time
        """
        return self.nodes_dict.get(code, None)

    def contains_link(self, out_node, in_node):
        """
            Checks if the net contains a link in O(1) time
        """
        return f'{out_node}, {in_node}' in self.links_dict

    def get_link(self, out_node, in_node):
        """" Returns the first found link with the specified out and in nodes """
        if self.links_dict:
            try:
                return self.links_dict[f'{out_node}, {in_node}']
            except:
                return None
        for lnk in self.links:
            if lnk.out_node is out_node and lnk.in_node is in_node:
                return lnk
        return None

    def add_link(self, out_code, in_code, weight=0, directed=False, track=None):
        """
            Adds a link with the specified characteristics using dictionary lookups
        """
        if track is None:
            track = []

        # 1. Safely retrieve or create the out_node
        if not self.contains_node(out_code):
            out_node = node.Node(out_code)
            self.nodes.append(out_node)
            self.nodes_dict[out_code] = out_node
        else:
            out_node = self.get_node(out_code)

        # 2. Safely retrieve or create the in_node
        if not self.contains_node(in_code):
            in_node = node.Node(in_code)
            self.nodes.append(in_node)
            self.nodes_dict[in_code] = in_node
        else:
            in_node = self.get_node(in_code)

        # 3. Create or update the link between the two nodes
        if self.contains_link(out_node, in_node):
            # Update existing link
            lnk = self.links_dict[f'{out_node}, {in_node}']
            lnk.weight = weight
            lnk.track = track
        else:
            # Create a new link
            new_link = link.Link(out_node, in_node, weight)
            new_link.track = track
            
            out_node.out_links.append(new_link)
            in_node.in_links.append(new_link)
            
            self.links.append(new_link)
            self.links_dict[f'{out_node}, {in_node}'] = new_link

        # 4. Handle reverse linking for undirected connections
        if not directed:
            self.add_link(in_code, out_code, weight, True, track[::-1])

    def get_line(self, line_num):
        for ln in self.lines:
            if ln.name == line_num:
                return ln
        return None

    def generate(self, nodes_num, links_num, s_weight):
        """
            nodes_num - number of nodes in the net
            links_num - number of links in the net
            s_weight - stochastic variable of the links weight
        """
        # limit lower bound for the number of nodes
        if nodes_num < 2:
            nodes_num = 2
        # limit lower bound for the number of links
        if links_num < 1:
            links_num = 1
        # limit upper bound for the number of links
        if links_num > nodes_num * (nodes_num - 1):
            links_num = nodes_num * (nodes_num - 1)
        # define a set of the network nodes
        for i in range(1, nodes_num + 1):
            self.nodes.append(node.Node(i))
        # generate random set of the network links
        # ! some nodes in the network could not be linked
        l_num = 0  # counter for the links number
        while l_num < links_num:
            out_node = random.choice(self.nodes)
            in_node = random.choice(self.nodes)
            while out_node is in_node:
                in_node = random.choice(self.nodes)
            if not self.contains_link(out_node, in_node):
                self.add_link(out_node.code, in_node.code, s_weight.get_value(), True)
                l_num += 1

    def gen_lines(self, lines_num, s_stops_num):
        """
            Generates specified number of lines which contain the random number of stops
            lines_num - number of lines
            s_stop_num - stochastic variable of the stops number
        """
        # line could contain more than 1 stop in the same node: an appropriate check should be added
        for idx_line in range(lines_num):
            stops_num = int(s_stops_num.get_value())
            if stops_num < 2:
                stops_num = 2
            stops = []
            stop = random.choice(self.nodes)  # begin stop
            while len(stop.out_links) == 0:
                stop = random.choice(self.nodes)
            stops.append(stop.code)
            for idx_stop in range(stops_num - 1):
                next_stop = (random.choice(stop.out_links)).in_node
                while len(next_stop.out_links) == 0 or next_stop.code in stops:
                    next_stop = (random.choice(stop.out_links)).in_node
                stop = next_stop
                stops.append(stop.code)
            self.lines.append(line.Line(self, stops))

    def dijkstra(self, source):
        # 1 function Dijkstra(Graph, source):
        # 2     dist[source]:= 0                // Distance from source to source
        # 3     for each vertex v in Graph:     // Initializations
        # 4         if v != source
        # 5             dist[v]:= infinity      // Unknown distance function from source to v
        # 6             previous[v]:= undefined // Previous node in optimal path from source
        # 7         end if
        # 8         add v to Q                  // All nodes initially in Q
        # 9     end for
        # 10
        # 11    while Q is not empty:                   // The main loop
        # 12        u:= vertex in Q with min dist[u]    // Source node in first case
        # 13        remove u from Q
        # 14
        # 15        for each neighbor v of u:           // where v has not yet been removed from Q.
        # 16            alt:= dist[u] + length(u, v)
        # 17            if alt < dist[v]:               // A shorter path to v has been found
        # 18                dist[v]:= alt
        # 19                previous[v]:= u
        # 20            end if
        # 21        end for
        # 22    end while
        # 23 return dist[], previous[]
        # 24 end function
        if source in self.dijkstra_routes.keys():
            return self.dijkstra_routes[source]
                
        size = max([nd.code for nd in self.nodes])
        distance = [float('inf') for _ in range(size)]
        previous = [None for _ in range(size)]
        q = self.nodes[:]
        distance[source.code - 1] = 0
        while len(q) > 0:
            u = q[0]
            min_distance = distance[u.code - 1]
            for nd in q:
                if distance[nd.code - 1] < min_distance:
                    u = nd
                    min_distance = distance[u.code - 1]
            q.remove(u)
            neighbors = [lnk.in_node for lnk in u.out_links]
            for v in neighbors:
                alt = distance[u.code - 1] + self.get_link(u, v).weight
                if alt < distance[v.code - 1]:
                    distance[v.code - 1] = alt
                    previous[v.code - 1] = u
        self.dijkstra_routes[source] = previous
        return previous

    def dijkstra_lines(self, source, stops=None):
        
        if source in self.dijkstra_lines_routes.keys():
            return self.dijkstra_lines_routes[source]

        if not stops:
            stops = self.stops

        size = len(stops)
        stops_dict = self.stops_dict
        distance = [float('inf') for _ in range(size)]
        previous = [None for _ in range(size)]
        q = stops[:]
        distance[stops_dict[source]] = 0
        while len(q) > 0:
            u = q[0]
            min_distance = distance[stops_dict[u]]
            for nd in q:
                if distance[stops_dict[nd]] < min_distance:
                    u = nd
                    min_distance = distance[stops_dict[u]]
            q.remove(u)
            neighbors = [lnk.in_node for lnk in u.out_links]
            for v in neighbors:
                if v in stops:
                    alt = distance[stops_dict[u]] + self.get_link(u, v).weight
                    if alt < distance[stops_dict[v]]:
                        distance[stops_dict[v]] = alt
                        previous[stops_dict[v]] = u
        self.dijkstra_lines_routes[source] = previous
        return previous
    
    def define_path(self, source, target):
        # 1 S:= empty sequence
        # 2 u:= target
        # 3 while previous[u] is defined:       // Construct the shortest path with a stack S
        # 4     insert u at the beginning of S  // Push the vertex into the stack
        # 5     u:= previous[u]                 // Traverse from target to source
        # 6 end while
        previous = self.dijkstra(source)
        u = target
        path = []
        while previous[u.code - 1] is not None:
            path.append(u)
            u = previous[u.code - 1]
        path.reverse()
        return path
    
    def define_distance(self, path):
        dist = 0
        for i in range(len(path)-1):
            dist += self.get_link(path[i], path[i+1]).weight
        return dist

    def define_path_lines(self, source, target, stops=None):
        # 1 S:= empty sequence
        # 2 u:= target
        # 3 while previous[u] is defined:       // Construct the shortest path with a stack S
        # 4     insert u at the beginning of S  // Push the vertex into the stack
        # 5     u:= previous[u]                 // Traverse from target to source
        # 6 end while
        if not stops:
            stops = self.stops

        previous = self.dijkstra_lines(source, stops)
        u = target
        path = []
        while previous[self.stops_dict[u]] is not None:
            path.append(u)
            u = previous[self.stops_dict[u]]
        path.reverse()
        return path

    def define_destinations(self, source, target, stops=None):
        """
            Returns a list of destination nodes for the trip from source to target
            (the list includes the nodes where a passenger changes the line and the target node)
        """
        if not stops:
            stops = self.stops

        destinations = [source]
        
        # Convert to set for O(1) instant lookups
        transfers_set = set(self.transfer_nodes)
        
        path = self.define_path_lines(source, target, stops)
        
        for nd in path:
            if nd in transfers_set:
                destinations.append(nd)
                
        if target not in destinations:
            destinations.append(target)
            
        pos = 0
        while len(destinations) - pos > 2:
            transfer_found = True
            
            # Get valid lines without the heavy NumPy array overhead
            current_node = destinations[pos]
            valid_lines = [l for l in self.lines if l.contains_node(current_node)]
            
            for ln in valid_lines:
                if ln.contains_node(destinations[pos + 1]) and \
                        ln.contains_node(destinations[pos + 2]):
                    destinations.remove(destinations[pos + 1])
                    transfer_found = False
                    break
                    
            if transfer_found:
                pos += 1
                
        return destinations[1:]

    def gen_demand(self, duration, stops=None, is_stochastic=True, early_shift=0):
        """
            Generates demand for trips in the network
            duration - duration of the simulation period, min.
        """
        if not stops:
            stops = self.stops

        self.demand = []
        self.stops_dict = {stops[i]: i for i in range(len(stops))}
        
        # IMPROVEMENT 1: Cache destination routes to avoid redundant pathfinding
        route_cache = {}
        
        # IMPROVEMENT 2: Pre-filter valid targets to avoid while loops during selection
        valid_targets = {source: [t for t in stops if t != source] for source in stops}

        if is_stochastic:
            for source in stops:
                time = early_shift + round(source.s_interval.get_value(), 1)
                while time <= duration:
                    new_passenger = passenger.Passenger(net=self)
                    new_passenger.m_appearance = time
                    new_passenger.origin_node = source
                    
                    # Optimized target selection
                    target = random.choice(valid_targets[source])
                    
                    # Optimized routing using cache
                    if (source, target) not in route_cache:
                        route_cache[(source, target)] = self.define_destinations(source, target, stops)
                    new_passenger.destination_nodes = route_cache[(source, target)]
                    
                    new_passenger.reset() 
                    source.pass_out.append(new_passenger)
                    self.demand.append(new_passenger)
                    time += round(source.s_interval.get_value(), 1)
        else:
            # IMPROVEMENT 3: Pre-calculate running totals for O(1) capacity checks
            max_idx_direct = max((len(nd.direct_out) for nd in stops), default=0)
            running_direct_out = [sum(nd.direct_out[i] for nd in stops if i < len(nd.direct_out)) for i in range(max_idx_direct)]
            
            max_idx_back = max((len(nd.back_out) for nd in stops), default=0)
            running_back_out = [sum(nd.back_out[i] for nd in stops if i < len(nd.back_out)) for i in range(max_idx_back)]

            for nd in stops:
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
                            
                            destination_node = random.choice(valid_targets[nd])
                            find_next = True
                            while find_next:
                                idx = time // 60 if time // 60 < len(nd.direct_in) else len(nd.direct_in) - 1
                                
                                # Evaluate using the O(1) running total check
                                if running_direct_out[idx] - nd.direct_out[idx] >= 1:
                                    if destination_node.direct_out[idx] > 0:
                                        destination_node.direct_out[idx] -= 1
                                        running_direct_out[idx] -= 1  # Update running total dynamically
                                        find_next = False
                                    else:
                                        destination_node = random.choice(valid_targets[nd])
                                else:
                                    find_next = False
                                    
                            # Check cache for non-stochastic routes as well
                            if (nd, destination_node) not in route_cache:
                                route_cache[(nd, destination_node)] = self.define_destinations(nd, destination_node, stops)
                            
                            new_passenger.destination_nodes = route_cache[(nd, destination_node)]
                            new_passenger.current_destination_node = new_passenger.destination_nodes[0]
                            nd.pass_out.append(new_passenger)
                            self.demand.append(new_passenger)
                        time += 60
                        
                time = 0
                for bin in nd.back_in:
                    if bin > 0:
                        st = stochastic.Stochastic(law=2, scale=60.0 / bin)
                        t = st.get_value()
                        while t <= 60:
                            t += st.get_value()
                            new_passenger = passenger.Passenger(net=self)
                            new_passenger.m_appearance = time + t
                            new_passenger.origin_node = nd
                            
                            destination_node = random.choice(valid_targets[nd])
                            find_next = True
                            while find_next:
                                idx = time // 60 if time // 60 < len(nd.back_in) else len(nd.back_in) - 1
                                
                                # Evaluate using the O(1) running total check
                                if running_back_out[idx] - nd.back_out[idx] >= 1:
                                    if destination_node.back_out[idx] > 0:
                                        destination_node.back_out[idx] -= 1
                                        running_back_out[idx] -= 1 # Update running total dynamically
                                        find_next = False
                                    else:
                                        destination_node = random.choice(valid_targets[nd])
                                else:
                                    find_next = False
                                    
                            if (nd, destination_node) not in route_cache:
                                route_cache[(nd, destination_node)] = self.define_destinations(nd, destination_node, stops)
                                
                            new_passenger.destination_nodes = route_cache[(nd, destination_node)]
                            new_passenger.current_destination_node = new_passenger.destination_nodes[0]
                            nd.pass_out.append(new_passenger)
                            self.demand.append(new_passenger)
                    time += 60

    def gen_demand_lines(self, duration, stops_to_gen, is_stochastic=True):
        """
            Generates demand for trips on the selected lines
            duration - duration of the simulation period, min.
        """ 
        self.demand = []
        if is_stochastic:
            for source in stops_to_gen:
                #print(self.stops.index(source))
                time = round(source.s_interval.get_value(), 1)
                while time <= duration:
                    # generating a new passenger
                    new_passenger = passenger.Passenger(net=self)
                    new_passenger.m_appearance = time
                    new_passenger.origin_node = source
                    # defining the target node - random choice rule (can't be the same as origin node)
                    target = random.choice(stops_to_gen)
                    while target == source:
                        target = random.choice(stops_to_gen)
                    new_passenger.destination_nodes = self.define_destinations(source, target)
                    # print(time, [new_passenger.origin_node.code] + [nd.code for nd in new_passenger.destination_nodes])
                    new_passenger.reset() # set initial values of boarding and disembarkation times
                    # adding the passenger to the origin node collection
                    source.pass_out.append(new_passenger)
                    self.demand.append(new_passenger)
                    time += round(source.s_interval.get_value(), 1)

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

    # def simulate(self, duration=8*60, time_step=1):
    #     """
    #         Simulation of the transport network
    #     """
    #     self.duration = duration
    #     # demand generation !!!
    #     # self.gen_demand(duration=self.duration, is_stochastic=True)
    #     # define schedules
    #     for ln in self.lines:
    #         ln.define_schedule()
    #         for v in ln.vehicles:
    #             # put zero values to the vehicle characteristics
    #             v.reset()
    #             # correct the simulation duration
    #             # if self.duration < v.schedule[-1][0]:
    #             #     self.duration = v.schedule[-1][0]
    #     # run the lines simulation
    #     self.time = 0
    #     while self.time <= self.duration:
    #         for ln in self.lines:
    #             ln.run()
    #         self.time += time_step

    #     # estimate total wait times
    #     # started_wait_time = sum([p.wait_time for p in self.demand if p.service_started])
    #     # finished_wait_time = sum([p.wait_time for p in self.demand if p.service_finished])
    #     # nss = len([p for p in self.demand if p.service_started])
    #     # nsf = len([p for p in self.demand if p.service_finished])
        
    #     # return self.total_wait_time / len(self.demand), started_wait_time / nss, finished_wait_time / nsf
    #     return self.total_wait_time / len(self.demand)

    def simulate(self, duration=8*60, time_step=1):
        """
            Simulation of the transport network
        """
        self.duration = duration
        # demand generation !!!
        # self.gen_demand(duration=self.duration, is_stochastic=True)
        
        # define schedules
        for ln in self.lines:
            ln.define_schedule()
            for v in ln.vehicles:
                # put zero values to the vehicle characteristics
                v.reset()
                
        # run the lines simulation
        self.time = 0
        while self.time <= self.duration:
            for ln in self.lines:
                ln.run()
            self.time += time_step

        # --- FILTER LOGIC ---
        # Only include passengers whose service_finished property is True
        completed_passengers = [psg for psg in self.demand if psg.service_finished]
        
        # Calculate average wait time exclusively for completed trips
        if completed_passengers:
            avg_wait = sum(psg.wait_time for psg in completed_passengers) / len(completed_passengers)
        else:
            avg_wait = 0.0

        # Calculate average travel time (ride time) per line
        line_travel_times = {ln: [] for ln in self.lines}
        
        # We can apply the same filter here so ride times are only logged for completed trips
        for psg in completed_passengers:
            for i, vhcl in enumerate(psg.used_vehicles):
                # Calculate the ride time on this specific vehicle/line segment
                if psg.m_disembarkation[i] >= psg.m_boarding[i]:
                    time_on_line = psg.m_disembarkation[i] - psg.m_boarding[i]
                else: 
                    time_on_line = self.duration - psg.m_boarding[i]
                
                line_travel_times[vhcl.line].append(time_on_line)

        # Aggregate into averages
        avg_line_travel_times = {}
        for ln, times in line_travel_times.items():
            if times:
                avg_line_travel_times[ln] = sum(times) / len(times)
            else:
                avg_line_travel_times[ln] = 0.0

        # --- DIAGNOSTIC LOGGING ---
        # print("\n--- SIMULATION DIAGNOSTICS ---")
        # for ln in self.lines:
        #     for vhcl in ln.vehicles:
        #         print(f"Line {ln.trace_string} Vehicle Occupancy: {vhcl.occupancy}/{vhcl.capacity}")
                
        # for nd in self.stops:
        #     if len(nd.pass_out) > 0:
        #         print(f"Stop {nd.code} has {len(nd.pass_out)} passengers still waiting!")
        # print("------------------------------\n")

        return avg_wait, avg_line_travel_times

    def reset(self):
        # reset resulting parameters of simulations
        for psg in self.demand:
            psg.reset()
        for nd in self.nodes:
            nd.reset()
            for psg in self.demand:
                if psg.origin_node == nd:
                    nd.pass_out.append(psg)
        for ln in self.lines:
            ln.reset()

    def load_from_file(self, file_name):
        f = open(file_name, 'r', encoding='utf-8')
        for data_line in f:
            data = data_line.strip().split('\t')
            track = []
            if len(data) > 3:
                coords = data[3].split(':')
                for idx in range(0, len(coords), 2):
                    track.append((float(coords[idx]), float(coords[idx + 1])))
            # print(f'{int(data[0])}-{int(data[1])}: track {track}')
            self.add_link(int(data[0]), int(data[1]), weight=float(data[2]),
                          directed=True, track=track)
        f.close()

    def load_nodes_from_file(self, file_name):
        self.nodes = []
        f = open(file_name, 'r', encoding='utf-8')
        for data_line in f:
            data = data_line.split('\t')
            next_node = node.Node(code=int(data[0]), name=data[1])
            next_node.latitude = float(data[2])
            next_node.longitude = float(data[3])
            self.nodes.append(next_node)
            self.nodes_dict[next_node.code] = next_node
        f.close()

    def print_characteristics(self):
        """" Print out network parameters """
        print("Links list:")
        for lnk in self.links:
            print(f"{lnk.out_node.code} - {lnk.in_node.code}: {round(lnk.weight, 2)}, ")
        print("Lines list:")
        for ln in self.lines:
            print(ln.trace_string, round(ln.line_length, 2))

