# -*- coding: utf-8 -*-
"""
KromoScore - Stats avanzadas NBA desde stats.nba.com · v2.2
- Conserva ORtg, DRtg, NetRtg, Pace, eFG%, TS%, PIE, AST_Ratio, REB_Pct,
  temporada dinámica, _team_id() con desempate y caché LRU.
- Agrega cierre limpio de sesión, validación de temporada, guardia contra NaN/inf
  y circuit breaker para evitar timeouts repetidos en runners (ej. GitHub Actions).
"""
import os
import re
import time
import math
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
TIMEOUT = max(3.0, float(os.environ.get("NBA_TIMEOUT", "12")))
_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 3600
_CACHE_MAX = 200
_SEASON_RE = re.compile(r"^\d{4}-\d{2}$")

_FAILS_CONSECUTIVOS = 0
_MAX_FAILS_CIRCUITO = 2
_CIRCUITO_ABIERTO = False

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
    candidatos = [(nombre, tid) for nombre, tid in NBA_TEAM_IDS.items() if eq in nombre or nombre in eq]
    if not candidatos:
        return None
    if len(candidatos) == 1:
        return candidatos[0][1]
    candidatos.sort(key=lambda x: abs(len(x[0]) - len(eq)))
    return candidatos[0][1]


def _num_finito(val: Any) -> Optional[float]:
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def obtener_stats_equipo(equipo: str, season: str = "") -> Dict[str, Any]:
    global _FAILS_CONSECUTIVOS, _CIRCUITO_ABIERTO
    if requests is None or _CIRCUITO_ABIERTO:
        return {}
    tid = _team_id(equipo)
    if not tid:
        return {}
    season_clean = (season or "").strip()
    if not _SEASON_RE.match(season_clean):
        season_clean = _temporada_actual()

    cache_key = f"nba_team_{tid}_{season_clean}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    url = f"{NBA_BASE}/teamdashboardbygeneralsplits"
    params = {
        "TeamID": tid,
        "Season": season_clean,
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
        with requests.Session() as s:
            r = s.get(url, params=params, headers=NBA_HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            log.warning(f"⚠️ NBA Stats {equipo} respondió {r.status_code}")
            _set_cached(cache_key, {})
            return {}
        data = r.json() or {}
        rs = data.get("resultSets", [])
        if not rs:
            _set_cached(cache_key, {})
            return {}
        headers = rs[0].get("headers", [])
        rows = rs[0].get("rowSet", [])
        if not rows:
            _set_cached(cache_key, {})
            return {}
        d = dict(zip(headers, rows[0]))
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
        _FAILS_CONSECUTIVOS = 0
        _set_cached(cache_key, result)
        return result
    except Exception as ex:
        _FAILS_CONSECUTIVOS += 1
        log.warning(f"⚠️ NBA Stats {equipo} falló: {ex}")
        if _FAILS_CONSECUTIVOS >= _MAX_FAILS_CIRCUITO:
            _CIRCUITO_ABIERTO = True
            log.warning("⏸️ stats.nba.com bloqueado/lento en este runner; se omite el resto de equipos NBA.")
        _set_cached(cache_key, {})
        return {}


def obtener_stats_partido(local: str, visitante: str, season: str = "") -> Dict[str, Any]:
    season_clean = (season or "").strip()
    if not _SEASON_RE.match(season_clean):
        season_clean = _temporada_actual()
    st_l = obtener_stats_equipo(local, season_clean)
    st_v = obtener_stats_equipo(visitante, season_clean)
    if not st_l and not st_v:
        return {}
    comparativa = {}
    for k in ("ORtg", "DRtg", "Pace", "eFG", "TS"):
        fl = _num_finito(st_l.get(k)) if k in st_l else None
        fv = _num_finito(st_v.get(k)) if k in st_v else None
        if fl is not None and fv is not None:
            comparativa[k] = round(fl - fv, 2)
    return {
        "local": st_l,
        "visitante": st_v,
        "comparativa_diff": comparativa,
    }
