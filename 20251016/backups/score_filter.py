#!/usr/bin/env python3
from pathlib import Path
from typing import Dict, Any, Set, List, Tuple, Optional
import json
import re

DEFAULT_CONFIG = {
    "min_total_score": 35,
    "signal_levels": ["strong", "medium"],
    "include_tags_any": ["sweep", "unusual", "highly_unusual", "opening"],
    "exclude_tags_any": [],
    "oi_ratio_levels": ["strong", "medium", "weak"],
    "trend_levels": ["strong", "medium", "weak", "none"],
    "include_notes_contains": [],
    "exclude_notes_contains": [],
    # New: OI change (today) filter
    "use_oi_change_filter": False,
    "oi_change_min_abs": 0,
    "oi_change_min_ratio": 0.0,
    "oi_change_direction": "positive",   # positive | negative | any
    "oi_change_require_known": False,
    # New: IV co-movement
    "use_iv_co_move": False,
    "iv_same_direction_required": False
}


# -----------------------------
# Helpers
# -----------------------------

def norm_signal_level(s: str) -> str:
    txt = (s or '').strip()
    low = txt.lower()
    # Emoji + Chinese -> normalize
    if '强' in txt or '🟢' in txt or 'high' in low or 'strong' in low:
        return 'strong'
    if '中' in txt or '🟡' in txt or 'medium' in low:
        return 'medium'
    return 'weak'


def extract_tags(score: Dict[str, Any]) -> Set[str]:
    tags: Set[str] = set()
    # Signal
    lvl = norm_signal_level(score.get('signal_level', ''))
    tags.add(f'signal_{lvl}')

    notes: List[str] = list(score.get('analysis_notes') or [])
    text = '\n'.join(str(n) for n in notes)
    low = text.lower()

    def has(subs: List[str]) -> bool:
        return any((s.lower() in low) for s in subs)

    # Order type
    if has(['sweep']): tags.add('sweep')
    if has(['split']): tags.add('split')
    if has(['block']): tags.add('block')

    # Conditions
    if has(['highly unusual']): tags.add('highly_unusual')
    if has(['unusual']): tags.add('unusual')
    if has(['opening']): tags.add('opening')

    # Aggressiveness
    if has(['ask+above=']) and has(['（强）','(strong)']):
        tags.add('aggr_strong')
    elif has(['ask+above=']) and has(['（中）','(medium)']):
        tags.add('aggr_medium')

    # OI ratio bucket
    if has(['oi 增幅占vol比例']) or has(['oi increase as % of vol']):
        # find last bracket "（强/中/弱）" or (Strong/Medium/Weak)
        m = re.findall(r'\((强|中|弱)\)|（(强|中|弱)）', text)
        if m:
            w = ''.join([x for tup in m for x in tup])
            w = w[-1] if w else ''
            if w == '强': tags.add('oi_ratio_strong')
            elif w == '中': tags.add('oi_ratio_medium')
            elif w == '弱': tags.add('oi_ratio_weak')
        else:
            # heuristic by percent if present
            pm = re.search(r'比例\s*([\-0-9.]+)%', text)
            if pm:
                try:
                    pct = float(pm.group(1))
                    if pct >= 20: tags.add('oi_ratio_strong')
                    elif pct >= 5: tags.add('oi_ratio_medium')
                    else: tags.add('oi_ratio_weak')
                except Exception:
                    pass

    # Trend tags
    trend_days = int(score.get('trend_days') or 0)
    if trend_days >= 3:
        tags.add('trend_strong')
    elif trend_days == 2:
        tags.add('trend_medium')
    elif trend_days == 1:
        tags.add('trend_weak')
    else:
        # Use note if exists
        if has(['趋势较弱','unstable']):
            tags.add('trend_weak')
        else:
            tags.add('trend_none')

    # Premium tiers
    try:
        total = int(score.get('total_score') or 0)
        if total >= 60: tags.add('score_60+')
        elif total >= 35: tags.add('score_35+')
        else: tags.add('score_<35')
    except Exception:
        pass

    return tags


# -----------------------------
# Config I/O
# -----------------------------

def save_config(path: Path, cfg: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as fp:
            json.dump(cfg, fp, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_config(path: Path) -> Dict[str, Any]:
    try:
        if path and path.exists():
            data = json.loads(path.read_text(encoding='utf-8', errors='ignore'))
            if isinstance(data, dict):
                cfg = {**DEFAULT_CONFIG, **data}
                # normalize lists
                for k in ("signal_levels","include_tags_any","exclude_tags_any","oi_ratio_levels","trend_levels","include_notes_contains","exclude_notes_contains"):
                    v = cfg.get(k)
                    if v is None:
                        cfg[k] = []
                    elif not isinstance(v, list):
                        cfg[k] = [v]
                return cfg
    except Exception:
        pass
    return dict(DEFAULT_CONFIG)


# -----------------------------
# Evaluate
# -----------------------------

def evaluate(score: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    reasons: List[str] = []
    total = int(score.get('total_score') or 0)
    lvl = norm_signal_level(score.get('signal_level', ''))
    tags = extract_tags(score)
    metrics = score.get('metrics') or {}

    # min score
    try:
        if cfg.get('min_total_score') is not None and total < int(cfg['min_total_score']):
            reasons.append(f"score<{cfg['min_total_score']}")
    except Exception:
        pass

    # OI change (today) filter - acts as primary pass/fail if enabled
    if cfg.get('use_oi_change_filter'):
        oc = metrics.get('oi_change')
        ocr = metrics.get('oi_change_ratio')
        bucket = (metrics.get('oi_ratio_bucket') or '').lower()
        known = bucket in {'decrease','weak','medium','strong'}
        if not known and cfg.get('oi_change_require_known'):
            reasons.append('oi_change_unknown')
        else:
            # direction
            direction = (cfg.get('oi_change_direction') or 'positive').lower()
            if direction == 'positive' and (oc is not None) and oc < 0:
                reasons.append('oi_change_not_positive')
            elif direction == 'negative' and (oc is not None) and oc > 0:
                reasons.append('oi_change_not_negative')
            # thresholds
            try:
                min_abs = int(cfg.get('oi_change_min_abs') or 0)
            except Exception:
                min_abs = 0
            try:
                min_ratio = float(cfg.get('oi_change_min_ratio') or 0.0)
            except Exception:
                min_ratio = 0.0
            if oc is not None and isinstance(oc, (int, float)):
                if abs(oc) < min_abs:
                    reasons.append('oi_change_abs_too_small')
            if ocr is not None and isinstance(ocr, (int, float)):
                if abs(ocr) < min_ratio:
                    reasons.append('oi_change_ratio_too_small')

    # IV co-movement (optional)
    if cfg.get('use_iv_co_move') and cfg.get('iv_same_direction_required'):
        oc = metrics.get('oi_change')
        ivc = metrics.get('iv_change')
        try:
            if oc is not None and ivc is not None:
                if oc > 0 and ivc <= 0:
                    reasons.append('iv_not_same_direction_with_positive_oi')
                if oc < 0 and ivc >= 0:
                    reasons.append('iv_not_same_direction_with_negative_oi')
        except Exception:
            pass

    # signal level
    allowed_lvls = [str(x).lower() for x in (cfg.get('signal_levels') or [])]
    if allowed_lvls and lvl not in allowed_lvls:
        reasons.append(f"signal_level_not_allowed:{lvl}")

    # include any tags
    inc_any = {str(x).strip().lower() for x in (cfg.get('include_tags_any') or [])}
    if inc_any:
        lowered = {t.lower() for t in tags}
        if not (lowered & inc_any):
            reasons.append("missing_include_tags")

    # exclude any tags
    exc_any = {str(x).strip().lower() for x in (cfg.get('exclude_tags_any') or [])}
    if exc_any:
        lowered = {t.lower() for t in tags}
        if lowered & exc_any:
            reasons.append("contains_excluded_tags")

    # OI ratio levels
    oi_levels = [str(x).lower() for x in (cfg.get('oi_ratio_levels') or [])]
    if oi_levels:
        lv = 'unknown'
        for cand in ('oi_ratio_strong','oi_ratio_medium','oi_ratio_weak'):
            if cand in tags:
                lv = cand.rsplit('_',1)[-1]
                break
        if lv != 'unknown' and lv not in oi_levels:
            reasons.append(f"oi_ratio_not_allowed:{lv}")

    # trend levels
    trend_levels = [str(x).lower() for x in (cfg.get('trend_levels') or [])]
    if trend_levels:
        tv = 'unknown'
        for cand in ('trend_strong','trend_medium','trend_weak','trend_none'):
            if cand in tags:
                tv = cand.rsplit('_',1)[-1]
                break
        if tv != 'unknown' and tv not in trend_levels:
            reasons.append(f"trend_not_allowed:{tv}")

    # notes contains include/exclude (any)
    notes: List[str] = list(score.get('analysis_notes') or [])
    txt = '\n'.join(str(n) for n in notes)
    for inc in (cfg.get('include_notes_contains') or []):
        if str(inc).strip() and str(inc) not in txt:
            reasons.append('missing_note:' + str(inc))
            break
    for exc in (cfg.get('exclude_notes_contains') or []):
        if str(exc).strip() and str(exc) in txt:
            reasons.append('has_note:' + str(exc))
            break

    passed = len(reasons) == 0
    return {"passed": passed, "reasons": reasons, "tags": sorted(list(tags)), "signal_level": lvl, "total": total}