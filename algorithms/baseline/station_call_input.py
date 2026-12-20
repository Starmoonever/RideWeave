"""站杆接口请求：选车只传订单 ID，补全只传订单字段。"""
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from express_dispatch import parse_position


class StationCallSelectionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: int = Field(gt=0, description='已保存的 bus_order.id')

    @field_validator('id', mode='before')
    @classmethod
    def validate_station_id(cls, value):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
            raise ValueError('编号、人数和枚举必须为整数')
        return int(value)


class StationCallInput(StationCallSelectionInput):
    """实际补全字段以 Body 为准；原车辆与既有任务从数据库、Redis读取。"""
    order_type: int = Field(ge=1, le=2)
    order_channel: int = Field(default=3, ge=3, le=3)
    boarding_station_id: int = Field(gt=0)
    get_off_station_id: int = Field(gt=0)
    passengers_number: int = Field(gt=0)
    destination: str
    fence_id: int = Field(gt=0)
    car_id: int = Field(gt=0)
    carry_id: Optional[int] = Field(default=None, gt=0)
    dispatch_id: Optional[int] = Field(default=None, gt=0)
    order_status: int = Field(ge=0, le=3)
    status: int = Field(default=0, ge=0, le=0)

    @field_validator('order_type', 'order_channel', 'boarding_station_id', 'get_off_station_id',
                     'passengers_number', 'fence_id', 'car_id', 'carry_id', 'dispatch_id',
                     'order_status', 'status', mode='before')
    @classmethod
    def validate_order_numbers(cls, value):
        return cls.validate_station_id(value)

    @field_validator('destination')
    @classmethod
    def validate_position(cls, value):
        parse_position(value)
        return value

    @model_validator(mode='after')
    def validate_binding(self):
        if self.boarding_station_id == self.get_off_station_id:
            raise ValueError('上下车站不能相同')
        if self.order_type == 1 and self.carry_id is None:
            raise ValueError('巡游补全必须提供 carry_id')
        if self.order_type == 2 and self.dispatch_id is None:
            raise ValueError('固定线路补全必须提供 dispatch_id')
        return self
