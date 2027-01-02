# `publictransportnet`

`publictransportnet` is a Python class library for simulating technological processes in public transport networks. It provides object-oriented tools for modeling urban transit infrastructure, generating stochastic passenger demand, routing trips across transfer nodes, and optimizing public transport timetables using genetic algorithms (GAs).

## Repository Structure

```
publictransportnet/
├── stochastic/          # Random variable generators and probability distributions for stochastic modeling
├── transfernode/        # Models and simulation tools for passenger transfer nodes and interchange processes
├── transportnet/        # Core public transport network graph, demand simulation, routing, and timetable synchronization
└── run_experiment.py    # Entry-point script for running simulation experiments and case studies

```

## Core Tools & Capabilities

* **Public Transport Network Modeling (`transportnet/`):** Represents transit infrastructure and operations using core entities (`Net`, `Node`, `Link`, `Line`, `Vehicle`, `Passenger`), supporting graph-based route networks, fleet sizing, and vehicle servicing along fixed-headway timetables.

* **Transfer Node Simulation (`transfernode/`):** Models passenger interchange operations at stops served by multiple lines, capturing waiting times and transfer demand across connected routes.

* **Stochastic Demand Generation (`stochastic/`):** Generates random inter-arrival times and demand parameters using configurable probability distributions (e.g., uniform, exponential, normal) to model passenger flows and origin–destination demand.

* **Routing & Timetable Synchronization:** Combines Dijkstra's shortest-path algorithm for trip routing and transfer-node identification with a Genetic Algorithm (`GA`) that encodes line time-shifts as binary chromosomes to minimize mean passenger waiting time.

* **Experiment Runner (`run_experiment.py`):** Automates multi-replication simulation runs and case-study experiments across urban transit networks (including Bochnia, Kraków, Zielona Góra, and Verkhnodniprovsk).

## Simulation & Synchronization Workflow

1. **Schedule Generation:** Calculates vehicle arrival timetables across all lines from the network graph and a vector of line-specific initial time shifts.

2. **Stochastic Demand Modeling:** Generates passenger trips with random arrival times and origin–destination stop assignments.

3. **Route & Transfer Identification:** Computes each passenger's optimal path via Dijkstra's algorithm and identifies transfer nodes when a trip spans multiple lines.

4. **Service Simulation:** Simulates vehicle movements and passenger boarding/alighting according to the generated schedules and vehicle capacities.

5. **Evaluation & Optimization:** Computes individual and mean passenger waiting times across multiple replications, using the resulting metric as the fitness function for GA-based timetable synchronization.

## Publications Using This Repository

1. **Naumov, V., & Samchuk, G. (2017).** *Class library for simulations of passenger transfer nodes as elements of the public transport system.* Procedia Engineering, 187, 77–81. https://doi.org/10.1016/j.proeng.2017.04.352

   Introduces the Python class library for simulating public transport transfer nodes under stochastic parameters and automating simulation experiments.

2. **Naumov, V. (2017).** *Optimizing the number of vehicles for a public bus line on the grounds of computer simulations.* 2017 5th IEEE International Conference on Models and Technologies for Intelligent Transportation Systems (MT-ITS), 176–181. https://doi.org/10.1109/MTITS.2017.8005661

   Applies the simulation library (`Net`, `Node`, `Link`, `Line`, `Vehicle`, `Passenger`, and `Stochastic`) to estimate the optimal fleet size for a public bus line.

3. **Naumov, V. (2018).** *Synchronisation of timetables for public bus lines using genetic algorithms and computer simulations.* In *RelStat 2017*, Lecture Notes in Networks and Systems, 36, 44–53. https://doi.org/10.1007/978-3-319-74454-4_4

   Uses the repository's `GA` class and simulation model to synchronize bus timetables and reduce total passenger waiting time, illustrated on the Bochnia (Poland) bus network.

4. **Naumov, V. (2019).** *Modeling demand for passenger transfers in the bounds of public transport network.* In *CSUM 2018*, Advances in Intelligent Systems and Computing, 879, 156–163. https://doi.org/10.1007/978-3-030-02305-8_19

   Implements a graph-based demand simulation model with the Python class library and demonstrates it on a case study of the Bochnia (Poland) public transport network.

5. **Naumov, V. (2020).** *Genetic-based algorithm of the public transport lines synchronization in a transfer node.* Transportation Research Procedia, 47, 315–322. https://doi.org/10.1016/j.trpro.2020.03.104

   Presents the transfer-node synchronization model and GA-based schedule optimization, applied to the Wiślicka transfer node in Kraków (Poland).

6. **Naumov, V., Taran, I., Melnikova, Yu., & Kapica, D. (2024).** *Minimizing passenger waiting in public transport: A genetic algorithm approach to bus schedule synchronization.* Proceedings of the 28th International Scientific Conference Transport Means, 91–96. https://doi.org/10.5755/e01.2351-7034.2024.P91-96

   Combines simulation and genetic-algorithm time-shift optimization to minimize passenger waiting times across the Verkhnodniprovsk (Ukraine) bus network.

7. **Melnikova, Yu., Naumov, V., Taran, I., & Bovin, D. (2024).** *Synchronization of city public transport timetables at a transfer node using genetic algorithms.* https://doi.org/10.36910/automash.v2i23.1540

   Combines field surveys, transfer-node simulation modeling, and genetic algorithm optimization for the "Autovokzal" transfer node in Verkhnodniprovsk (Ukraine), reducing average passenger transfer waiting time during the morning peak by 3.2%.

8. **Naumov, V., Tazhmuratova, A., Taran, I., Melnikova, Yu., & Kapica, D. (2026).** *Synchronizing public transport schedules with genetic algorithms: Choosing the heuristic parameters.* Communications, 28(4), A126–A136. https://doi.org/10.26552/com.C.2026.051

   Investigates how heuristic GA parameters (population size, crossover probability, mutation probability, and mutations per chromosome) affect schedule synchronization performance and waiting-time metrics.

## Defended PhD Dissertations

1. **Kapica, D. (2025; defended June 15, 2026).** *Synchronization of public transport timetables using genetic algorithms* (*Synchronizacja rozkładów jazdy w systemie transportu publicznego z wykorzystaniem algorytmów genetycznych*). PhD Dissertation (supervisor: V. Naumov), Faculty of Civil Engineering and Transport, Cracow University of Technology (Politechnika Krakowska), Kraków, Poland. https://repozytorium.biblos.pk.edu.pl/resources/51859

   Formulates the timetable synchronization problem mathematically, documents the packages, classes, and methods of the GA simulation implementation, and runs experiments on selected lines of the Zielona Góra (Poland) public transport network (using data from a PTV Visum model) to recommend optimal GA execution parameters.

2. **Melnikova, Yu. (Мельнікова, Ю. І.) (2026).** *Synchronization of public transport timetables using heuristic methods and simulation modeling* (*Синхронізація розкладів руху громадського транспорту із використанням евристичних методів і імітаційного моделювання*). PhD Dissertation, Kharkiv National Automobile and Highway University (KhNAHU), Kharkiv, Ukraine, 178 pp. https://dspace.khadi.kharkov.ua/items/a8206320-a067-49e1-9ab7-5bffa2d020b6

   Develops a simulation-based methodology for synchronizing urban public transport timetables with genetic algorithms under stochastic passenger demand, evaluating the statistical impact of heuristic GA parameters on mean passenger waiting times at transfer nodes and across transit networks.

## Citation

If you use this repository in your research, please cite the foundational library paper (Naumov & Samchuk, 2017) or the relevant application study from the list above.