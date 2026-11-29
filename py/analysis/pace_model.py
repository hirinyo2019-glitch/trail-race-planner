from __future__ import annotations
import json
import math
from pathlib import Path
from analysis.heat_model import heat_penalty_factor
SLOPE_BUCKET_WIDTH = 3.0
RACE_LENGTH_FACTOR_CLAMP = (0.8, 1.25)

class PaceModelUnavailable(Exception):
    pass

def slope_bucket(slope_pct: float) -> float:
    return round(slope_pct / SLOPE_BUCKET_WIDTH) * SLOPE_BUCKET_WIDTH

class PaceModel:

    def __init__(self, data: dict):
        self.data = data
        self.slope_pace_model = {float(k): v['pace_min_km'] for k, v in data['slope_pace_model'].items()}
        self.sorted_buckets = sorted(self.slope_pace_model.keys())
        fatigue = data['fatigue_model']
        self.fatigue_intercept = fatigue['intercept']
        self.fatigue_slope_per_km = fatigue['slope_per_km']
        self.fatigue_max_observed_km = fatigue['max_observed_km']
        races = data['races']
        w_sum = sum((r['recency_weight'] for r in races if r.get('avg_temp_c') is not None))
        t_sum = sum((r['recency_weight'] * r['avg_temp_c'] for r in races if r.get('avg_temp_c') is not None))
        self.reference_temp_c = t_sum / w_sum if w_sum else 20.0
        self.heat_normalized = bool(data.get('heat_model', {}).get('normalized'))
        self.cool_pct_per_c = float(data.get('heat_model', {}).get('cool_pct_per_c', 0.0))
        if self.heat_normalized:
            self.reference_heat_factor = 1.0
        else:
            f_sum = sum((r['recency_weight'] * heat_penalty_factor(r['avg_temp_c'], r.get('avg_humidity_pct')) for r in races if r.get('avg_temp_c') is not None))
            self.reference_heat_factor = f_sum / w_sum if w_sum else 1.0
        night = data.get('night_model') or {}
        self.night_factor = float(night.get('factor', 1.0))
        self.night_learned = bool(night.get('learned', False))
        self.race_length = data.get('race_length_model')
        self.stop_model = data.get('stop_model')
        self.pack = data.get('pack_model')

    def pack_factor(self, pack_kg: float | None) -> float:
        pm = self.pack
        if pack_kg is None or not pm or pm.get('ref_kg') is None:
            return 1.0
        if pm.get('min_kg') is not None:
            pack_kg = max(pm['min_kg'], min(pm['max_kg'], pack_kg))
        return math.exp(pm['coef_per_kg'] * (pack_kg - pm['ref_kg']))

    def cp_dwell_min(self, effort_km: float) -> float | None:
        sm = self.stop_model
        if not sm:
            return None
        e = max(sm['min_effort_km'], min(sm['max_effort_km'], effort_km))
        return max(1.0, min(60.0, sm['dwell_a_min'] + sm['dwell_b_min_per_effort_km'] * e))

    def short_stop_factor(self) -> float:
        sm = self.stop_model
        return 1.0 + (sm['short_stop_min_per_h'] / 60.0 if sm else 0.0)

    def race_length_factor(self, effort_km: float) -> float:
        rl = self.race_length
        if not rl or effort_km <= 0:
            return 1.0
        e = max(rl['min_effort_km'], min(rl['max_effort_km'], effort_km))
        f = math.exp(rl['a'] + rl['b'] * math.log(e))
        return max(RACE_LENGTH_FACTOR_CLAMP[0], min(RACE_LENGTH_FACTOR_CLAMP[1], f))

    def lookup_pace(self, slope_pct: float) -> float:
        b = slope_bucket(slope_pct)
        if b in self.slope_pace_model:
            return self.slope_pace_model[b]
        if b < self.sorted_buckets[0]:
            return self.slope_pace_model[self.sorted_buckets[0]]
        if b > self.sorted_buckets[-1]:
            return self.slope_pace_model[self.sorted_buckets[-1]]
        nearest = min(self.sorted_buckets, key=lambda x: abs(x - b))
        return self.slope_pace_model[nearest]

    def fatigue_factor(self, cum_km: float, clamp=(0.5, 2.5)) -> float:
        f = self.fatigue_intercept + self.fatigue_slope_per_km * cum_km
        return max(clamp[0], min(clamp[1], f))

def load_pace_model(path: Path) -> PaceModel:
    if not path.exists():
        raise PaceModelUnavailable(f'pace_model.json が見つかりません ({path})。先に Trail Race Planning Workflow の scripts/build_pace_model.py を実行してください。')
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return PaceModel(data)
