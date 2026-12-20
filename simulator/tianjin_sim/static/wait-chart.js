'use strict';
window.BusWaitChart = {
  render(orders, at = Infinity) {
    const esc = value => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const points = orders.filter(o => o.pickup_at != null && o.assigned_at != null && o.pickup_at <= at)
      .map(o => ({order:o, wait:Math.max(0,o.pickup_at-o.assigned_at)})).filter(p => Number.isFinite(p.wait));
    if (!points.length) return '<div class="empty">暂无已上车且有匹配记录的订单，无法计算候车时间及平均线。</div>';
    const mean = points.reduce((s,p) => s+p.wait,0)/points.length;
    const xmax = orders.reduce((m,o) => Math.max(m,Number(o.id)),1);
    const ymax = Math.max(5,Math.ceil(points.reduce((m,p) => Math.max(m,p.wait),0)/5)*5);
    const left=76, top=42, width=788, height=246;
    const x=v=>left+Number(v)/xmax*width, y=v=>top+height-v/ymax*height;
    const parts=['<div style="overflow-x:auto"><svg viewBox="0 0 900 360" style="display:block;width:100%;min-width:600px;font:12px sans-serif" role="img" aria-label="各订单候车时间及平均候车时间水平虚线">',
      `<title>订单候车时间，${points.length} 单，平均 ${mean.toFixed(2)} 分钟（每单等权）</title>`];
    for(let k=0;k<=5;k++){
      const value=ymax*k/5;
      parts.push(`<path d="M${left} ${y(value)}H${left+width}" stroke="#e5edef"/><text x="${left-12}" y="${y(value)+4}" text-anchor="end" fill="#55717e">${value}</text>`);
    }
    const ticks=[...new Set(Array.from({length:9},(_,i)=>Math.round(xmax*i/8)))];
    for(const value of ticks) parts.push(`<text x="${x(value)}" y="310" text-anchor="middle" fill="#55717e">${value}</text>`);
    parts.push(`<path d="M${left} ${top}V${top+height}H${left+width}" fill="none" stroke="#78909b"/>`);
    points.sort((a,b)=>Number(a.order.id)-Number(b.order.id));
    for(const {order:o,wait} of points){
      const color=String(o.order_Type)==='3'?'#ce8744':'#197e86';
      parts.push(`<circle cx="${x(o.id)}" cy="${y(wait)}" r="3" fill="${color}" fill-opacity=".75"><title>订单 ${esc(o.id)} · 候车 ${wait.toFixed(2)} 分钟 · ${esc(o.passengers)} 人</title></circle>`);
    }
    parts.push(`<line x1="${left}" x2="${left+width}" y1="${y(mean)}" y2="${y(mean)}" stroke="#c44d36" stroke-width="2" stroke-dasharray="7 5"/>`,
      `<circle cx="${left}" cy="${y(mean)}" r="4" fill="#c44d36"/><text x="${left+8}" y="${y(mean)-9}" style="fill:#c44d36;paint-order:stroke;stroke:white;stroke-width:4px">平均候车 ${mean.toFixed(2)} 分钟</text>`,
      '<text x="470" y="344" text-anchor="middle" fill="#55717e">订单编号</text><text transform="translate(20 165) rotate(-90)" text-anchor="middle" fill="#55717e">候车时间 / 分钟</text></svg></div>',
      `<p class="help">共 ${points.length} 笔有效订单；候车 = max(0, 实际上车时间 − 匹配成功时间)。红色虚线表示平均值，每单等权。未上车或缺少匹配记录的订单不绘点、不计入平均值。巡游为青色，快线为橙色。</p>`);
    return parts.join('');
  }
};
