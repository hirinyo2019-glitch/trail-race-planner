from __future__ import annotations
from analysis.gpx_utils import GpxCourse
STOP_H_KMH = 0.8
STOP_V_M_PER_MIN = 3.0
AID_STOP_MIN_S = 120.0
MERGE_GAP_M = 300.0
START_AREA_KM = 0.5
FINISH_AREA_KM = 0.2
MAX_POINT_GAP_S = 3600.0
CORRUPT_WINDOW = 50

def detect_stops(course: GpxCourse) -> dict:
    pts, cum = (course.points, course.cum_dist_m)
    total = cum[-1]
    start_idx = 0
    for i in range(1, len(pts)):
        if cum[i] > START_AREA_KM * 1000.0:
            break
        dt = (pts[i].time - pts[i - 1].time).total_seconds()
        if dt > 0 and _stopped(cum[i] - cum[i - 1], pts[i].elevation - pts[i - 1].elevation, dt):
            start_idx = i
    t0 = pts[start_idx].time
    n = len(pts)
    bad = set()
    for j in range(1, n):
        if pts[j].time < pts[j - 1].time:
            for i in range(max(0, j - CORRUPT_WINDOW), j):
                if pts[i].time > pts[j].time:
                    bad.add(i)
    moving = stopped = 0.0
    clusters = []
    for i in range(start_idx + 1, n):
        dt = (pts[i].time - pts[i - 1].time).total_seconds()
        if dt <= 0 or dt > MAX_POINT_GAP_S or i in bad or (i - 1 in bad):
            continue
        if cum[i] > total - FINISH_AREA_KM * 1000.0:
            moving += dt
            continue
        if _stopped(cum[i] - cum[i - 1], pts[i].elevation - pts[i - 1].elevation, dt):
            stopped += dt
            km = cum[i] / 1000.0
            if clusters and cum[i] - clusters[-1][1] * 1000.0 <= MERGE_GAP_M:
                clusters[-1][1] = km
                clusters[-1][3] += dt
            else:
                clusters.append([km, km, (pts[i - 1].time - t0).total_seconds(), dt])
        else:
            moving += dt
    aid = [{'km': round(c[0], 2), 'arrive_h': c[2] / 3600.0, 'dwell_s': c[3]} for c in clusters if c[3] >= AID_STOP_MIN_S]
    aid_s = sum((a['dwell_s'] for a in aid))
    return {'race_start_idx': start_idx, 'moving_s': moving, 'stopped_s': stopped, 'aid_stops': aid, 'short_stop_s': stopped - aid_s}

def _stopped(dh_m: float, dv_m: float, dt_s: float) -> bool:
    return dh_m / dt_s * 3.6 < STOP_H_KMH and abs(dv_m) / dt_s * 60.0 < STOP_V_M_PER_MIN
