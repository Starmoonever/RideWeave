"""车辆载客上限：原始座位数加站立名额，算法内部 capacity 始终是总人数。"""
import config


def _count(value):
    if isinstance(value, bool):
        raise ValueError('车辆容量必须为非负整数')
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('车辆容量必须为非负整数') from exc
    if number < 0 or str(value).strip() != str(number):
        raise ValueError('车辆容量必须为非负整数')
    return number


def get_vehicle_capacity(vehicle):
    """capacity 为已计算的总容量，不重复加站位；maximum_num 回退也按总上限处理。"""
    if vehicle.get('capacity') is not None:
        return _count(vehicle['capacity'])
    seats = vehicle.get('seat_num', vehicle.get('seatNum'))
    seats = _count(seats) if seats is not None else 0
    if seats > 0:
        standing = vehicle.get('standing_capacity', config.VEHICLE_STANDING_CAPACITY)
        return seats + _count(standing)
    maximum = vehicle.get('maximum_num')
    return _count(maximum) if maximum is not None else 0
