class Vehicle:
    """
        Vehicle servicing the line
    """

    def __init__(self, capacity=40):
        # line where vehicle operates
        self.line = None
        # schedule (list of tuples <t, node>)
        self.schedule = []
        self._current_pos = -1
        self._last_move = None
        self.servicing = {}
        self.passengers = []
        self.serviced_passengers = []
        # vehicle capacity & diagnostics
        self.capacity = capacity
        self.boarding_denials = 0
        self.max_occupancy = 0

    @property
    def last_move(self):
        return self._last_move

    @last_move.setter
    def last_move(self, value):
        self._last_move = value
        if value is None:
            self._current_pos = -1
        elif (
            0 <= self._current_pos < len(self.schedule)
            and self.schedule[self._current_pos] == value
        ):
            pass
        else:
            try:
                self._current_pos = self.schedule.index(value)
            except ValueError:
                self._current_pos = -1

    @property
    def occupancy(self):
        """
            Returns current occupancy
        """
        return len(self.passengers)

    @property
    def model_time(self):
        """
            Returns current model time
        """
        if self.line is None or self.line.net is None:
            return 0
        return self.line.net.time

    @property
    def current_position(self):
        """
            Returns the current index position in the schedule in O(1) time
        """
        return self._current_pos

    @property
    def moves_number(self):
        """
            Returns the number of moves according to the schedule
        """
        return len(self.schedule)

    @property
    def stops_left(self):
        """
            Returns nodes left until the next end stop;
            used to determine whether a waiting passenger should board the vehicle
        """
        stops = []
        if not self.schedule or self.line is None:
            return stops

        pos = self._current_pos + 1 if self._current_pos >= 0 else 0
        current_stop = self._last_move[1] if self._last_move is not None else None

        # Skip consecutive duplicate schedule entries at the current stop, if any
        while pos < len(self.schedule) and self.schedule[pos][1] is current_stop:
            pos += 1

        end_stops_set = set(self.line.end_stops)
        if pos < len(self.schedule):
            next_stop = self.schedule[pos][1]
            stops.append(next_stop)
            while next_stop not in end_stops_set:
                pos += 1
                if pos < len(self.schedule):
                    next_stop = self.schedule[pos][1]
                    stops.append(next_stop)
                else:
                    break
        return stops

    def set_passengers(self):
        """
            Alight passengers whose current leg destination is the current stop
        """
        if self._last_move is None or not self.passengers:
            return

        current_stop = self._last_move[1]
        now = self.model_time
        remaining_passengers = []

        for psg in self.passengers:
            pos = psg.current_position
            if pos >= 0 and psg.current_destination_node is current_stop:
                psg.m_disembarkation[pos] = now
                current_stop.pass_in.append(psg)
                # If the trip has further transfer legs, queue passenger at this transfer stop
                if pos < len(psg.destination_nodes) - 1:
                    psg.current_destination_node = psg.destination_nodes[pos + 1]
                    current_stop.pass_out.append(psg)
                self.serviced_passengers.append(psg)
            else:
                remaining_passengers.append(psg)

        self.passengers = remaining_passengers

    def get_passengers(self):
        """
            Board eligible waiting passengers in FIFO order up to vehicle capacity
        """
        if self._last_move is None:
            return

        current_stop = self._last_move[1]
        if not current_stop.pass_out:
            return

        stops_left_set = set(self.stops_left)
        if not stops_left_set:
            return

        now = self.model_time
        remaining_waiting = []

        for psg in current_stop.pass_out:
            if not getattr(psg, 'is_reachable', True):
                continue

            pos = psg.current_position
            if pos < 0 or psg.m_boarding[pos] >= 0:
                remaining_waiting.append(psg)
                continue

            ready_to_board = (
                (pos == 0 and psg.m_appearance <= now)
                or (pos > 0 and 0 <= psg.m_disembarkation[pos - 1] <= now)
            )

            if ready_to_board and psg.current_destination_node in stops_left_set:
                if len(self.passengers) < self.capacity:
                    psg.m_boarding[pos] = now
                    psg.used_vehicles.append(self)
                    self.passengers.append(psg)
                else:
                    self.boarding_denials += 1
                    remaining_waiting.append(psg)
            else:
                remaining_waiting.append(psg)

        current_stop.pass_out = remaining_waiting

    def move(self):
        """
            Simulate the vehicle's movement through all scheduled stops due by model_time
        """
        if not self.schedule:
            return

        now = self.model_time
        moved = False

        while self._current_pos + 1 < len(self.schedule):
            next_pos = self._current_pos + 1
            if self.schedule[next_pos][0] <= now:
                is_first_stop = (self._current_pos < 0)
                self._current_pos = next_pos
                self._last_move = self.schedule[next_pos]
                moved = True

                if not is_first_stop:
                    self.set_passengers()
                if self._current_pos < len(self.schedule) - 1:
                    self.get_passengers()

                if len(self.passengers) > self.max_occupancy:
                    self.max_occupancy = len(self.passengers)
                self.servicing[self._last_move] = self.passengers[:]
            else:
                break

        if not moved and self._last_move is None and None not in self.servicing:
            self.servicing[None] = []

    def reset(self):
        self._current_pos = -1
        self._last_move = None
        self.servicing = {}
        self.passengers = []
        self.serviced_passengers = []
        self.boarding_denials = 0
        self.max_occupancy = 0