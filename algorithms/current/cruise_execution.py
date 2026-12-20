"""Parallel, read-only candidate evaluation with one wall-clock deadline.

CBC runs in separate OS processes (one serial CBC per candidate); Python threads
only construct models and collect results. No DB or route writes belong here.
"""
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import ContextVar
import math
import os
import subprocess
import time

import pulp


candidate_deadline = ContextVar('cruise_candidate_deadline', default=None)


class EvaluationTimeout(pulp.PulpSolverError):
    pass


def solve_pair(baseline, augmented):
    """Reserve at least half the remaining budget for the new-order route."""
    deadline = candidate_deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise EvaluationTimeout('候选车已达到共同截止时间')
    now = time.monotonic()
    token = candidate_deadline.set(None if deadline is None else now + (deadline - now) / 2)
    try:
        before = baseline()
    finally:
        candidate_deadline.reset(token)
    return before, augmented()


def evaluate_candidates(jobs, seconds=10.0):
    """Return (values, errors) keyed by input index; never wait for late results.

    Jobs must use frozen inputs and honor candidate_deadline. Each car's baseline
    and augmented route share this deadline. Deterministic ranking is the caller's
    responsibility; completion order must never select the winner.
    """
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('并行选车总预算必须为正有限秒数')
    if not jobs:
        return {}, {}
    deadline = time.monotonic() + seconds

    def run(job):
        # Leave a small interval for route replay, ranking and CBC cleanup.
        token = candidate_deadline.set(deadline - min(.1, seconds * .05))
        try:
            if time.monotonic() >= deadline:
                raise EvaluationTimeout('并行选车已达到总时限')
            value = job()
            if time.monotonic() > deadline:
                raise EvaluationTimeout('候选车未在总时限内完成评估')
            return value
        finally:
            candidate_deadline.reset(token)

    pool = ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix='cruise-candidate')
    futures = []
    try:
        futures = [pool.submit(run, job) for job in jobs]
        done, _ = wait(futures, timeout=max(0, deadline - time.monotonic()))
        values, errors = {}, {}
        for index, future in enumerate(futures):
            if future not in done:
                future.cancel()
                errors[index] = EvaluationTimeout('候选车未在总时限内完成评估')
                continue
            try:
                values[index] = future.result()
            except Exception as exc:
                errors[index] = exc
        return values, errors
    finally:
        # A context manager would wait for unfinished work and defeat the deadline.
        # The solver below kills/reaps its own CBC; late jobs cannot mutate state.
        pool.shutdown(wait=False, cancel_futures=True)


def evaluate_dispatch_candidates(jobs, empty_distances, seconds):
    """Evaluate busy and idle vehicles together within the same total budget.

    empty_distances maps input indices to (road distance from current position,
    vehicle id), retained in the shared calling interface but not used to exclude
    idle vehicles. The caller selects the minimum cost increase across all results.
    """
    return evaluate_candidates(jobs, seconds)


class DeadlineCBC(pulp.PULP_CBC_CMD):
    """PuLP's MPS/CBC protocol with an OS-enforced wall-clock process limit.

    CBC's internal limit alone can overrun in presolve. Keep a small allowance
    for its normal solution-file write; forcibly stopped runs are never accepted.
    Uses PuLP's writer/parser, without global monkeypatching subprocess or PuLP.
    """
    def __init__(self, deadline):
        super().__init__(msg=False, threads=0, timeMode='elapsed')
        self.deadline = deadline

    def solve_CBC(self, lp, use_mps=True):
        paths = tuple(self.create_tmp_files(lp.name, 'mps', 'sol'))
        mps, sol = paths
        process = None
        try:
            variables, names, constraints, _ = lp.writeMPS(mps, rename=1)
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise EvaluationTimeout('建模已用完求解预算')
            allowance = min(.25, remaining * .15)
            args = [self.path, mps]
            if lp.sense == pulp.LpMaximize:
                args.append('-max')
            args += ['-sec', str(max(.001, remaining - allowance)), '-timeMode', 'elapsed',
                     '-threads', '0', '-solve', '-printingOptions', 'all', '-solution', sol]
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=flags)
            try:
                code = process.wait(timeout=max(.001, self.deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.wait()
                raise EvaluationTimeout('CBC 达到求解时限，已终止并回收进程') from exc
            if code != 0 or not os.path.exists(sol):
                raise pulp.PulpSolverError('CBC 未生成有效结果')
            status, values, dj, pi, slacks, sol_status = self.readsol_MPS(
                sol, lp, variables, names, constraints)
            lp.assignVarsVals(values)
            lp.assignVarsDj(dj)
            lp.assignConsPi(pi)
            lp.assignConsSlack(slacks, activity=True)
            lp.assignStatus(status, sol_status)
            return status
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            self.delete_tmp_files(*paths)
