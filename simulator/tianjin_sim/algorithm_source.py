"""Select one algorithm checkout per simulation worker; never mix checkouts."""
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path

CONFIG = Path(__file__).with_name('algorithm_source.json')
SETTINGS = json.loads(CONFIG.read_text(encoding='utf-8'))
PROJECTS = {name: (CONFIG.parent / directory).expanduser().resolve()
            for name, directory in SETTINGS['projects'].items()}

MODULES = ('config', 'amap_client', 'distance_calculator', 'detour_calculator',
           'Detour_detection', 'optimizer')


def source_directory(project=None):
    if project is not None:
        if project not in PROJECTS:
            raise ValueError('请选择当前算法或对照算法（兼容标识：xiaotang2 / xiaotang）')
        return validate_directory(PROJECTS[project])
    configured = os.environ.get('TIANJIN_ALGORITHM_DIR')
    return validate_directory(Path(configured) if configured else PROJECTS[SETTINGS['default_project']])



def validate_directory(root):
    root = Path(root).expanduser().resolve()
    missing = [name + '.py' for name in MODULES if not (root / (name + '.py')).is_file()]
    if missing:
        raise ValueError(f'算法目录不可用：{root}；缺少 {", ".join(missing)}')
    return root


def source_info(root=None):
    root = Path(root).resolve() if root is not None else source_directory()
    revision = branch = None
    git = next((parent / '.git' for parent in (root, *root.parents) if (parent / '.git').is_dir()), root / '.git')
    if git.is_dir() and (git / 'HEAD').exists():
        head = (git / 'HEAD').read_text(encoding='utf-8').strip()
        if head.startswith('ref: '):
            ref = head[5:]
            branch = ref.removeprefix('refs/heads/')
            if (git / ref).is_file():
                revision = (git / ref).read_text(encoding='utf-8').strip()
            elif (git / 'packed-refs').exists():
                for line in (git / 'packed-refs').read_text(encoding='utf-8').splitlines():
                    if line.endswith(' ' + ref):
                        revision = line.split()[0]
        else:
            revision = head
    modules = (*MODULES, 'cruise_solver', 'cruise_execution') if (root / 'cruise_solver.py').exists() else MODULES
    project = next((name for name, path in PROJECTS.items() if path.resolve() == root), None)
    return {'directory': str(root), 'branch': branch, 'commit': revision, 'project': project,
            'engine': 'cruise_solver' if 'cruise_solver' in modules else 'optimizer',
            'method': 'heuristic' if 'cruise_solver' in modules else 'legacy',
            'display_name': {'xiaotang2': '当前算法', 'xiaotang': '对照算法'}.get(project, project),
            'files': {name + '.py': hashlib.sha256((root / (name + '.py')).read_bytes()).hexdigest()[:16]
                      for name in modules}}


def load_algorithm():
    root = source_directory()
    # This runs in the isolated worker after outbound connections are disabled.
    for name in MODULES:
        loaded = sys.modules.get(name)
        if loaded is not None and Path(loaded.__file__).resolve().parent != root:
            raise RuntimeError(f'{name} 已从其他目录加载，请使用新的仿真进程')
    sys.path.insert(0, str(root))
    importlib.invalidate_caches()
    optimizer = importlib.import_module('optimizer')
    for name in MODULES:
        module = importlib.import_module(name)
        if Path(module.__file__).resolve().parent != root:
            raise RuntimeError(f'算法依赖 {name} 未从指定目录加载')
    for name in ('screen_V_prime', 'optimize_batch', 'order_route_events'):
        if not callable(getattr(optimizer, name, None)):
            raise ValueError(f'目标算法缺少仿真接口 {name}')
    return optimizer, sys.modules['detour_calculator'], source_info(root)


def project_catalog():
    from .parameters import parameter_spec
    projects = []
    for name in PROJECTS:
        try:
            info = source_info(source_directory(name))
            projects.append(dict(info, available=True, parameters=parameter_spec(info["engine"], info["directory"])))
        except (ValueError, OSError, KeyError) as exc:
            projects.append(dict(project=name, available=False, error=str(exc)))
    try:
        selected = source_info().get('project')
    except (ValueError, OSError, KeyError):
        selected = None
    return dict(projects=projects, selected_project=selected or 'xiaotang2')


def load_cruise_algorithm():
    root = source_directory()
    for name in ('config', 'cruise_solver', 'cruise_execution'):
        loaded = sys.modules.get(name)
        if loaded is not None and Path(loaded.__file__).resolve().parent != root:
            raise RuntimeError(f'{name} 已从其他目录加载，请使用新的仿真进程')
    sys.path.insert(0, str(root))
    importlib.invalidate_caches()
    config = importlib.import_module('config')
    solver = importlib.import_module('cruise_solver')
    for module in (config, solver):
        if Path(module.__file__).resolve().parent != root:
            raise RuntimeError('巡游求解器与配置来源不一致')
    return solver, config, source_info(root)
