"""Validated, per-run algorithm controls, separate from the reusable scenario."""
import ast
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ParameterModel(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class LegacyParameters(ParameterModel):
    direction_weight: float = Field(5, ge=0, le=10000, title='方向惩罚权重')
    load_weight: float = Field(.5, ge=0, le=10000, title='负载惩罚权重')
    vehicle_wait: float = Field(10, ge=0, le=180, title='巡游公交候客上限 / 分钟')
    enable_detour_check: bool = Field(True, title='启用旧客绕行检查')
    detour_limit: float = Field(20, ge=0, le=180, title='旧客新增绕行上限 / 分钟')


class CruiseParameters(ParameterModel):
    wait_limit: float = Field(20, ge=0, le=180, title='乘客候车软阈值 / 分钟')
    occupancy_threshold: int = Field(30, ge=0, le=60, title='运营载客软阈值 / 人')
    wait_weight: float = Field(20, ge=0, le=100000, title='乘客候车超限权重')
    base_wait_weight: float = Field(1, ge=0, le=100000, title='正常候车基础权重')
    base_ride_weight: float = Field(1, ge=0, le=100000, title='正常乘车基础权重')
    ride_tolerance_minutes: float = Field(3, ge=0, le=180, title='合乘容忍附加分钟')
    ride_tolerance_factor: float = Field(1.5, ge=1, le=2, title='合乘容忍直达倍数')
    ride_double_extra_minutes: float = Field(5, ge=0, le=180, title='乘车重罚附加分钟')
    ride_penalty_mode: Literal['quadratic', 'linear'] = Field('quadratic', title='绕行罚分曲线（quadratic二次 / linear旧线性）')
    ride_normalization_minutes: float = Field(5, gt=0, le=180, title='二次绕行归一化下限 / 分钟')
    ride_weight: float = Field(1, ge=0, le=100000, title='绕行罚分权重（旧线性对照设2）')
    ride_double_weight: float = Field(100, ge=0, le=100000, title='严重绕行额外权重（仅linear模式）')
    overload_weight: float = Field(10, ge=0, le=100000, title='运营人数超限权重')
    dispatch_time_limit: float = Field(5, ge=.05, title='所有候选车评估总预算 / 秒')
    time_limit: float = Field(4, ge=.01, title='单车启发式搜索预算 / 秒')
    random_starts: int = Field(8, ge=0, le=1000, title='随机化构造次数')
    greedy_width: int = Field(3, ge=1, le=100, title='贪心候选范围 / 最近任务数')
    random_seed: int = Field(0, ge=0, le=2147483647, title='算法随机种子')

    @model_validator(mode='after')
    def validate_ride_tolerance(self):
        if self.ride_double_extra_minutes < self.ride_tolerance_minutes:
            raise ValueError('乘车重罚附加分钟不能小于合乘容忍附加分钟')
        return self


CRUISE_CONFIG = dict(wait_limit='CRUISE_MAX_PASSENGER_WAIT_MINUTES',
                     occupancy_threshold='CRUISE_OCCUPANCY_THRESHOLD',
                     wait_weight='CRUISE_PASSENGER_WAIT_WEIGHT',
                     base_wait_weight='CRUISE_BASE_WAIT_WEIGHT', base_ride_weight='CRUISE_BASE_RIDE_WEIGHT',
                     ride_tolerance_minutes='CRUISE_RIDE_TOLERANCE_MINUTES',
                     ride_tolerance_factor='CRUISE_RIDE_TOLERANCE_FACTOR',
                     ride_double_extra_minutes='CRUISE_RIDE_DOUBLE_EXTRA_MINUTES',
                     ride_penalty_mode='CRUISE_RIDE_PENALTY_MODE',
                     ride_normalization_minutes='CRUISE_RIDE_NORMALIZATION_MINUTES',
                     ride_weight='CRUISE_RIDE_WEIGHT', ride_double_weight='CRUISE_RIDE_DOUBLE_WEIGHT', overload_weight='CRUISE_OVERLOAD_WEIGHT',
                     time_limit='CRUISE_SOLVER_TIME_LIMIT_SECONDS',
                     dispatch_time_limit='CRUISE_DISPATCH_TIME_LIMIT_SECONDS',
                     random_starts='CRUISE_HEURISTIC_RANDOM_STARTS',
                     greedy_width='CRUISE_HEURISTIC_GREEDY_WIDTH',
                     random_seed='CRUISE_HEURISTIC_RANDOM_SEED')


def parameter_model(engine):
    if engine == 'cruise_solver':
        return CruiseParameters
    if engine == 'optimizer':
        return LegacyParameters
    raise ValueError('不支持的算法参数类型')


def parameter_defaults(engine, root=None, settings=None, config=None):
    values = parameter_model(engine)().model_dump()
    if engine == 'optimizer':
        # Keep imported historical scenarios' original experiment parameters.
        values.update({key: settings[key] for key in values if settings and key in settings})
    elif config is not None:
        values.update({key: getattr(config, name) for key, name in CRUISE_CONFIG.items()})
    elif root is not None:
        # Inspect only literal CRUISE constants; never execute project configuration
        # in the web server (configuration imports may attempt database access).
        tree = ast.parse((Path(root) / 'config.py').read_text(encoding='utf-8-sig'))
        constants = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in CRUISE_CONFIG.values():
                        constants[target.id] = ast.literal_eval(node.value)
        values.update({key: constants[name] for key, name in CRUISE_CONFIG.items() if name in constants})
    return parameter_model(engine).model_validate(values).model_dump()


def resolve_parameters(engine, overrides=None, **kwargs):
    values = parameter_defaults(engine, **kwargs)
    if overrides is not None:
        values.update(overrides)
    return parameter_model(engine).model_validate(values).model_dump()


def parameter_spec(engine, root=None):
    return dict(defaults=parameter_defaults(engine, root=root),
                fields=parameter_model(engine).model_json_schema()['properties'])
