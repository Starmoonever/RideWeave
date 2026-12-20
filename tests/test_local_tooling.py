"""迁移入口与本机配置读取的离线验证；不连接公司数据源。"""
import importlib.util
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless((ROOT / "scripts/check_real_dispatch.py").is_file(), "本机只读脚本未随仓库分发")
class LocalConfigurationTests(unittest.TestCase):
    def test_private_overrides_are_read_without_executing_config(self):
        check = load_script("check_real_dispatch")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            defaults = dict(MYSQL_USER="example", MYSQL_PASSWORD="", MYSQL_DB="bus", REDIS_DB=1,
                            REDIS_PASSWORD="", REDIS_CAR_LOCATION_KEY="carLocation")
            (root / "config.py").write_text(
                "raise RuntimeError('must not execute config')\n" +
                "".join(f"{key} = {value!r}\n" for key, value in defaults.items()))
            (root / "config_local.py").write_text("MYSQL_USER = 'local-user'\nMYSQL_PORT = 13366\n")
            values = check.read_literal_settings(root)
            self.assertEqual("local-user", values["MYSQL_USER"])
            self.assertEqual(13366, values["MYSQL_PORT"])
            self.assertEqual(1, values["REDIS_DB"])

    def test_config_expressions_fail_without_evaluating_them(self):
        check = load_script("check_real_dispatch")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.py").write_text("MYSQL_PASSWORD = read_secret()\n")
            with self.assertRaisesRegex(RuntimeError, "直接赋值"):
                check.read_literal_settings(root)

    def test_errors_do_not_disclose_credentials(self):
        check = load_script("check_real_dispatch")
        self.assertNotIn("secret", check.error_label(RuntimeError("password=secret")))


class DevelopmentEntryTests(unittest.TestCase):
    def test_service_entry_uses_root_interpreter_and_component_directory(self):
        dev = load_script("dev")
        for name, relative, module, port in (
            ("algorithm", "algorithms/current", "uvicorn", "8003"),
            ("simulator", "simulator", "tianjin_sim.server", "8765"),
        ):
            with self.subTest(service=name), patch.object(dev.subprocess, "call", return_value=0) as launch:
                self.assertEqual(0, dev.main([name]))
                args, kwargs = launch.call_args
                self.assertEqual([sys.executable, "-m", module], args[0][:3])
                self.assertEqual(port, args[0][-1])
                self.assertEqual(ROOT / relative, kwargs["cwd"])

    def test_test_process_cannot_inherit_another_algorithm_directory(self):
        dev = load_script("dev")
        with patch.dict("os.environ", {"TIANJIN_ALGORITHM_DIR": "/wrong/checkout", "PYTHONPATH": "/wrong"}):
            env = dev.environment(ROOT / "algorithms/current")
        self.assertNotIn("TIANJIN_ALGORITHM_DIR", env)
        self.assertEqual(str(ROOT / "algorithms/current"), env["PYTHONPATH"])

    def test_missing_test_pattern_returns_failure(self):
        dev = load_script("dev")
        self.assertEqual(1, dev.main(["test", "current", "--pattern", "does_not_exist_*.py"]))

    def test_catalog_keeps_saved_project_ids_and_uses_renamed_directories(self):
        script = """
from pathlib import Path
from tianjin_sim.algorithm_source import source_directory, source_info
assert source_directory('xiaotang2').name == 'current'
assert source_directory('xiaotang').name == 'baseline'
assert source_info(source_directory('xiaotang2'))['display_name'] == '当前算法'
assert source_info(source_directory('xiaotang'))['display_name'] == '对照算法'
assert source_info(source_directory('xiaotang2'))['project'] == 'xiaotang2'
assert source_info(source_directory('xiaotang'))['project'] == 'xiaotang'
"""
        dev = load_script("dev")
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT / "simulator",
                                env=dev.environment(ROOT / "simulator"), capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(0, result.returncode, result.stderr)


if __name__ == "__main__":
    unittest.main()
