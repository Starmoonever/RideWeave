"""接口文档 JSON 示例也是回归测试输入。"""
import json
from pathlib import Path


def completion_body(fixed=False):
    name = 'station_call_complete_fixed.json' if fixed else 'station_call_complete_cruise.json'
    return json.loads((Path(__file__).resolve().parents[1] / 'examples' / name).read_text(encoding='utf-8'))


def selection_body():
    return json.loads((Path(__file__).resolve().parents[1] / 'examples' / 'station_call_select_vehicle.json').read_text(encoding='utf-8'))
