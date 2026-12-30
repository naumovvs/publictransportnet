class Passenger:
    """
        Passenger traveling in the network
    """

    def __init__(self, net=None):
        self.net = net
        # event moments (-1 denotes an event that has not yet occurred)
        self.m_appearance = 0.0
        self.m_boarding = []
        self.m_disembarkation = []
        # travel features
        self.origin_node = None
        self.destination_nodes = []
        self.current_destination_node = None
        self.used_vehicles = []
        # reachability flag set during demand generation / routing
        self.is_reachable = True

    @property
    def _sim_duration(self):
        return self.net.duration if self.net is not None else self.m_appearance

    @property
    def transits_number(self):
        return max(0, len(self.destination_nodes) - 1)

    @property
    def travel_to_be_finished(self):
        if not self.destination_nodes:
            return True
        return self.current_destination_node is self.destination_nodes[-1]

    @property
    def current_position(self):
        for idx, nd in enumerate(self.destination_nodes):
            if nd is self.current_destination_node:
                return idx
        return -1

    @property
    def is_stranded(self):
        return not self.is_reachable

    @property
    def service_started(self):
        return bool(self.m_boarding) and self.m_boarding[0] >= 0

    @property
    def service_finished(self):
        if not self.is_reachable or not self.m_boarding or not self.m_disembarkation:
            return False
        return (
            self.m_boarding[-1] >= 0
            and self.m_disembarkation[-1] >= self.m_boarding[-1]
        )

    @property
    def travel_time(self):
        """
            Returns the total travel time since appearance at the origin node
        """
        if self.service_finished:
            return max(0.0, self.m_disembarkation[-1] - self.m_appearance)
        return max(0.0, self._sim_duration - self.m_appearance)

    @property
    def ride_time(self):
        """
            Returns the total in-vehicle time across all boarded legs
        """
        if not self.m_boarding:
            return 0.0

        rt = 0.0
        for i in range(len(self.m_boarding)):
            if self.m_boarding[i] < 0:
                break
            if self.m_disembarkation[i] >= 0:
                rt += max(0.0, self.m_disembarkation[i] - self.m_boarding[i])
            else:
                # Still on board vehicle i at simulation termination
                rt += max(0.0, self._sim_duration - self.m_boarding[i])
                break
        return rt

    @property
    def origin_wait_time(self):
        """
            Returns the initial waiting time at the origin stop
        """
        if not self.m_boarding or self.m_boarding[0] < 0:
            return max(0.0, self._sim_duration - self.m_appearance)
        return max(0.0, self.m_boarding[0] - self.m_appearance)

    @property
    def transfer_wait_time(self):
        """
            Returns the cumulative waiting time at intermediate transfer stops
        """
        if not self.m_boarding or self.m_boarding[0] < 0:
            return 0.0

        twt = 0.0
        for i in range(self.transits_number):
            if self.m_disembarkation[i] < 0:
                # Still on board leg i; has not reached transfer stop i
                break
            if self.m_boarding[i + 1] >= 0:
                twt += max(0.0, self.m_boarding[i + 1] - self.m_disembarkation[i])
            else:
                # Waiting at transfer stop i at simulation termination
                twt += max(0.0, self._sim_duration - self.m_disembarkation[i])
                break
        return twt

    @property
    def wait_time(self):
        """
            Returns the total wait time (origin wait + all transfer waits)
        """
        return self.origin_wait_time + self.transfer_wait_time

    def reset(self):
        legs = len(self.destination_nodes)
        self.m_boarding = [-1 for _ in range(legs)]
        self.m_disembarkation = [-1 for _ in range(legs)]
        self.current_destination_node = self.destination_nodes[0] if legs > 0 else None
        self.used_vehicles = []