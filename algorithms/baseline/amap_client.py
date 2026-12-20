"""
高德地图API客户端
"""
import requests
import json
import hashlib
import time
import threading
import numpy as np
from typing import List, Dict, Optional
from config import BASE_URL, HEADERS, RETRY, AMAP_REQUEST_DELAY, AMAP_RATE_LIMIT_WAIT, AMAP_MAX_BACKOFF, GAODE_URL, GAODE_API_KEY, GAODE_SECURITY_KEY, AUTH_URL, API_SERVICE_URL, AUTH_CREDENTIALS


class RateLimiter:
    """简单的速率限制器"""
    def __init__(self, min_interval=AMAP_REQUEST_DELAY):
        self.min_interval = min_interval
        self.last_call = 0
        self.lock = threading.Lock()
    
    def wait(self):
        """等待直到可以发起下一次请求"""
        with self.lock:
            now = time.time()
            elapsed = now - self.last_call
            if elapsed < self.min_interval:
                sleep_time = self.min_interval - elapsed
                time.sleep(sleep_time)
            self.last_call = time.time()


def add_amap_signature(params: Dict) -> Dict:
    """为开启数字签名的高德Web服务请求生成sig。"""
    signed_params = dict(params)
    if GAODE_SECURITY_KEY:
        param_string = "&".join(
            f"{key}={signed_params[key]}"
            for key in sorted(signed_params)
        )
        signed_params["sig"] = hashlib.md5(
            f"{param_string}{GAODE_SECURITY_KEY}".encode("utf-8")
        ).hexdigest()
    return signed_params


# 全局速率限制器实例
_amap_rate_limiter = RateLimiter(AMAP_REQUEST_DELAY)

# 全局token存储
_auth_token = None


def get_auth_token(force_refresh=False):
    """获取认证token"""
    global _auth_token
    
    if _auth_token and not force_refresh:
        return _auth_token
    
    _auth_token = None
    if not AUTH_URL:
        return None
    try:
        response = requests.post(
            AUTH_URL,
            json=AUTH_CREDENTIALS,
            headers=HEADERS,
            timeout=10
        )
        response.raise_for_status()
        result = response.json()
        
        if result.get('code') == 0 and 'data' in result:
            _auth_token = result['data'].get('token')
            print(f"✓ 成功获取认证token")
            return _auth_token
    except (requests.RequestException, ValueError, AttributeError) as exc:
        print(f"获取认证令牌失败: {type(exc).__name__}")
    return None


def api_post(endpoint: str, data: Dict, retries=RETRY, use_auth=False):
    """调用API接口，带重试机制和可选的认证支持"""
    if not (API_SERVICE_URL if use_auth else BASE_URL):
        return None
    for attempt in range(retries):
        try:
            # 判断是否使用新的API服务
            if use_auth:
                # 使用新的API服务URL和认证
                token = get_auth_token()
                if not token:
                    print(f"⚠ 无法获取认证token，跳过 {endpoint}")
                    return None
                
                # 直接使用endpoint，不做任何替换
                url = f"{API_SERVICE_URL}/{endpoint}"
                headers = HEADERS.copy()
                headers['Authorization'] = f"Bearer {token}"
            else:
                # 使用旧的BASE_URL（不需要认证）
                url = f"{BASE_URL}/{endpoint}"
                headers = HEADERS
            
            response = requests.post(url, data=json.dumps(data), headers=headers, timeout=10)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout:
            print(f"⚠ API {endpoint} 尝试{attempt+1}超时")
        except requests.exceptions.ConnectionError:
            print(f"⚠ API {endpoint} 尝试{attempt+1}连接失败")
        except requests.exceptions.HTTPError as e:
            # 如果是401错误，尝试刷新token
            if e.response.status_code == 401 and use_auth and attempt < retries - 1:
                print(f"⚠ 认证失效，尝试刷新token...")
                if not get_auth_token(force_refresh=True):
                    return None
                continue
            print(f"⚠ API {endpoint} 尝试{attempt+1} HTTP错误: {e}")
        except Exception as e:
            print(f"⚠ API {endpoint} 尝试{attempt+1}失败: {type(e).__name__}: {e}")
        
        if attempt == retries - 1:
            print(f"✗ API {endpoint} 所有尝试失败，使用fallback")
    
    return None


def amap_driving_route(origin: List[float], destination: List[float], 
                       waypoints: List[List[float]] = None, strategy: int = 0):
    """
    直接调用高德地图官方API获取驾车路径规划信息
    带速率限制和指数退避重试机制
    
    Args:
        origin: 起点坐标 [lon, lat]
        destination: 终点坐标 [lon, lat]
        waypoints: 途经点列表
        strategy: 路径策略 (0-速度优先, 1-费用优先, 2-距离优先等)
    
    Returns:
        包含路线信息的字典，失败返回None
    """
    # 直接调用高德官方API
    url = f"{GAODE_URL}/v3/direction/driving"
    
    # 格式化坐标为高德API要求的格式: "lon,lat"
    origin_str = f"{origin[0]},{origin[1]}"
    destination_str = f"{destination[0]},{destination[1]}"
    
    params = {
        "key": GAODE_API_KEY,
        "origin": origin_str,
        "destination": destination_str,
        "strategy": strategy,
        "extensions": "base"  # base返回基本信息, all返回详细信息
    }
    
    # 如果有途经点
    if waypoints and len(waypoints) > 0:
        waypoints_str = ";".join([f"{wp[0]},{wp[1]}" for wp in waypoints])
        params["waypoints"] = waypoints_str

    params = add_amap_signature(params)

    max_retries = 3
    backoff_time = AMAP_RATE_LIMIT_WAIT
    
    for attempt in range(max_retries):
        try:
            # 使用速率限制器
            _amap_rate_limiter.wait()
            
            response = requests.get(url, params=params, timeout=30)
            response.raise_for_status()
            result = response.json()
            
            # 检查是否是限流错误
            if result.get('infocode') == '10021' or result.get('info') == 'CUQPS_HAS_EXCEEDED_THE_LIMIT':
                if attempt < max_retries - 1:
                    wait_time = min(backoff_time * (2 ** attempt), AMAP_MAX_BACKOFF)
                    print(f"⚠ 高德API限流(10021),等待{wait_time:.1f}秒后重试(尝试{attempt+1}/{max_retries})")
                    time.sleep(wait_time)
                    continue
                else:
                    print(f"⚠ 高德地图API限流错误(已达最大重试次数): {result}")
                    return None
            
            # 检查API返回状态
            if result.get('status') == '1' and result.get('route'):
                route = result['route']
                return route
            else:
                print(f"⚠ 高德地图API错误: status={result.get('status')}, info={result.get('info')}, infocode={result.get('infocode')}")
                return None

        except requests.exceptions.Timeout:
            if attempt < max_retries - 1:
                print(f"⚠ 高德API超时,重试{attempt+1}/{max_retries}")
                time.sleep(1)
                continue
            else:
                print(f"✗ 高德地图API调用超时(已达最大重试次数)")
                return None
        except Exception as e:
            print(f"✗ 高德地图API调用失败: {type(e).__name__}: {e}")
            return None
    
    return None


def amap_distance_matrix(origins: List[List[float]], destinations: List[List[float]]):
    """Batch driving distance lookup using Amap's multi-origin API.

    Amap v3/distance accepts multiple origins but only one destination, so
    each destination is requested once. Partial results are returned when a
    destination request fails.
    """
    if not origins or not destinations:
        return {}

    url = f"{GAODE_URL}/v3/distance"
    origins_str = "|".join(f"{o[0]},{o[1]}" for o in origins)
    distance_matrix = {}

    for dest_idx, destination in enumerate(destinations):
        destination_str = f"{destination[0]},{destination[1]}"
        params = add_amap_signature({
            "key": GAODE_API_KEY,
            "origins": origins_str,
            "destination": destination_str,
            "type": 1,
        })

        try:
            _amap_rate_limiter.wait()
            response = requests.get(url, params=params, timeout=10)
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            print(
                "Amap distance matrix request failed: "
                f"destination={destination_str}, error={exc}"
            )
            continue

        if result.get("status") != "1" or not result.get("results"):
            print(
                "Amap distance matrix API error: "
                f"destination={destination_str}, result={result}"
            )
            continue

        for index, item in enumerate(result["results"]):
            origin_idx = int(item.get("origin_id", index + 1)) - 1
            if item.get("info") not in (None, "", "OK"):
                continue
            distance_matrix[(origin_idx, dest_idx)] = {
                "distance": float(item.get("distance") or 0),
                "duration": float(item.get("duration") or 0),
            }

    print(
        f"Amap distance matrix complete: {len(origins)} origins x "
        f"{len(destinations)} destinations, {len(distance_matrix)} results"
    )
    return distance_matrix

def find_nearest_station(position: List[float], station_type: str = "pickup"):
    """
    根据用户位置找到最近的公交站点（使用高德API计算真实步行时间）
    
    Args:
        position: 用户位置 [lon, lat]
        station_type: "pickup" 或 "dropoff"
        
    Returns:
        dict: 包含站点信息 {'name': str, 'coordinates': [lon, lat], 'distance': float, 'walking_time': float}
    """
    try:
        # 使用新的站点列表API
        station_resp = api_post("api-service/station/list/page", {"current": 1, "size": 50}, use_auth=True)

        if station_resp and station_resp.get('code') == 0:
            data = station_resp.get('data', {})
            records = data.get('records', [])
            
            if records:
                # 计算每个站点到用户位置的距离
                stations_with_distance = []
                for record in records:
                    location_str = record.get('location', '')
                    if location_str:
                        try:
                            lon, lat = map(float, location_str.split(','))
                            station_pos = [lon, lat]
                            # 计算欧氏距离
                            distance = np.linalg.norm(np.array(position) - np.array(station_pos))
                            stations_with_distance.append({
                                'record': record,
                                'position': station_pos,
                                'distance': distance
                            })
                        except Exception:
                            continue
                
                if stations_with_distance:
                    # 找到最近的站点
                    nearest = min(stations_with_distance, key=lambda s: s['distance'])
                    station_pos = nearest['position']
                    distance = nearest['distance']  # km
                    
                    # 使用高德API计算步行时间
                    route_data = amap_driving_route(
                        origin=position, 
                        destination=station_pos,
                        strategy=0
                    )
                    
                    if route_data and 'paths' in route_data and len(route_data['paths']) > 0:
                        path = route_data['paths'][0]
                        if 'duration' in path:
                            driving_minutes = float(path['duration']) / 60.0
                            walking_time = driving_minutes * 6
                        else:
                            walking_time = distance * 12
                    else:
                        walking_time = distance * 12

                    return {
                        'id': nearest['record'].get('id'),
                        'name': nearest['record'].get('name', f'站点({station_pos[0]:.4f}, {station_pos[1]:.4f})'),
                        'coordinates': station_pos,
                        'distance': distance,
                        'walking_time': walking_time
                    }
    except Exception as e:
        print(f"查询{station_type}站点失败: {e}")

    return {
        'name': f'用户位置({position[0]:.4f}, {position[1]:.4f})',
        'coordinates': position,
        'distance': 0,
        'walking_time': 0
    }
