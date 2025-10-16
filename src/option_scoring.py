#!/usr/bin/env python3
import math
from datetime import datetime
from typing import Dict, Any, List, Tuple, Optional

# -----------------------------
# Helpers for parsing numbers
# -----------------------------

def _to_float(x: Any) -> float:
    try:
        if x is None:
            return float('nan')
        s = str(x).strip()
        if s == '' or s.lower() == 'nan':
            return float('nan')
        # Remove currency and symbols
        s2 = s.replace('$', '').replace(',', '').replace('%', '').strip()
        # K/M suffix
        mul = 1.0
        if s2.endswith(('K','k')):
            mul = 1_000.0
            s2 = s2[:-1]
        elif s2.endswith(('M','m')):
            mul = 1_000_000.0
            s2 = s2[:-1]
        return float(s2) * mul
    except Exception:
        return float('nan')


def _to_int(x: Any) -> int:
    try:
        f = _to_float(x)
        if f != f:
            return 0
        return int(round(f))
    except Exception:
        return 0


def _pct_to_float(x: Any) -> float:
    try:
        s = str(x).strip().replace('%','')
        return float(s)
    except Exception:
        return float('nan')


# -----------------------------
# OI变化、趋势解析
# -----------------------------

def compute_oi_change_and_trend(details: Dict[str, Any]) -> Tuple[int, List[int], str, float, float, List[str], List[int]]:
    """从 details.history_table 解析今日 OI+/- 与最近几天 OI+/− 趋势（正为增仓，负为减仓）。
    返回: (oi_change_today, oi_trend_list(7天内), first_date, iv_latest, iv_prev, series_dates(最多30), series_deltas)
    """
    history = (details or {}).get('history_table') or []
    if not isinstance(history, list) or not history:
        return 0, [], '', float('nan'), float('nan'), [], []
    # 今日在第一个
    first = history[0]
    def _get(d: Dict[str, Any], k: str) -> str:
        return str((d or {}).get(k) or '').strip()
    today_oi_delta = _to_int(_get(first, 'oi_delta'))
    first_date = _get(first, 'date')
    # IV: 最新与上一日
    def _to_iv(x: Any) -> float:
        try:
            s = str(x).strip().replace('%','')
            return float(s)
        except Exception:
            return float('nan')
    iv_latest = _to_iv(_get(first, 'iv'))
    iv_prev = float('nan')
    if len(history) > 1:
        iv_prev = _to_iv(_get(history[1], 'iv'))
    # 趋势：取最近 N 天（最多 7 天）的 OI+/−
    trend_vals: List[int] = []
    for d in history[:7]:
        trend_vals.append(_to_int(_get(d, 'oi_delta')))
    # 全量序列（限制最多 30 行）
    series_dates: List[str] = []
    series_deltas: List[int] = []
    for d in history[:30]:
        series_dates.append(_get(d, 'date'))
        series_deltas.append(_to_int(_get(d, 'oi_delta')))
    return today_oi_delta, trend_vals, first_date, iv_latest, iv_prev, series_dates, series_deltas


# -----------------------------
# Merge from flow entry + details
# -----------------------------

def build_option_input_from_sources(flow_entry: Optional[Dict[str, Any]], details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """将 flow（OptionEntry dict）与 details（抓取的详情JSON）融合，输出评分函数需要的字段。"""
    fe = flow_entry or {}
    de = details or {}

    # breakdown fields from details if available
    bd = (de.get('breakdown') or {}) if isinstance(de, dict) else {}
    # trade distribution summary
    trade = (de.get('trade') or {}) if isinstance(de, dict) else {}

    # history for OI
    oi_change_today, oi_trend, oi_first_date, iv_latest, iv_prev, oi_series_dates, oi_series_deltas = compute_oi_change_and_trend(de)

    def first_non_empty(*vals):
        for v in vals:
            if v is None:
                continue
            s = str(v).strip()
            if s != '' and s.lower() != 'nan':
                return v
        return None

    symbol = first_non_empty(fe.get('symbol'), bd.get('Symbol')) or ''
    volume = first_non_empty(fe.get('volume'), bd.get('Volume'))
    oi = first_non_empty(fe.get('open_interest'), bd.get('Open Int'))
    contracts = first_non_empty(fe.get('contracts'), bd.get('Size'))
    side = str(first_non_empty(fe.get('side'), bd.get('Side')) or '').strip()
    order_type = str(first_non_empty(fe.get('order_type'), bd.get('Type')) or '').strip()
    premium = first_non_empty(fe.get('premium'), bd.get('Premium'))
    strike = first_non_empty(fe.get('strike'), bd.get('Strike'))
    spot = first_non_empty(fe.get('spot'), bd.get('Spot'))
    expiration = first_non_empty(fe.get('expiration'), bd.get('Expiration')) or ''
    bs = str(first_non_empty(fe.get('bs'), fe.get('BS')) or '').strip().upper() or ( 'BUY' if str(side).lower() in ('ask','above') else '' )
    conditions = first_non_empty(fe.get('conditions'), (de.get('conds') if isinstance(de.get('conds'), str) else None)) or ''

    out = {
        'symbol': symbol,
        'volume': _to_int(volume),
        'open_interest': _to_int(oi),
        'contracts': _to_int(contracts),
        'side': side,
        'order_type': order_type,
        'premium': _to_int(premium),
        'strike': _to_float(strike),
        'spot': _to_float(spot),
        'expiration': expiration,
        'bs': bs,
        'conditions': str(conditions),
        'oi_change': int(oi_change_today),
        'oi_trend': [int(v) for v in oi_trend],
        'oi_date': str(oi_first_date or ''),
        'iv_latest': iv_latest,
        'iv_prev': iv_prev,
        'oi_series_dates': oi_series_dates,
        'oi_series_deltas': oi_series_deltas,
        # 可选：trade分布，用于策略加分
        'trade': trade,
    }
    return out


# -----------------------------
# 主评分函数
# -----------------------------

def calculate_option_score(option_data: Dict[str, Any]) -> Dict[str, Any]:
    score = 0
    notes: List[str] = []

    # === 数据提取 ===
    symbol = option_data.get("symbol", "")
    volume = int(option_data.get("volume", 0) or 0)
    oi = int(option_data.get("open_interest", 0) or 0)
    contracts = int(option_data.get("contracts", 0) or 0)
    side = str(option_data.get("side", "")).lower()
    order_type = str(option_data.get("order_type", "")).lower()
    premium = int(option_data.get("premium", 0) or 0)
    strike = float(option_data.get("strike", 0) or 0)
    spot = float(option_data.get("spot", 0) or 0)
    expiration = str(option_data.get("expiration", "") or '')
    bs = str(option_data.get("bs", "")).upper()
    conditions = str(option_data.get("conditions", "")).lower()
    oi_change = int(option_data.get("oi_change", 0) or 0)
    oi_trend = option_data.get("oi_trend", []) or []  # 连续 OI+/− 数据
    oi_date = str(option_data.get('oi_date') or '')
    iv_latest = option_data.get('iv_latest')
    iv_prev = option_data.get('iv_prev')
    oi_series_dates = option_data.get('oi_series_dates') or []
    oi_series_deltas = option_data.get('oi_series_deltas') or []
    trade = option_data.get('trade') or {}

    # --- 1️⃣ Very Active Today ---
    if volume > oi and oi >= 0:
        score += 15
        notes.append(f"Volume > OI（{volume} vs {oi}），新资金流入")

    # --- 2️⃣ Quantity > OI ---
    if contracts > oi and oi > 0:
        score += 12
        notes.append(f"单笔合约数大于OI（{contracts}>{oi}），机构级信号")

    # --- 3️⃣ Order Aggressiveness ---
    if bs == "BUY" and (side == "ask" or side == "above"):
        score += 10
        notes.append("主动买入（Buy @ Ask/Above）")
    elif bs == "BUY" and (side == "bid" or side == "below"):
        score += 2
        notes.append("买单在Bid/Below（弱）")

    # --- 4️⃣ Order Type ---
    if "sweep" in order_type:
        score += 10
        notes.append("Sweep 扫单")
    elif "split" in order_type:
        score += 6
        notes.append("Split 拆单")
    elif "block" in order_type:
        score += 4
        notes.append("Block 大单")

    # --- 5️⃣ Premium ---
    if premium >= 1_000_000:
        score += 12
        notes.append(f"Premium ≥ $1M ({premium:,.0f})")
    elif premium >= 500_000:
        score += 8
        notes.append(f"Premium $500k–1M ({premium:,.0f})")
    elif premium >= 250_000:
        score += 5
        notes.append(f"Premium $250k–500k ({premium:,.0f})")
    else:
        score += 1
        notes.append(f"Premium < $250k ({premium:,.0f})")

    # --- 6️⃣ Distance to expiry ---
    if expiration:
        try:
            exp_date = datetime.strptime(expiration, "%m/%d/%Y")
            days_to_exp = (exp_date - datetime.now()).days
            if days_to_exp <= 35:
                score += 6
                notes.append(f"距离到期 {days_to_exp} 天（短线）")
            elif days_to_exp <= 90:
                score += 3
                notes.append(f"距离到期 {days_to_exp} 天（中线）")
            else:
                score += 1
                notes.append(f"距离到期 {days_to_exp} 天（长线）")
        except Exception:
            pass

    # --- 7️⃣ ATM/OTM/ITM ---
    if spot not in (0, None) and spot == spot:
        try:
            distance_pct = abs(strike - spot) / spot * 100
            if distance_pct <= 5:
                score += 4
                notes.append(f"Strike接近Spot（{distance_pct:.2f}%）")
        except Exception:
            pass

    # --- 8️⃣ Conditions ---
    if "highly unusual" in conditions:
        score += 8
        notes.append("Highly Unusual 超异常")
    elif "unusual" in conditions:
        score += 6
        notes.append("Unusual 异常成交")
    if "opening" in conditions:
        score += 3
        notes.append("Opening 开仓信号")

    # --- 9️⃣ 单日 OI 增幅（仅作为确认，盘中若非当日数据则标记 Unknown） ---
    oi_change_ratio = (oi_change / volume) * 100 if volume > 0 else 0
    # Bucket: unknown / decrease / weak / medium / strong
    oi_ratio_bucket = 'unknown'
    try:
        # 当天判断（简单日期匹配，无法解析则视为 unknown）
        is_today = False
        if oi_date:
            try:
                today = datetime.now().date()
                # 自动判别常见格式
                ds = oi_date.strip()
                if '-' in ds and len(ds.split('-')[0]) >= 4:
                    # YYYY-MM-DD
                    y,m,d = ds.split('-')[:3]
                elif '/' in ds:
                    # MM/DD/YYYY
                    m,d,y = ds.split('/')[:3]
                else:
                    y=m=d=None
                if y and m and d:
                    from datetime import date
                    dt = date(int(y), int(m), int(d)) if len(y)==4 else date(int(d), int(m), int(y))
                    is_today = (dt == today)
            except Exception:
                is_today = False
        if oi_change < 0:
            oi_ratio_bucket = 'decrease'
        else:
            if volume <= 0:
                oi_ratio_bucket = 'unknown'
            else:
                if oi_change_ratio >= 20:
                    oi_ratio_bucket = 'strong'
                elif oi_change_ratio >= 5:
                    oi_ratio_bucket = 'medium'
                else:
                    oi_ratio_bucket = 'weak'
        # 记分与备注：仅对“可用数据”进行强/中/弱记分，否则标记 Unknown
        if oi_ratio_bucket == 'strong':
            score += 6
            notes.append(f"OI 增幅占VOL比例 {oi_change_ratio:.1f}%（强）")
        elif oi_ratio_bucket == 'medium':
            score += 3
            notes.append(f"OI 增幅占VOL比例 {oi_change_ratio:.1f}%（中）")
        elif oi_ratio_bucket == 'decrease':
            notes.append(f"OI 减仓占VOL比例 {oi_change_ratio:.1f}%（减仓）")
        else:
            notes.append(f"OI 增幅占VOL比例 {oi_change_ratio:.1f}%（弱/未知）")
    except Exception:
        notes.append(f"OI 增幅占VOL比例 {oi_change_ratio:.1f}%（未知）")
        oi_ratio_bucket = 'unknown'

    # --- 🔟 连续 OI 增长趋势 ---
    trend_days = 0
    if oi_trend:
        trend_days = sum(1 for x in oi_trend if (x or 0) > 0)
        if trend_days >= 3:
            score += 10
            notes.append(f"连续 {trend_days} 天 OI 增长，趋势强 🔥")
        elif trend_days == 2:
            score += 5
            notes.append("连续 2 天 OI 增长，有趋势信号")
        else:
            notes.append("OI 变化不稳定，趋势较弱")

    # --- 1️⃣1️⃣ Trade Side Distribution（Ask/Above集中度）---
    try:
        ask_pct = _pct_to_float((trade.get('ask') or {}).get('percent'))
        above_pct = _pct_to_float((trade.get('above') or {}).get('percent'))
        total_aggr = 0.0
        if ask_pct == ask_pct: total_aggr += ask_pct
        if above_pct == above_pct: total_aggr += above_pct
        if total_aggr >= 60:
            score += 6
            notes.append(f"Trade分布 Ask+Above={total_aggr:.0f}%（强）")
        elif total_aggr >= 40:
            score += 3
            notes.append(f"Trade分布 Ask+Above={total_aggr:.0f}%（中）")
    except Exception:
        pass

    # --- 🏁 信号强度分级 ---
    if score >= 60:
        signal_level = "🟢 强（高参考价值）"
    elif score >= 35:
        signal_level = "🟡 中（有参考价值）"
    else:
        signal_level = "🔴 弱（参考价值低）"

    # --- 1️⃣2️⃣ IV 同向性（最近两日 IV 变化） ---
    iv_change = float('nan')
    try:
        if iv_latest == iv_latest and iv_prev == iv_prev:
            iv_change = iv_latest - iv_prev
            if oi_change > 0 and iv_change > 0:
                notes.append(f"IV 同向上升（ΔIV={iv_change:.2f}）")
            elif oi_change > 0 and iv_change < 0:
                notes.append(f"IV 与 OI 方向不一致（ΔIV={iv_change:.2f}）")
    except Exception:
        pass

    return {
        "symbol": symbol,
        "total_score": score,
        "signal_level": signal_level,
        "trend_days": trend_days,
        "analysis_notes": notes,
        "metrics": {
            "oi_change": oi_change,
            "oi_change_ratio": oi_change_ratio,
            "oi_date": oi_date,
            "oi_ratio_bucket": oi_ratio_bucket,
            "iv_change": iv_change,
            "oi_dates": oi_series_dates,
            "oi_delta_series": oi_series_deltas,
        }
    }
