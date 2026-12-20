"""Concurrency, shared wall deadlines and process cleanup, using real CBC too."""
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import pulp
import cruise_execution as execution
from cruise_solver import solve_route, RouteTimeout
from test_cruise_solver import task, order, travel


class ParallelTests(unittest.TestCase):
    def test_baseline_cannot_consume_augmented_routes_budget(self):
        deadline = time.monotonic() + 10
        token = execution.candidate_deadline.set(deadline)
        seen = []
        def stage():
            seen.append(execution.candidate_deadline.get())
            return len(seen)
        try:
            self.assertEqual((1, 2), execution.solve_pair(stage, stage))
            self.assertLessEqual(seen[0], deadline - 4.9)
            self.assertEqual(deadline, seen[1])
        finally:
            execution.candidate_deadline.reset(token)

    def test_every_candidate_starts_together_and_errors_are_isolated(self):
        barrier = threading.Barrier(12)
        deadlines = []
        def job(index):
            deadlines.append(execution.candidate_deadline.get())
            barrier.wait(timeout=2)
            if index == 3:
                raise ValueError('bad vehicle')
            return index
        values, errors = execution.evaluate_candidates([lambda i=i: job(i) for i in range(12)], 3)
        self.assertEqual({i: i for i in range(12) if i != 3}, values)
        self.assertEqual([3], list(errors))
        self.assertEqual(1, len(set(deadlines)))
        self.assertIsNone(execution.candidate_deadline.get())

    def test_deadline_does_not_wait_for_late_job_or_accept_its_result(self):
        release, exited = threading.Event(), threading.Event()
        def late():
            release.wait(2)
            exited.set()
            return 'late'
        started = time.monotonic()
        try:
            values, errors = execution.evaluate_candidates([lambda: 'valid', late], .1)
            self.assertLess(time.monotonic() - started, .6)
            self.assertEqual({0: 'valid'}, values)
            self.assertIsInstance(errors[1], execution.EvaluationTimeout)
        finally:
            release.set()
            self.assertTrue(exited.wait(2))

    def test_real_cbc_parallel_costs_equal_serial_costs(self):
        def solve(position):
            return solve_route([task(1, 'pickup', 1), task(1, 'dropoff', 3)],
                               {'1': order(direct=2)}, [position, 0], 4, travel)
        serial = [solve(i)['objective'] for i in range(5)]
        values, errors = execution.evaluate_candidates([lambda i=i: solve(i) for i in range(5)])
        self.assertFalse(errors)
        self.assertEqual(serial, [values[i]['objective'] for i in range(5)])

    def test_expired_request_does_not_launch_another_solver(self):
        token = execution.candidate_deadline.set(time.monotonic() - 1)
        try:
            with patch.object(execution.subprocess, 'Popen') as spawn:
                with self.assertRaises(RouteTimeout):
                    solve_route([], {}, [0, 0], 4, travel)
                spawn.assert_not_called()
        finally:
            execution.candidate_deadline.reset(token)

    def test_hung_process_is_killed_reaped_and_temp_files_removed(self):
        # A deliberately hung executable proves the OS timeout, independently
        # of CBC's internal timer. Use a Python script in the MPS argument slot.
        with tempfile.TemporaryDirectory() as folder:
            mps, sol = str(Path(folder, 'input.mps')), str(Path(folder, 'output.sol'))
            model = pulp.LpProblem('hung')
            def write(*args, **kwargs):
                Path(mps).write_text('import time\ntime.sleep(60)\n', encoding='utf-8')
                return [], {}, {}, 'objective'
            solver = execution.DeadlineCBC(time.monotonic() + .3)
            solver.path = sys.executable
            processes = []
            original = subprocess.Popen
            def start(*args, **kwargs):
                process = original(*args, **kwargs)
                processes.append(process)
                return process
            with patch.object(model, 'writeMPS', side_effect=write), \
                 patch.object(solver, 'create_tmp_files', return_value=iter((mps, sol))), \
                 patch.object(execution.subprocess, 'Popen', side_effect=start):
                started = time.monotonic()
                with self.assertRaises(execution.EvaluationTimeout):
                    solver.solve_CBC(model)
                self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(1, len(processes))
            self.assertIsNotNone(processes[0].poll())
            self.assertEqual([], list(Path(folder).iterdir()))


if __name__ == '__main__':
    unittest.main()
