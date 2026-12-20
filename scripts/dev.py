"""从项目根目录统一启动服务和运行离线测试，不创建订单或执行发布。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
TEST_DIRECTORIES = {
    "current": ROOT / "algorithms/current",
    "baseline": ROOT / "algorithms/baseline",
    "simulator": ROOT / "simulator",
    "tooling": ROOT,
}
OFFLINE_TEST_RUNNER = """
import sys, unittest
from unittest.mock import patch
with patch('pymysql.connect', side_effect=OSError('offline test runner')):
    suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern=sys.argv[2])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
"""


def environment(directory: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(directory)
    env["PYTHONIOENCODING"] = "utf-8"
    # 项目切换依赖独立进程和 catalog；不继承另一算法的外部目录覆盖。
    env.pop("TIANJIN_ALGORITHM_DIR", None)
    return env


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, port in (("algorithm", 8003), ("simulator", 8765)):
        serve = commands.add_parser(name, help="启动当前算法 API" if name == "algorithm" else "启动仿真页面")
        serve.add_argument("--host", default="127.0.0.1")
        serve.add_argument("--port", type=int, default=port)
    test = commands.add_parser("test", help="运行离线测试，每套使用独立 Python 进程")
    test.add_argument("suite", choices=("current", "baseline", "simulator", "all"), nargs="?", default="all")
    test.add_argument("--pattern", default="test_*.py")
    test.add_argument("--timeout", type=float, default=300, help="每套测试的总超时秒数")
    test.add_argument("--file-timeout", type=float, default=60, help="单个测试文件的超时秒数")
    args = parser.parse_args(argv)
    if args.command == "test" and (args.timeout <= 0 or args.file_timeout <= 0):
        parser.error("测试超时必须大于 0")
    if args.command != "test" and not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.command == "test":
        suites = tuple(TEST_DIRECTORIES) if args.suite == "all" else (args.suite,)
        failures = []
        for name in suites:
            directory = TEST_DIRECTORIES[name]
            print(f"\n=== {name}: 离线测试 ===", flush=True)
            test_directory = "tests" if name == "tooling" else "test"
            paths = sorted((directory / test_directory).glob(args.pattern))
            if not paths:
                print(f"{name}: 未发现匹配的测试文件，不能视为通过。", flush=True)
                failures.append(name)
                continue
            deadline = time.monotonic() + args.timeout
            for path in paths:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print(f"{name} 达到总时间预算，剩余测试未运行。", flush=True)
                    failures.append(f"{name}/未运行")
                    break
                command = [sys.executable, "-X", "utf8", "-c", OFFLINE_TEST_RUNNER,
                           test_directory, path.name]
                print(f"--- {path.name} ---", flush=True)
                try:
                    result = subprocess.run(command, cwd=directory, env=environment(directory),
                                            timeout=min(args.file_timeout, remaining))
                    code = result.returncode
                except subprocess.TimeoutExpired:
                    print(f"{name}/{path.name} 超时；继续检查其他文件。", flush=True)
                    code = 124
                if code:
                    failures.append(f"{name}/{path.name}")
        print("\n测试汇总：" + ("全部通过" if not failures else "未通过：" + ", ".join(failures)), flush=True)
        return 1 if failures else 0

    directory = ROOT / ("algorithms/current" if args.command == "algorithm" else "simulator")
    if args.command == "algorithm":
        command = [sys.executable, "-m", "uvicorn", "api_new:app", "--host", args.host, "--port", str(args.port)]
    else:
        command = [sys.executable, "-m", "tianjin_sim.server", "--host", args.host, "--port", str(args.port)]
    address = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    print(f"启动 {args.command}：http://{address}:{args.port}（Ctrl+C 停止）", flush=True)
    return subprocess.call(command, cwd=directory, env=environment(directory))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
