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
from pathlib import Path as _Path
_local_config = _Path(__file__).with_name("config_local.py")
if _local_config.is_file():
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
STATION_CALL_ESTIMATED_SERVICE_MINUTES = 10.0  # 新选车接口：仅用于评分的未知送达用时
STATION_CALL_DELAY_WEIGHT = 0.6  # 最大旧乘客新增延误的权重
STATION_CALL_WAIT_WEIGHT = 0.4   # 站杆乘客等待时间的权重；两权重之和须为 1
VEHICLE_STANDING_CAPACITY = 10  # 有明确座位数时追加的可站人数；capacity/maximum_num 总容量不重复增加
