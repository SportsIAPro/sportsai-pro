# -*- coding: utf-8 -*-
"""
KromoScore - Baseball Savant (Statcast CSV) para stats avanzadas MLB · v2.0
- wOBA, xwOBA, barrel%, hard_hit% por bateador -> agregado por equipo
- Caché en memoria 2 horas + LRU
- Best-effort con fallback silencioso
- Solo se llama para top 10 partidos (desde main.py)
- v2.0: _abbr_equipo() con desempate + alias st louis sin punto + content-type flexible + logging
"""
import os
import io
import csv
import time
import logging
import datetime as dt
from typing import Dict, Any, Optional

try:
    import requests  # type: ignore
except Exception:
    requests = None

log = logging.getLogger("stats_savant")

SAVANT_BASE = "https://baseballsavant.mlb.com"
TIMEOUT = float(os.environ.get("SAVANT_TIMEOUT", "20"))
_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 7200
_CACHE_MAX = 50

MLB_TEAM_ABBR = {
    "new york yankees": "NYY", "ny yankees": "NYY", "yankees": "NYY",
    "los angeles dodgers": "LAD", "la dodgers": "LAD", "dodgers": "LAD",
    "houston astros": "HOU", "astros": "HOU",
    "atlanta braves": "ATL", "braves": "ATL",
    "philadelphia phillies": "PHI", "phillies": "PHI",
    "new york mets": "NYM", "ny mets": "NYM", "mets": "NYM",
    "san diego padres": "SD", "padres": "SD",
    "baltimore orioles": "BAL", "orioles": "BAL",
    "texas rangers": "TEX", "rangers": "TEX",
    "toronto blue jays": "TOR", "blue jays": "TOR",
    "seattle mariners": "SEA", "mariners": "SEA",
    "minnesota twins": "MIN", "twins": "MIN",
    "cleveland guardians": "CLE", "guardians": "CLE",
    "milwaukee brewers": "MIL", "brewers": "MIL",
    "chicago cubs": "CHC", "cubs": "CHC",
    "chicago white sox": "CWS", "white sox": "CWS",
    "boston red sox": "BOS", "red sox": "BOS",
    "tampa bay rays": "TB", "rays": "TB",
    "detroit tigers": "DET", "tigers": "DET",
    "kansas city royals": "KC", "royals": "KC",
    "st. louis cardinals": "STL", "st louis cardinals": "STL", "cardinals": "STL",
    "cincinnati reds": "CIN", "reds": "CIN",
    "pittsburgh pirates": "PIT", "pirates": "PIT",
    "colorado rockies": "COL", "rockies": "COL",
    "arizona diamondbacks": "ARI", "diamondbacks": "ARI",
    "san francisco giants": "SF", "giants": "SF",
    "athletics": "ATH", "oakland athletics": "ATH", "las vegas athletics": "ATH",
    "los angeles angels": "LAA", "la angels": "LAA", "angels": "LAA",
    "miami marlins": "MIA", "marlins": "MIA",
    "washington nationals": "WSH", "nationals": "WSH",
}


def _get_cached(key: str) -> Optional[Any]:
    c = _CACHE.get(key)
    if c and (time.time() - c["ts"]) < _CACHE_TTL:
        return c["data"]
    return None


def _set_cached(key: str, data: Any):
    _CACHE[key] = {"ts": time.time(), "data": data}
    if len(_CACHE) > _CACHE_MAX:
        viejo = sorted(_CACHE.items(), key=lambda x: x[1]["ts"])[0][0]
        _CACHE.pop(viejo, None)


def _abbr_equipo(nombre: str) -> Optional[str]:
    n = (nombre or "").strip().lower()
    if not n:
        return None
    if n in MLB_TEAM_ABBR:
        return MLB_TEAM_ABBR[n]
    candidatos = []
    for full, abbr in MLB_TEAM_ABBR.items():
        if n in full or full in n:
            candidatos.append((full, abbr))
    if not candidatos:
        return None
    if len(candidatos) == 1:
        return candidatos[0][1]
    candidatos.sort(key=lambda x: abs(len(x[0]) - len(n)))
    return candidatos[0][1]


def obtener_leaderboard_bateo(year: Optional[int] = None) -> Dict[str, Dict[str, float]]:
    if requests is None:
        return {}
    if year is None:
        year = dt.datetime.now().year

    cache_key = f"savant_bateo_{year}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    url = f"{SAVANT_BASE}/leaderboard/custom"
    params = {
        "year": year,
        "type": "batter",
        "csv": "true",
        "min": "50",
        "selections": "player_name,team,woba,xwoba,barrel_batted_rate,hard_hit_percent",
    }
    try:
        r = requests.get(url, params=params, timeout=TIMEOUT,
                         headers={"User-Agent": "KromoScore/1.0"})
        content_type = (r.headers.get("content-type") or "").lower()
        if r.status_code != 200 or "csv" not in content_type:
            log.warning(f"⚠️ Savant respondió {r.status_code} (content-type={content_type})")
            _set_cached(cache_key, {})
            return {}
        reader = csv.DictReader(io.StringIO(r.text))
        por_equipo: Dict[str, Dict[str, list]] = {}
        for row in reader:
            team = (row.get("team") or "").strip().upper()
            if not team:
                continue
            bucket = por_equipo.setdefault(team, {"woba": [], "xwoba": [], "barrel": [], "hard_hit": []})
            for field_csv, field_int in (("woba", "woba"), ("xwoba", "xwoba"),
                                          ("barrel_batted_rate", "barrel"),
                                          ("hard_hit_percent", "hard_hit")):
                val = row.get(field_csv)
                if val:
                    try:
                        bucket[field_int].append(float(val))
                    except Exception:
                        pass

        resultado: Dict[str, Dict[str, float]] = {}
        for team, bucket in por_equipo.items():
            out = {}
            for k, arr in bucket.items():
                if arr:
                    out[k] = round(sum(arr) / len(arr), 4)
            if out:
                resultado[team] = out
        _set_cached(cache_key, resultado)
        return resultado
    except Exception as ex:
        log.warning(f"⚠️ Savant leaderboard falló: {ex}")
        _set_cached(cache_key, {})
        return {}


def obtener_stats_equipo_mlb(equipo: str, year: Optional[int] = None) -> Dict[str, Any]:
    abbr = _abbr_equipo(equipo)
    if not abbr:
        return {}
    leaderboard = obtener_leaderboard_bateo(year)
    return leaderboard.get(abbr, {})


def obtener_stats_partido_mlb(local: str, visitante: str, year: Optional[int] = None) -> Dict[str, Any]:
    st_l = obtener_stats_equipo_mlb(local, year)
    st_v = obtener_stats_equipo_mlb(visitante, year)
    if not st_l and not st_v:
        return {}
    comparativa = {}
    for k in ("woba", "xwoba", "barrel", "hard_hit"):
        if k in st_l and k in st_v:
            try:
                comparativa[k] = round(float(st_l[k]) - float(st_v[k]), 4)
            except Exception:
                pass
    return {
        "local": st_l,
        "visitante": st_v,
        "comparativa_diff": comparativa,
    }
