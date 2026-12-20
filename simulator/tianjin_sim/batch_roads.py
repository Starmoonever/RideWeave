"""Batch-only shortest path cache, indexed by destination (usually one of 34 stops)."""
import heapq

from .scenario import RoadGraph


class TargetRoadGraph(RoadGraph):
    def __init__(self, raw):
        super().__init__(raw)
        self.reverse = {node: [] for node in self.nodes}
        for origin, edges in self.adj.items():
            for destination, cost in edges:
                self.reverse[destination].append((origin, cost))
        self.targets = {}

    def distances_to(self, end):
        if end not in self.targets:
            distances = {end: 0.}
            successors = {}
            queue = [(0., end)]
            while queue:
                distance, node = heapq.heappop(queue)
                if distance != distances[node]:
                    continue
                for origin, cost in self.reverse[node]:
                    new = distance + cost
                    if new < distances.get(origin, float('inf')):
                        distances[origin] = new
                        successors[origin] = node
                        heapq.heappush(queue, (new, origin))
            self.targets[end] = distances, successors
        return self.targets[end]

    def distance(self, start, end):
        distances, _ = self.distances_to(end)
        if start not in distances:
            raise ValueError('站点之间没有可行道路')
        return distances[start]

    def shortest(self, start, end):
        distances, successors = self.distances_to(end)
        if start not in distances:
            raise ValueError('站点之间没有可行道路')
        path = [start]
        while path[-1] != end:
            path.append(successors[path[-1]])
        return distances[start], path
