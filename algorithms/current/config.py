"""
配置文件 - 存放所有系统配置参数
"""

import logging


BASE_URL = ""
HEADERS = {'Content-Type': 'application/json'}
GAODE_URL = "https://restapi.amap.com"
GAODE_API_KEY = ''
GAODE_SECURITY_KEY = ''

# 认证配置
AUTH_URL = ""
API_SERVICE_URL = ""
AUTH_CREDENTIALS = {'userName': '', 'password': ''}

# Redis配置
REDIS_HOST = ''
REDIS_PORT = 6379
REDIS_DB = 1  # 车辆位置数据在DB1
REDIS_PASSWORD = ''
REDIS_CAR_LOCATION_KEY = "carLocation"

# MySQL配置
MYSQL_HOST = ''
MYSQL_PORT = 3306
MYSQL_DB = "bus"
MYSQL_USER = ''
MYSQL_PASSWORD = ''

# 机器专用配置不提交到 Git，在构造其他配置前加载。
from importlib.machinery import SourcelessFileLoader as _SourcelessFileLoader
from pathlib import Path as _Path
_local_config = _Path(__file__).with_name("config_local.py")
_local_bytecode = _local_config.with_suffix(".pyc")
if _Path(__file__).suffix == ".pyc" and _local_bytecode.is_file():
    _loader = _SourcelessFileLoader("config_local", str(_local_bytecode))
    exec(_loader.get_code("config_local"), globals())
elif _local_config.is_file():
    exec(compile(_local_config.read_text(encoding="utf-8-sig"), str(_local_config), "exec"), globals())

DEFAULT_CONFIG = {
    'lambda_p': 0.5,
    'mu': 0.1,
    'gamma': 0.8,
    'M': 1000,
    'C': 28,
    'H3_RES': 9,
    'RETRY': 3,
    'DISTANCE_PENALTY_WEIGHT': 0.2,
    'MAX_HUMAN_WAIT': 8.0,
    'VEHICLE_WAIT_TOLERANCE': 10.0,
    'AMAP_QPS_LIMIT': 5,
    'AMAP_REQUEST_DELAY': 0.2,
    'AMAP_RATE_LIMIT_WAIT': 2.0,
    'AMAP_MAX_BACKOFF': 10.0,
    'ENABLE_DETOUR_CHECK': True,
    'MAX_DETOUR_TIME': 20.0,
    'DETOUR_PENALTY_WEIGHT': 1.0,
    'LOAD_BALANCE_WEIGHT': 0.5,
    'ROUTE_THRESHOLD': 45.0,
    'FRONT_CONE': 85.0,
    'MIN_DIRECTION_SCORE': 0.45,
    'DIRECTION_PENALTY_WEIGHT': 5.0,
}

logger = logging.getLogger(__name__)


def _load_config():
    """一次读取算法配置，避免依赖反向导入本模块的 db_client。"""
    values = DEFAULT_CONFIG.copy()
    try:
        import pymysql

        # 配置初始化独立使用短连接；业务查询仍由 db_client 的连接池负责。
        with pymysql.connect(
            host=MYSQL_HOST,
            port=MYSQL_PORT,
            user=MYSQL_USER,
            password=MYSQL_PASSWORD,
            database=MYSQL_DB,
            charset='utf8mb4',
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=3,
            read_timeout=3,
            write_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                placeholders = ','.join(['%s'] * len(DEFAULT_CONFIG))
                cursor.execute(
                    'SELECT config_key, config_value FROM sys_config '
                    f'WHERE config_key IN ({placeholders})',
                    tuple(DEFAULT_CONFIG),
                )
                rows = cursor.fetchall()

        for row in rows:
            key = row.get('config_key')
            raw_value = row.get('config_value')
            if key not in DEFAULT_CONFIG or raw_value is None:
                continue
            try:
                value_str = str(raw_value).strip()
                default = DEFAULT_CONFIG[key]
                if isinstance(default, bool):
                    if value_str.lower() not in ('true', 'false', '1', '0'):
                        raise ValueError('invalid boolean')
                    value = value_str.lower() in ('true', '1')
                elif isinstance(default, int):
                    value = int(value_str)
                else:
                    value = float(value_str)
                values[key] = value
            except (TypeError, ValueError):
                logger.warning('配置项 %s 格式无效，使用默认值', key)
    except Exception as exc:
        logger.warning('数据库算法配置加载失败（%s），使用默认值', type(exc).__name__)
    return values


# 加载配置
_config = _load_config()

# 导出为模块级变量
lambda_p = _config['lambda_p']
mu = _config['mu']
gamma = _config['gamma']
M = _config['M']
C = _config['C']
H3_RES = _config['H3_RES']
RETRY = _config['RETRY']
DISTANCE_PENALTY_WEIGHT = _config['DISTANCE_PENALTY_WEIGHT']
MAX_HUMAN_WAIT = _config['MAX_HUMAN_WAIT']
VEHICLE_WAIT_TOLERANCE = _config['VEHICLE_WAIT_TOLERANCE']
AMAP_QPS_LIMIT = _config['AMAP_QPS_LIMIT']
AMAP_REQUEST_DELAY = _config['AMAP_REQUEST_DELAY']
AMAP_RATE_LIMIT_WAIT = _config['AMAP_RATE_LIMIT_WAIT']
AMAP_MAX_BACKOFF = _config['AMAP_MAX_BACKOFF']
ENABLE_DETOUR_CHECK = _config['ENABLE_DETOUR_CHECK']
MAX_DETOUR_TIME = _config['MAX_DETOUR_TIME']
DETOUR_PENALTY_WEIGHT = _config['DETOUR_PENALTY_WEIGHT']
LOAD_BALANCE_WEIGHT = _config['LOAD_BALANCE_WEIGHT']
ROUTE_THRESHOLD = _config['ROUTE_THRESHOLD']
FRONT_CONE = _config['FRONT_CONE']
MIN_DIRECTION_SCORE = _config['MIN_DIRECTION_SCORE']
DIRECTION_PENALTY_WEIGHT = _config['DIRECTION_PENALTY_WEIGHT']

# 站桩叫车独立参数（分钟），不改变普通订单/快线的现有参数。
STATION_CALL_MAX_TASK_DELAY = 5.0  # 插入后任一旧站点最多延后 5 分钟
STATION_CALL_STOP_MINUTES = 0.5   # 每次停站的服务时间估计，未知人数不等同于 1 人
STATION_CALL_ETA_TIE_MINUTES = 0.5  # 到站时间相差不超过 30 秒时比较绕行和空座
STATION_CALL_ESTIMATED_SERVICE_MINUTES = 10.0  # 兼容旧请求；新模型不用于评分或未知送达模拟
STATION_CALL_DELAY_WEIGHT = 0.6  # 旧实验参数；新模型按统一目标的综合成本增量选车
STATION_CALL_WAIT_WEIGHT = 0.4   # 旧实验参数；新模型不使用
VEHICLE_STANDING_CAPACITY = 10  # 有明确座位数时追加的可站人数；capacity/maximum_num 总容量不重复增加

# 巡游单订单/单车模型。快线与旧批量实验算法不使用这些参数。
CRUISE_MAX_PASSENGER_WAIT_MINUTES = 20.0
CRUISE_OLD_PASSENGER_WAIT_LIMIT_MINUTES = 15.0  # 兼容旧调用保留；本副本不执行候车硬上限
CRUISE_RIDE_LIMIT_FACTOR = 3.0  # 兼容旧调用保留；本副本不执行乘车硬上限
CRUISE_RIDE_LIMIT_EXTRA_MINUTES = 10.0  # 兼容旧调用保留；本副本不执行乘车硬上限
CRUISE_STOP_MINUTES = 0.5
CRUISE_CONFIRMATION_MINUTES = 1.0  # 司机现场确认预留时间，独立于未知终点服务估计
CRUISE_SOLVER_TIME_LIMIT_SECONDS = 4.0  # 单车启发式搜索预算（秒）
CRUISE_DISPATCH_TIME_LIMIT_SECONDS = 5 # 所有候选车并行评估的共同墙钟预算；不含数据准备
CRUISE_OCCUPANCY_THRESHOLD = 30  # 运营软阈值；实际核载 maximum_num 单独作为硬上限
CRUISE_PASSENGER_WAIT_WEIGHT = 20.0
CRUISE_BASE_WAIT_WEIGHT = 1.0  # 正常候车也按人分钟计费
CRUISE_BASE_RIDE_WEIGHT = 1.0  # 与候车等权，避免把等待转移到站外
CRUISE_RIDE_TOLERANCE_MINUTES = 3.0
CRUISE_RIDE_TOLERANCE_FACTOR = 1.5  # 免罚至 max(直达+3分钟, 1.5倍直达)
CRUISE_RIDE_DOUBLE_EXTRA_MINUTES = 5.0  # 重罚从 max(直达+5分钟, 2倍直达) 开始
CRUISE_RIDE_PENALTY_MODE = 'quadratic'  # quadratic二次罚分；linear用于旧规则对照
CRUISE_RIDE_NORMALIZATION_MINUTES = 5.0  # 二次罚分分母至少5分钟，保护短途
CRUISE_RIDE_WEIGHT = 1.0  # 二次罚分权重；旧linear对照使用2
CRUISE_RIDE_DOUBLE_WEIGHT = 100.0  # 仅linear模式计费，quadratic保留严重绕行诊断
CRUISE_OVERLOAD_WEIGHT = 10.0

CRUISE_HEURISTIC_RANDOM_STARTS = 8
CRUISE_HEURISTIC_GREEDY_WIDTH = 3
CRUISE_HEURISTIC_RANDOM_SEED = 0
