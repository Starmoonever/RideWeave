"""Public rejection details; never expose raw infrastructure exceptions."""
class DataIssue(ValueError):
    def __init__(self, message, details):
        super().__init__(message)
        self.details = details


def rejection(car_id, reason, code='DATA_ERROR', carry_id=None, details=None):
    return dict(carId=car_id, carryId=carry_id, reasonCode=code,
                reason=reason, details=details or [])


def from_error(car_id, exc, carry_id=None):
    details = getattr(exc, 'details', [])
    code = ('DATA_ERROR' if isinstance(exc, DataIssue) else
            'TIME_LIMIT_VIOLATION' if details else
            'SEARCH_TIMEOUT' if 'Timeout' in type(exc).__name__ else
            'DATA_ERROR' if type(exc) in (ValueError, KeyError, TypeError, IndexError) else 'ROUTE_UNAVAILABLE')
    reason = str(exc) if isinstance(exc, ValueError) or code == 'SEARCH_TIMEOUT' else '车辆数据或路线计算异常，请检查服务日志'
    return rejection(car_id, reason, code, carry_id, details)
