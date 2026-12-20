# -*- coding: utf-8 -*-
"""
KromoScore - Stats avanzadas NBA desde stats.nba.com · v2.0
- ORtg, DRtg, NetRtg, Pace, eFG%, TS%, PIE
- Headers especiales requeridos (x-nba-stats-origin, x-nba-stats-token)
- Caché en memoria + fallback silencioso
- Solo se llama para top 10 partidos (desde main.py)
- v2.0: temporada dinámica + _team_id() con desempate + logging + caché LRU
"""
import os
import time
import logging
from datetime import datetime
from typing import Dict, Any, Optional

try:
    import requests  # type: ignore
except Exception:
    requests = None

log = logging.getLogger("stats_nba")

NBA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:72.0) Gecko/20100101 Firefox/72.0",
    "Referer": "https://stats.nba.com",
    "x-nba-stats-origin": "stats",
    "x-nba-stats-token": "true",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nba.com",
}

NBA_BASE = "https://stats.nba.com/stats"
TIMEOUT = float(os.environ.get("NBA_TIMEOUT", "12"))
_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 3600
_CACHE_MAX = 200

NBA_TEAM_IDS = {
    "atlanta hawks": 1610612737, "boston celtics": 1610612738, "brooklyn nets": 1610612751,
    "charlotte hornets": 1610612766, "chicago bulls": 1610612741, "cleveland cavaliers": 1610612739,
    "dallas mavericks": 1610612742, "denver nuggets": 1610612743, "detroit pistons": 1610612765,
    "golden state warriors": 1610612744, "houston rockets": 1610612745, "indiana pacers": 1610612754,
    "la clippers": 1610612746, "los angeles clippers": 1610612746, "los angeles lakers": 1610612747,
    "la lakers": 1610612747, "memphis grizzlies": 1610612763, "miami heat": 1610612748,
    "milwaukee bucks": 1610612749, "minnesota timberwolves": 1610612750, "new orleans pelicans": 1610612740,
    "new york knicks": 1610612752, "oklahoma city thunder": 1610612760, "orlando magic": 1610612753,
    "philadelphia 76ers": 1610612755, "phila 76ers": 1610612755, "sixers": 1610612755,
    "phoenix suns": 1610612756, "portland trail blazers": 1610612757,
    "sacramento kings": 1610612758, "san antonio spurs": 1610612759, "toronto raptors": 1610612761,
    "utah jazz": 1610612762, "washington wizards": 1610612764,
}


def _temporada_actual() -> str:
    now = datetime.now()
    anio = now.year if now.month >= 10 else now.year - 1
    return f"{anio}-{str(anio + 1)[-2:]}"


def _get_cached(key: str) -> Optional[Dict[str, Any]]:
    c = _CACHE.get(key)
    if c and (time.time() - c["ts"]) < _CACHE_TTL:
        return c["data"]
    return None


def _set_cached(key: str, data: Dict[str, Any]):
    _CACHE[key] = {"ts": time.time(), "data": data}
    if len(_CACHE) > _CACHE_MAX:
        viejo = sorted(_CACHE.items(), key=lambda x: x[1]["ts"])[0][0]
        _CACHE.pop(viejo, None)


def _team_id(equipo: str) -> Optional[int]:
    eq = (equipo or "").strip().lower()
    if not eq:
        return None
    if eq in NBA_TEAM_IDS:
        return NBA_TEAM_IDS[eq]
    candidatos = []
    for nombre, tid in NBA_TEAM_IDS.items():
        if eq in nombre or nombre in eq:
            candidatos.append((nombre, tid))
    if not candidatos:
        return None
    if len(candidatos) == 1:
        return candidatos[0][1]
    candidatos.sort(key=lambda x: abs(len(x[0]) - len(eq)))
    return candidatos[0][1]


def obtener_stats_equipo(equipo: str, season: str = "") -> Dict[str, Any]:
    if requests is None:
        return {}
    tid = _team_id(equipo)
    if not tid:
        return {}
    if not season:
        season = _temporada_actual()

    cache_key = f"nba_team_{tid}_{season}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    url = f"{NBA_BASE}/teamdashboardbygeneralsplits"
    params = {
        "TeamID": tid,
        "Season": season,
        "SeasonType": "Regular Season",
        "MeasureType": "Advanced",
        "PerMode": "PerGame",
        "PlusMinus": "N",
        "PaceAdjust": "N",
        "Rank": "N",
        "LeagueID": "00",
        "Month": "0",
        "OpponentTeamID": "0",
        "Period": "0",
        "SeasonSegment": "",
        "DateFrom": "",
        "DateTo": "",
        "GameSegment": "",
        "Location": "",
        "Outcome": "",
        "VsConference": "",
        "VsDivision": "",
        "RestDays": "0",
    }
    try:
        r = requests.get(url, params=params, headers=NBA_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            log.warning(f"⚠️ NBA Stats {equipo} respondió {r.status_code}")
            _set_cached(cache_key, {})
            return {}
        data = r.json()
        rs = data.get("resultSets", [])
        if not rs:
            _set_cached(cache_key, {})
            return {}
        headers = rs[0].get("headers", [])
        rows = rs[0].get("rowSet", [])
        if not rows:
            _set_cached(cache_key, {})
            return {}
        row = rows[0]
        d = dict(zip(headers, row))
        result = {
            "ORtg": d.get("OFF_RATING"),
            "DRtg": d.get("DEF_RATING"),
            "NetRtg": d.get("NET_RATING"),
            "Pace": d.get("PACE"),
            "eFG": d.get("EFG_PCT"),
            "TS": d.get("TS_PCT"),
            "PIE": d.get("PIE"),
            "AST_Ratio": d.get("AST_RATIO"),
            "REB_Pct": d.get("REB_PCT"),
        }
        result = {k: v for k, v in result.items() if v is not None}
        _set_cached(cache_key, result)
        return result
    except Exception as ex:
        log.warning(f"⚠️ NBA Stats {equipo} falló: {ex}")
        _set_cached(cache_key, {})
        return {}


def obtener_stats_partido(local: str, visitante: str, season: str = "") -> Dict[str, Any]:
    if not season:
        season = _temporada_actual()
    st_l = obtener_stats_equipo(local, season)
    st_v = obtener_stats_equipo(visitante, season)
    if not st_l and not st_v:
        return {}
    comparativa = {}
    for k in ("ORtg", "DRtg", "Pace", "eFG", "TS"):
        if k in st_l and k in st_v:
            try:
                comparativa[k] = round(float(st_l[k]) - float(st_v[k]), 2)
            except Exception:
                pass
    return {
        "local": st_l,
        "visitante": st_v,
        "comparativa_diff": comparativa,
    }
