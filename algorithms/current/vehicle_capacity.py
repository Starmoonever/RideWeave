"""区分巡游明确核载硬上限与旧模块的座位加站位容量推算。"""
import config


def get_cruise_hard_capacity(vehicle):
    """Only an explicit physical maximum is hard; inferred seats + standing is not.

    maximum_num is the database maximum-rated passenger count. Missing/zero means
    unspecified; the cruise model then uses only its configured soft threshold.
    """
    value = vehicle.get('hard_capacity', vehicle.get('maximum_num'))
    if value is None:
        return None
    number = _count(value)
    return number if number > 0 else None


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
