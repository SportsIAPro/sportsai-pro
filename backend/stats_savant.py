# -*- coding: utf-8 -*-
"""
KromoScore - Baseball Savant (Statcast CSV) para stats avanzadas MLB · v4.0
============================================================================
Conserva wOBA, xwOBA, barrel%, hard_hit% por equipo (ponderado por PA),
caché LRU 2h y desempate.
Añade leaderboard de pitcheo (K%, BB%, xFIP, whiff%) y comparativa combinada.

Cambios v3.0 → v4.0:
  1. wOBA, xwOBA, barrel%, hard_hit% ponderados por PA (plate appearances)
     del CSV. Si no hay PA, fallback a promedio simple.
  2. Nueva función obtener_leaderboard_pitcheo(year) con K%, BB%, xFIP,
     whiff% ponderado por PA del pitcher.
  3. Nueva función obtener_stats_pitcher_mlb(equipo, year).
  4. obtener_stats_partido_mlb() incluye bloque `pitching` si ambos disponibles.
  5. Validación de `team` contra MLB_TEAM_ABBR.values() (evita basura HTML).
  6. comparativa_diff incluye `woba_diff_pct`, `xwoba_diff_pct`, etc.
  7. log.debug en obtener_stats_equipo_mlb() si no encuentra abbr.
  8. Comentarios explicativos.
============================================================================
"""
import os
import io
import csv
import re
import time
import math
import difflib
import logging
import unicodedata
import datetime as dt
from typing import Dict, Any, Optional

try:
    import requests  # type: ignore
except Exception:
    requests = None

log = logging.getLogger("stats_savant")

SAVANT_BASE = "https://baseballsavant.mlb.com"
TIMEOUT = max(5.0, float(os.environ.get("SAVANT_TIMEOUT", "20")))
_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 7200
_CACHE_TTL_FAIL = 300
_CACHE_MAX = 50
_MAX_FILAS_CSV = 5000

_SESSION = requests.Session() if requests is not None else None
if _SESSION is not None:
    _SESSION.headers.update({"User-Agent": "KromoScore-Savant/9.2"})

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
    "arizona diamondbacks": "ARI", "diamondbacks": "ARI", "d-backs": "ARI", "dbacks": "ARI",
    "san francisco giants": "SF", "giants": "SF",
    "athletics": "ATH", "oakland athletics": "ATH", "las vegas athletics": "ATH",
    "los angeles angels": "LAA", "la angels": "LAA", "angels": "LAA",
    "miami marlins": "MIA", "marlins": "MIA",
    "washington nationals": "WSH", "nationals": "WSH",
}

_ABBR_VALIDOS = set(MLB_TEAM_ABBR.values())


def _norm_equipo(nombre: str) -> str:
    txt = unicodedata.normalize("NFKD", str(nombre or "").strip().lower())
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    txt = re.sub(r"[\.\-_,]", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _get_cached(key: str) -> Optional[Any]:
    c = _CACHE.get(key)
    if not c:
        return None
    ttl = c.get("ttl", _CACHE_TTL)
    if (time.time() - c["ts"]) < ttl:
        log.debug("Cache hit %s", key)
        return c["data"]
    return None


def _set_cached(key: str, data: Any, ttl: Optional[int] = None):
    _CACHE[key] = {"ts": time.time(), "data": data, "ttl": ttl or _CACHE_TTL}
    if len(_CACHE) > _CACHE_MAX:
        viejo = sorted(_CACHE.items(), key=lambda x: x[1]["ts"])[0][0]
        _CACHE.pop(viejo, None)


def _abbr_equipo(nombre: str) -> Optional[str]:
    n = _norm_equipo(nombre)
    if not n:
        return None
    norm_map = {_norm_equipo(k): v for k, v in MLB_TEAM_ABBR.items()}
    if n in norm_map:
        return norm_map[n]
    if len(n) <= 4:
        up = n.upper()
        for abbr in _ABBR_VALIDOS:
            if abbr.upper() == up:
                return abbr
    candidatos = [
        (full, abbr)
        for full, abbr in norm_map.items()
        if len(full) >= 4 and (n in full or full in n)
    ]
    if candidatos:
        candidatos.sort(key=lambda x: abs(len(x[0]) - len(n)))
        return candidatos[0][1]
    if len(n) >= 4:
        mejor = None
        mejor_ratio = 0.0
        for full, abbr in norm_map.items():
            if len(full) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, n, full).ratio()
            if ratio > mejor_ratio:
                mejor_ratio = ratio
                mejor = abbr
        if mejor and mejor_ratio >= 0.65:
            return mejor
    return None


def _num_finito(val: Any) -> Optional[float]:
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def _http_get_csv(url: str, params: Dict[str, Any]) -> Optional[str]:
    if _SESSION is None:
        return None
    for intento in range(2):
        try:
            r = _SESSION.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(0.5 if intento == 0 else 1.5)
                continue
            if r.status_code != 200:
                log.warning(f"⚠️ Savant respondió {r.status_code}")
                return None
            content_type = (r.headers.get("content-type") or "").lower()
            if "csv" not in content_type and "text" not in content_type:
                log.warning(f"⚠️ Savant content-type inesperado: {content_type}")
                return None
            return r.text or ""
        except Exception as ex:
            log.warning(f"⚠️ Savant HTTP falló (intento {intento+1}): {ex}")
            if intento == 0:
                time.sleep(0.5)
                continue
            return None
    return None


def _parsear_csv_por_equipo(csv_text: str, field_map: Dict[str, str], weight_col: str = "pa") -> Dict[str, Dict[str, float]]:
    """
    Parsea CSV de Savant y devuelve dict {team: {field: weighted_avg}}.
    field_map: {csv_col: output_key}
    weight_col: columna de peso (pa), opcional. Si no existe, promedio simple.
    """
    por_equipo: Dict[str, Dict[str, list]] = {}
    weight_sum: Dict[str, float] = {}
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        for idx, row in enumerate(reader):
            if idx >= _MAX_FILAS_CSV:
                break
            team = (row.get("team") or "").strip().upper()
            if not team or team not in _ABBR_VALIDOS:
                continue
            w = _num_finito(row.get(weight_col))
            if w is None or w <= 0:
                w = 1.0
            weight_sum[team] = weight_sum.get(team, 0.0) + w
            bucket = por_equipo.setdefault(team, {k: [] for k in field_map.values()})
            for csv_col, out_key in field_map.items():
                val = _num_finito(row.get(csv_col))
                if val is not None:
                    bucket[out_key].append((val, w))
    except Exception as ex:
        log.warning(f"⚠️ Savant CSV parse falló: {ex}")
        return {}

    resultado: Dict[str, Dict[str, float]] = {}
    for team, bucket in por_equipo.items():
        out: Dict[str, float] = {}
        for out_key, items in bucket.items():
            if not items:
                continue
            wsum = sum(w for _, w in items)
            if wsum > 0:
                out[out_key] = round(sum(v * w for v, w in items) / wsum, 4)
        if out:
            resultado[team] = out
    return resultado


def obtener_leaderboard_bateo(year: Optional[int] = None) -> Dict[str, Dict[str, float]]:
    if requests is None:
        return {}
    anio_actual = dt.datetime.now().year
    if year is None:
        year = anio_actual
    try:
        year = int(year)
        if year < 2015 or year > anio_actual + 1:
            year = anio_actual
    except Exception:
        year = anio_actual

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
        "selections": "player_name,team,pa,woba,xwoba,barrel_batted_rate,hard_hit_percent",
    }
    csv_text = _http_get_csv(url, params)
    if csv_text is None:
        _set_cached(cache_key, {}, ttl=_CACHE_TTL_FAIL)
        return {}

    resultado = _parsear_csv_por_equipo(
        csv_text,
        field_map={
            "woba": "woba",
            "xwoba": "xwoba",
            "barrel_batted_rate": "barrel",
            "hard_hit_percent": "hard_hit",
        },
        weight_col="pa",
    )
    if resultado:
        log.info("Savant leaderboard bateo %s: %d equipos", year, len(resultado))
    else:
        log.warning("Savant leaderboard bateo %s vacío", year)
    _set_cached(cache_key, resultado, ttl=_CACHE_TTL if resultado else _CACHE_TTL_FAIL)
    return resultado


def obtener_leaderboard_pitcheo(year: Optional[int] = None) -> Dict[str, Dict[str, float]]:
    if requests is None:
        return {}
    anio_actual = dt.datetime.now().year
    if year is None:
        year = anio_actual
    try:
        year = int(year)
        if year < 2015 or year > anio_actual + 1:
            year = anio_actual
    except Exception:
        year = anio_actual

    cache_key = f"savant_pitcheo_{year}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    url = f"{SAVANT_BASE}/leaderboard/custom"
    params = {
        "year": year,
        "type": "pitcher",
        "csv": "true",
        "min": "50",
        "selections": "player_name,team,pa,k_percent,bb_percent,xfip,whiff_percent",
    }
    csv_text = _http_get_csv(url, params)
    if csv_text is None:
        _set_cached(cache_key, {}, ttl=_CACHE_TTL_FAIL)
        return {}

    resultado = _parsear_csv_por_equipo(
        csv_text,
        field_map={
            "k_percent": "k_pct",
            "bb_percent": "bb_pct",
            "xfip": "xfip",
            "whiff_percent": "whiff_pct",
        },
        weight_col="pa",
    )
    if resultado:
        log.info("Savant leaderboard pitcheo %s: %d equipos", year, len(resultado))
    else:
        log.warning("Savant leaderboard pitcheo %s vacío", year)
    _set_cached(cache_key, resultado, ttl=_CACHE_TTL if resultado else _CACHE_TTL_FAIL)
    return resultado


def obtener_stats_equipo_mlb(equipo: str, year: Optional[int] = None) -> Dict[str, Any]:
    abbr = _abbr_equipo(equipo)
    if not abbr:
        log.debug("Savant: abbr no encontrada para '%s'", equipo)
        return {}
    return obtener_leaderboard_bateo(year).get(abbr, {})


def obtener_stats_pitcher_mlb(equipo: str, year: Optional[int] = None) -> Dict[str, Any]:
    abbr = _abbr_equipo(equipo)
    if not abbr:
        return {}
    return obtener_leaderboard_pitcheo(year).get(abbr, {})


def obtener_stats_partido_mlb(local: str, visitante: str, year: Optional[int] = None) -> Dict[str, Any]:
    st_l = obtener_stats_equipo_mlb(local, year)
    st_v = obtener_stats_equipo_mlb(visitante, year)
    pit_l = obtener_stats_pitcher_mlb(local, year)
    pit_v = obtener_stats_pitcher_mlb(visitante, year)

    if not st_l and not st_v and not pit_l and not pit_v:
        return {}

    comparativa_bateo: Dict[str, float] = {}
    for k in ("woba", "xwoba", "barrel", "hard_hit"):
        fl = _num_finito(st_l.get(k)) if k in st_l else None
        fv = _num_finito(st_v.get(k)) if k in st_v else None
        if fl is not None and fv is not None:
            diff = round(fl - fv, 4)
            comparativa_bateo[k] = diff
            if abs(fv) > 0.0001:
                comparativa_bateo[f"{k}_diff_pct"] = round((diff / abs(fv)) * 100.0, 2)

    comparativa_pitcheo: Dict[str, float] = {}
    for k in ("k_pct", "bb_pct", "xfip", "whiff_pct"):
        fl = _num_finito(pit_l.get(k)) if k in pit_l else None
        fv = _num_finito(pit_v.get(k)) if k in pit_v else None
        if fl is not None and fv is not None:
            comparativa_pitcheo[k] = round(fl - fv, 4)

    out: Dict[str, Any] = {}
    if st_l or st_v:
        out["local"] = st_l
        out["visitante"] = st_v
        out["comparativa_diff"] = comparativa_bateo
    if pit_l or pit_v:
        out["pitching"] = {
            "local": pit_l,
            "visitante": pit_v,
            "comparativa_diff": comparativa_pitcheo,
        }
    return out
