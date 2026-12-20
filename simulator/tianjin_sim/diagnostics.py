"""仿真派单诊断：只记录实际筛选的结果，不根据最终状态猜测原因。"""
from collections import Counter


LABELS = {
    'locked': '提前运力锁定', 'cruise_unavailable': '当前不能接巡游单',
    'capacity': '预占容量不足', 'vehicle_wait': '车辆等人超限',
    'screen_rejected': '初筛未通过', 'detour': '旧任务绕行超限',
    'model_unassigned': '模型未选择车辆', 'solver_failure': '求解器未返回可用匹配',
    'ride_limit': '旧客乘车上限内未找到可行路线',
    'cruise_admission_rejected': '巡游本轮未找到合格方案，拒绝新订单',
    'no_express_schedule': '未配置快线排班', 'express_inactive': '不在快线接单时段',
    'express_not_departed': '快线尚未出车或本趟已结束', 'route_mismatch': '快线线路不符',
    'direction_mismatch': '快线方向不符', 'stations_missing': '上下车站不在线路内',
    'station_order': '上下车站序不符', 'pickup_passed': '本趟已过上车站',
    'express_pickup_after_end': '预计到上车站时已过快线接单时段',
    'adapter_rejected': '算法返回未匹配', 'no_vehicles': '未配置车辆',
    'wait_timeout': '未分配等待超时', 'workday_closed': '营业结束仍未分配',
}


def rejection(vehicle_id, code, detail):
    return dict(vehicle_id=vehicle_id, code=code, label=LABELS.get(code, code), detail=detail)


def describe(rows):
    counts = Counter(row['label'] for row in rows)
    return '；'.join(f'{label}（{count}辆）' for label, count in counts.items()) or '未记录具体筛选原因'


def remember(order, rows, at):
    """按车辆+原因聚合历史，保留首次/最近时刻和最近数值，避免重复重试无限放大结果。"""
    order['last_rejection'] = [dict(row) for row in rows]
    order['last_rejected_at'] = at
    history = order.setdefault('rejection_history', [])
    index = {(row['vehicle_id'], row['code']): row for row in history}
    for row in rows:
        key = row['vehicle_id'], row['code']
        if key not in index:
            item = {**row, 'first_at': at, 'last_at': at, 'count': 1}
            history.append(item); index[key] = item
        else:
            item = index[key]
            item.update(detail=row['detail'], last_at=at, count=item['count']+1)


def close_unassigned(order, code, at):
    detail = describe(order['last_rejection']) if order.get('last_rejection') else '本单未进行派单尝试'
    order.update(state='failed', failure_code=code, failed_at=at,
                 reason=LABELS[code]+'；最后一次筛选：'+detail)
