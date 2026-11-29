from __future__ import annotations
import math
from datetime import datetime, timedelta, timezone
from analysis.daylight import NIGHT_SUN_ELEVATION_DEG, is_night
from analysis.gpx_utils import bin_track, hysteresis_smooth, median_filter_smooth
from analysis.stops import detect_stops
from analysis.heat_model import HEAT_PENALTY_PCT_PER_C, HEAT_THRESHOLD_FEELS_LIKE_C, COOL_FLOOR_FEELS_LIKE_C, cool_degrees, course_temp_c, heat_penalty_factor
SLOPE_BUCKET_WIDTH = 3.0
ELE_HYSTERESIS_THRESHOLD_M = 0.0
MAX_REASONABLE_PACE_MIN_KM = 25.0
RECENCY_HALF_LIFE_DAYS = 180.0
FIT_ITERATIONS = 5
NIGHT_MIN_KM = 5.0
NIGHT_FACTOR_CLAMP = (1.0, 1.5)
LENGTH_MIN_RACES = 3
PACK_MIN_SPREAD_KG = 1.0
PACK_COEF_MAX_PER_KG = 0.03
STOP_MODEL_MIN_AID_STOPS = 3
LEARN_COOL = True
COOL_FIXED_PCT_PER_C = None
COOL_MIN_KM = 20.0
COOL_MAX_PCT_PER_C = 2.0

class PaceModelBuildError(Exception):
    pass

def _recency_weight(race_date: datetime, ref_date: datetime) -> float:
    days = (ref_date - race_date).days
    return 0.5 ** (days / RECENCY_HALF_LIFE_DAYS)

def _heat_normalize_bins(bins: list[dict], start_time: datetime, start_ele_m: float, hourly_weather: dict | None, avg_temp_c: float | None, avg_humidity_pct: float | None) -> tuple[float | None, float | None]:
    start_utc = start_time.astimezone(timezone.utc)
    t_acc = h_acc = d_t = d_h = 0.0
    for b in bins:
        pace = b.get('pace_min_km')
        if pace is None or pace > MAX_REASONABLE_PACE_MIN_KM or b.get('elapsed_h_start') is None:
            continue
        temp = hum = None
        if hourly_weather:
            key = (start_utc + timedelta(hours=b['elapsed_h_start'])).strftime('%Y-%m-%dT%H:00')
            if key in hourly_weather:
                grid_temp, hum = hourly_weather[key]
                temp = course_temp_c(grid_temp, b['ele_avg'], start_ele_m)
        elif avg_temp_c is not None:
            temp, hum = (avg_temp_c, avg_humidity_pct)
        if temp is None:
            continue
        b['pace_min_km'] = pace / heat_penalty_factor(temp, hum)
        b['cool_deg'] = cool_degrees(temp, hum)
        t_acc += temp * b['dist_m']
        d_t += b['dist_m']
        if hum is not None:
            h_acc += hum * b['dist_m']
            d_h += b['dist_m']
    return (t_acc / d_t if d_t else None, h_acc / d_h if d_h else None)

def build_pace_model(races: list[dict]) -> dict:
    races = [r for r in races if not r.get('practice')]
    if not races:
        raise PaceModelBuildError('少なくとも1レース分のGPXが必要です(練習の記録は学習に使いません)')
    summaries = []
    for r in races:
        course = r['course']
        points = course.points
        start, end = (points[0], points[-1])
        if start.time is None or end.time is None:
            raise PaceModelBuildError(f"{r['name']}: GPXにタイムスタンプがありません(実際に走った記録のGPXが必要です。コース下見用など、時刻情報のないGPXは使えません)")
        bins = bin_track(course)
        avg_temp_c, avg_humidity_pct = _heat_normalize_bins(bins, start.time, start.elevation, r.get('hourly_weather'), r.get('avg_temp_c'), r.get('avg_humidity_pct'))
        ele_mf = median_filter_smooth([p.elevation for p in points], window_size=5)
        ele_smoothed = hysteresis_smooth(ele_mf, ELE_HYSTERESIS_THRESHOLD_M)
        gain_m = sum((max(0.0, ele_smoothed[i] - ele_smoothed[i - 1]) for i in range(1, len(ele_smoothed))))
        summaries.append({'name': r['name'], 'start_time_utc': start.time, 'end_time_utc': end.time, 'distance_km': round(course.cum_dist_m[-1] / 1000.0, 2), 'elevation_gain_m': round(gain_m), 'avg_temp_c': round(avg_temp_c, 1) if avg_temp_c is not None else None, 'avg_humidity_pct': round(avg_humidity_pct, 1) if avg_humidity_pct is not None else None, 'bins': bins})
    ref_date = max((r['start_time_utc'] for r in summaries))
    for r in summaries:
        r['recency_weight'] = round(_recency_weight(r['start_time_utc'], ref_date), 4)
    obs = []
    for ri, (r, src) in enumerate(zip(summaries, races)):
        start = src['course'].points[0]
        start_utc = r['start_time_utc'].astimezone(timezone.utc)
        for b in r['bins']:
            pace = b.get('pace_min_km')
            if pace is None or pace > MAX_REASONABLE_PACE_MIN_KM or b.get('elapsed_h_start') is None:
                continue
            mid = start_utc + timedelta(hours=b['elapsed_h_start']) + timedelta(minutes=pace * b['dist_m'] / 2000.0)
            obs.append((ri, round(b['slope_pct'] / SLOPE_BUCKET_WIDTH) * SLOPE_BUCKET_WIDTH, b['cum_dist_start_m'] / 1000.0, is_night(mid, start.latitude, start.longitude), r['recency_weight'] * b['dist_m'], pace, b.get('cool_deg', 0.0)))
    if not obs:
        raise PaceModelBuildError('有効なペースデータが見つかりませんでした(GPXのタイムスタンプ/標高を確認してください)')
    n_races = len(summaries)
    cool_k = 0.0
    cool_km = sum((w / max(summaries[ri]['recency_weight'], 1e-09) for ri, _, _, _, w, _, cx in obs if cx > 0)) / 1000.0
    learn_cool = LEARN_COOL and cool_km >= COOL_MIN_KM

    def env(nt, cx):
        return (night_factor if nt else 1.0) * (1.0 - cool_k * cx)
    night_factor = 1.0
    level = [1.0] * n_races
    fatigue_intercept, fatigue_slope_per_km = (1.0, 0.0)
    night_km = sum((w / max(summaries[ri]['recency_weight'], 1e-09) for ri, _, _, nt, w, _, _ in obs if nt)) / 1000.0
    learn_night = night_km >= NIGHT_MIN_KM
    model: dict[float, dict] = {}
    for _ in range(FIT_ITERATIONS):
        bucket_sums: dict[float, list[float]] = {}
        for ri, bk, km, nt, w, pace, cx in obs:
            fat = max(0.5, min(2.5, fatigue_intercept + fatigue_slope_per_km * km))
            adj = pace / (env(nt, cx) * level[ri] * fat)
            acc = bucket_sums.setdefault(bk, [0.0, 0.0, 0])
            acc[0] += adj * w
            acc[1] += w
            acc[2] += 1
        model = {bk: {'pace_min_km': round(s / wt, 2), 'sample_bins': n} for bk, (s, wt, n) in bucket_sums.items() if wt > 0}
        resid = []
        for ri, bk, km, nt, w, pace, cx in obs:
            ratio = pace / model[bk]['pace_min_km']
            if 0.4 <= ratio <= 3.0:
                resid.append((ri, km, nt, w, ratio, cx))
        pts = [(km, ratio / (env(nt, cx) * level[ri]), w) for ri, km, nt, w, ratio, cx in resid]
        fatigue_intercept, fatigue_slope_per_km = _weighted_line(pts)
        if learn_night:
            sums = {True: [0.0, 0.0], False: [0.0, 0.0]}
            for ri, km, nt, w, ratio, cx in resid:
                fat = max(0.5, min(2.5, fatigue_intercept + fatigue_slope_per_km * km))
                sums[nt][0] += w * ratio / (fat * level[ri] * (1.0 - cool_k * cx))
                sums[nt][1] += w
            if sums[True][1] > 0 and sums[False][1] > 0:
                night_factor = sums[True][0] / sums[True][1] / (sums[False][0] / sums[False][1])
                night_factor = max(NIGHT_FACTOR_CLAMP[0], min(NIGHT_FACTOR_CLAMP[1], night_factor))
        if learn_cool:
            cpts = []
            for ri, km, nt, w, ratio, cx in resid:
                fat = max(0.5, min(2.5, fatigue_intercept + fatigue_slope_per_km * km))
                cpts.append((cx, ratio / (fat * level[ri] * (night_factor if nt else 1.0)), w))
            c_a, c_b = _weighted_line(cpts)
            cool_k = max(0.0, min(COOL_MAX_PCT_PER_C / 100.0, -c_b / c_a if c_a else 0.0))
        elif COOL_FIXED_PCT_PER_C is not None:
            cool_k = COOL_FIXED_PCT_PER_C / 100.0
        acc = [[0.0, 0.0] for _ in range(n_races)]
        for ri, km, nt, w, ratio, cx in resid:
            fat = max(0.5, min(2.5, fatigue_intercept + fatigue_slope_per_km * km))
            acc[ri][0] += w * ratio / (fat * env(nt, cx))
            acc[ri][1] += w
        level = [a / b if b > 0 else 1.0 for a, b in acc]
    max_observed_km = max((km for _, km, _, _, _, _ in resid), default=0.0)
    efforts = [r['distance_km'] + r['elevation_gain_m'] / 100.0 for r in summaries]
    for r, e, lv in zip(summaries, efforts, level):
        r['effort_km'] = round(e, 1)
        r['race_level'] = round(lv, 4)
    weights = [r['recency_weight'] for r in summaries]
    known = [(src.get('pack_kg'), w) for src, w in zip(races, weights) if src.get('pack_kg') is not None]
    pack_ref = sum((p * w for p, w in known)) / sum((w for _, w in known)) if known else None
    use_pack = bool(known) and max((p for p, _ in known)) - min((p for p, _ in known)) >= PACK_MIN_SPREAD_KG
    use_length = len(summaries) >= LENGTH_MIN_RACES and max(efforts) / min(efforts) >= 1.5
    pack_x = [src['pack_kg'] - pack_ref if src.get('pack_kg') is not None and pack_ref is not None else 0.0 for src in races]
    log_e = [math.log(e) for e in efforts]
    log_lv = [math.log(lv) for lv in level]
    length_a = length_b = pack_c = 0.0
    if use_length and use_pack and (len(summaries) >= LENGTH_MIN_RACES + 1):
        length_a, length_b, pack_c = _wls([[1.0, le, px] for le, px in zip(log_e, pack_x)], log_lv, weights)
    elif use_pack:
        length_a, pack_c = _wls([[1.0, px] for px in pack_x], log_lv, weights)
    elif use_length:
        length_a, length_b = _wls([[1.0, le] for le in log_e], log_lv, weights)
    if not 0.0 <= pack_c <= PACK_COEF_MAX_PER_KG:
        pack_c = max(0.0, min(PACK_COEF_MAX_PER_KG, pack_c))
        y = [lv - pack_c * px for lv, px in zip(log_lv, pack_x)]
        if use_length:
            length_a, length_b = _wls([[1.0, le] for le in log_e], y, weights)
        else:
            length_a = sum((v * w for v, w in zip(y, weights))) / sum(weights)
    dwell_pts, short_s, moving_s_sum = ([], 0.0, 0.0)
    for r, src, e in zip(summaries, races, efforts):
        st = detect_stops(src['course'])
        r['aid_stops'] = len(st['aid_stops'])
        r['stopped_min'] = round(st['stopped_s'] / 60.0)
        r['pack_kg'] = src.get('pack_kg')
        r['exclude_stops'] = bool(src.get('exclude_stops'))
        if r['exclude_stops']:
            continue
        for a in st['aid_stops']:
            dwell_pts.append((e, a['dwell_s'] / 60.0, r['recency_weight']))
        short_s += st['short_stop_s'] * r['recency_weight']
        moving_s_sum += st['moving_s'] * r['recency_weight']
    if len(dwell_pts) >= STOP_MODEL_MIN_AID_STOPS:
        if max(efforts) / min(efforts) >= 1.5:
            dwell_a, dwell_b = _weighted_line(dwell_pts)
        else:
            dwell_a, dwell_b = (sum((d * w for _, d, w in dwell_pts)) / sum((w for _, _, w in dwell_pts)), 0.0)
        stop_model = {'dwell_a_min': round(dwell_a, 3), 'dwell_b_min_per_effort_km': round(dwell_b, 5), 'min_effort_km': round(min(efforts), 1), 'max_effort_km': round(max(efforts), 1), 'n_aid_stops': len(dwell_pts), 'short_stop_min_per_h': round(short_s / 60.0 / (moving_s_sum / 3600.0), 3) if moving_s_sum else 0.0, 'note': 'dwell at each CP (min) = dwell_a_min + dwell_b_min_per_effort_km * effort_km of the race (effort held inside the observed range, result 1-60 min); short stops add short_stop_min_per_h minutes per moving hour'}
    else:
        stop_model = None
    return {'generated_at': datetime.now(timezone.utc).isoformat(), 'stop_model': stop_model, 'recency_half_life_days': RECENCY_HALF_LIFE_DAYS, 'slope_bucket_width_pct': SLOPE_BUCKET_WIDTH, 'races': [{k: v.isoformat() if isinstance(v, datetime) else v for k, v in r.items() if k != 'bins'} for r in summaries], 'slope_pace_model': {str(b): v for b, v in sorted(model.items())}, 'heat_model': {'normalized': True, 'threshold_feels_like_c': HEAT_THRESHOLD_FEELS_LIKE_C, 'pct_per_c': HEAT_PENALTY_PCT_PER_C, 'temp_basis': 'on-course, lapse-corrected from start elevation', 'cool_pct_per_c': round(cool_k * 100.0, 3), 'cool_floor_feels_like_c': COOL_FLOOR_FEELS_LIKE_C, 'cool_learned': learn_cool, 'cool_km': round(cool_km, 1)}, 'fatigue_model': {'intercept': round(fatigue_intercept, 4), 'slope_per_km': round(fatigue_slope_per_km, 6), 'max_observed_km': round(max_observed_km, 1), 'n_bins': len(resid), 'note': 'pace_ratio = intercept + slope_per_km * cumulative_km_into_race; apply as a multiplier on the slope-only baseline pace'}, 'night_model': {'factor': round(night_factor, 4), 'learned': learn_night, 'night_km': round(night_km, 1), 'sun_elevation_deg': NIGHT_SUN_ELEVATION_DEG, 'note': 'pace multiplier while the sun is below sun_elevation_deg; 1.0 when not learned'}, 'pack_model': {'coef_per_kg': round(pack_c, 5), 'ref_kg': round(pack_ref, 2) if pack_ref is not None else None, 'min_kg': min((p for p, _ in known), default=None), 'max_kg': max((p for p, _ in known), default=None), 'learned': use_pack, 'note': 'pace multiplier = exp(coef_per_kg * (pack kg - ref_kg)); 1.0 when no pack is given'}, 'race_length_model': {'a': round(length_a, 5), 'b': round(length_b, 5), 'min_effort_km': round(min(efforts), 1), 'max_effort_km': round(max(efforts), 1), 'note': 'level = exp(a + b * ln(effort_km)), effort_km = distance_km + gain_m/100; effort clamped to the observed range, level clamped to 0.8-1.25'}}

def _wls(rows: list[list[float]], y: list[float], w: list[float]) -> list[float]:
    k = len(rows[0])
    A = [[sum((wi * r[i] * r[j] for r, wi in zip(rows, w))) for j in range(k)] for i in range(k)]
    b = [sum((wi * r[i] * yi for r, yi, wi in zip(rows, y, w))) for i in range(k)]
    for c in range(k):
        piv = max(range(c, k), key=lambda i: abs(A[i][c]))
        if abs(A[piv][c]) < 1e-12:
            return [0.0] * k
        A[c], A[piv] = (A[piv], A[c])
        b[c], b[piv] = (b[piv], b[c])
        for i in range(k):
            if i != c:
                f = A[i][c] / A[c][c]
                A[i] = [a - f * ac for a, ac in zip(A[i], A[c])]
                b[i] -= f * b[c]
    return [b[i] / A[i][i] for i in range(k)]

def _weighted_line(pts: list[tuple[float, float, float]]) -> tuple[float, float]:
    Sw = sum((w for _, _, w in pts))
    Sx = sum((w * x for x, _, w in pts))
    Sy = sum((w * y for _, y, w in pts))
    Sxx = sum((w * x * x for x, _, w in pts))
    Sxy = sum((w * x * y for x, y, w in pts))
    denom = Sw * Sxx - Sx * Sx
    b = (Sw * Sxy - Sx * Sy) / denom if denom else 0.0
    a = (Sy - b * Sx) / Sw if Sw else 1.0
    return (a, b)
