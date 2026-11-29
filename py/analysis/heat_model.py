from __future__ import annotations
LAPSE_RATE_C_PER_100M = -0.65
HEAT_THRESHOLD_FEELS_LIKE_C = 22.0
HEAT_PENALTY_PCT_PER_C = 2.0

def feels_like_c(temp_c: float, humidity_pct: float | None) -> float:
    if humidity_pct is None:
        return temp_c
    return temp_c + max(0.0, humidity_pct - 40.0) * 0.06

def course_temp_c(temp_at_start_ele_c: float, ele_m: float, start_ele_m: float) -> float:
    return temp_at_start_ele_c + (ele_m - start_ele_m) / 100.0 * LAPSE_RATE_C_PER_100M
COOL_FLOOR_FEELS_LIKE_C = 5.0

def cool_degrees(temp_c: float, humidity_pct: float | None) -> float:
    below = HEAT_THRESHOLD_FEELS_LIKE_C - feels_like_c(temp_c, humidity_pct)
    return max(0.0, min(HEAT_THRESHOLD_FEELS_LIKE_C - COOL_FLOOR_FEELS_LIKE_C, below))

def cool_factor(temp_c: float, humidity_pct: float | None, cool_pct_per_c: float) -> float:
    return 1.0 - cool_pct_per_c / 100.0 * cool_degrees(temp_c, humidity_pct)

def heat_penalty_factor(temp_c: float, humidity_pct: float | None) -> float:
    excess_c = max(0.0, feels_like_c(temp_c, humidity_pct) - HEAT_THRESHOLD_FEELS_LIKE_C)
    return 1.0 + HEAT_PENALTY_PCT_PER_C / 100.0 * excess_c
