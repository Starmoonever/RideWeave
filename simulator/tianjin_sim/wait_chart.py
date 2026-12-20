"""Order waiting-time chart for standalone reports; no external assets."""
import math
from html import escape

from .metrics import assignment_wait


def waiting_chart(orders, at=None):
    points = []
    for order in orders:
        wait = assignment_wait(order)
        if wait is not None and math.isfinite(wait) and (at is None or order['pickup_at'] <= at):
            points.append((order, wait))
    if not points:
        return '<p class="empty">暂无已上车且有匹配记录的订单，无法计算候车时间及平均线。</p>'
    mean = sum(wait for _, wait in points) / len(points)
    xmax = max(1, max(float(o['id']) for o in orders))
    ymax = max(5, math.ceil(max(w for _, w in points) / 5) * 5)
    left, top, width, height = 76, 42, 788, 246
    x = lambda value: left + float(value) / xmax * width
    y = lambda value: top + height - value / ymax * height
    parts = ['<div style="overflow-x:auto"><svg viewBox="0 0 900 360" '
             'style="display:block;width:100%;min-width:600px;font:12px sans-serif" '
             'role="img" aria-label="各订单候车时间及平均候车时间水平虚线">']
    parts.append(f'<title>订单候车时间，{len(points)} 单，平均 {mean:.2f} 分钟（每单等权）</title>')
    for k in range(6):
        value = ymax * k / 5
        parts.append(f'<path d="M{left} {y(value):.2f}H{left+width}" stroke="#e5edef"/>'
                     f'<text x="{left-12}" y="{y(value)+4:.2f}" text-anchor="end" fill="#55717e">{value:g}</text>')
    for value in sorted({round(xmax * k / 8) for k in range(9)}):
        parts.append(f'<text x="{x(value):.2f}" y="310" text-anchor="middle" fill="#55717e">{value}</text>')
    parts.append(f'<path d="M{left} {top}V{top+height}H{left+width}" fill="none" stroke="#78909b"/>')
    for order, wait in sorted(points, key=lambda row: float(row[0]['id'])):
        color = '#ce8744' if str(order.get('order_Type')) == '3' else '#197e86'
        title = escape(f"订单 {order['id']} · 候车 {wait:.2f} 分钟 · {order['passengers']} 人", quote=True)
        parts.append(f'<circle cx="{x(order["id"]):.2f}" cy="{y(wait):.2f}" r="3" '
                     f'fill="{color}" fill-opacity=".75"><title>{title}</title></circle>')
    parts.append(f'<line x1="{left}" x2="{left+width}" y1="{y(mean):.2f}" y2="{y(mean):.2f}" '
                 'stroke="#c44d36" stroke-width="2" stroke-dasharray="7 5"/>')
    parts.append(f'<circle cx="{left}" cy="{y(mean):.2f}" r="4" fill="#c44d36"/>'
                 f'<text x="{left+8}" y="{y(mean)-9:.2f}" style="fill:#c44d36;paint-order:stroke;stroke:white;stroke-width:4px">'
                 f'平均候车 {mean:.2f} 分钟</text>')
    parts.append('<text x="470" y="344" text-anchor="middle" fill="#55717e">订单编号</text>'
                 '<text transform="translate(20 165) rotate(-90)" text-anchor="middle" fill="#55717e">候车时间 / 分钟</text></svg></div>')
    parts.append(f'<p class="muted">共 {len(points)} 笔有效订单；候车 = max(0, 实际上车时间 − 匹配成功时间)。'
                 '红色水平虚线从纵轴平均值点出发，平均值每单等权；未上车或缺少匹配记录的订单不绘点、不计入平均值。巡游为青色，快线为橙色。</p>')
    return ''.join(parts)
