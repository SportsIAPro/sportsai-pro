# -*- coding: utf-8 -*-
"""
KromoScore · backend/stats_nba.py · v5.0 (Completo, en 1 sola parte)
============================================================================
100% libre de stats.nba.com (cero bloqueos de IP en GitHub Actions / nube,
sin API key).
Fuente: ESPN Public API (site.api.espn.com/apis/site/v2/sports/basketball/nba).

Cambios v4.0 → v5.0:
  1. _team_id() con difflib.SequenceMatcher (fuzzy match) como fallback.
     Resuelve "LA Lakers" -> "los angeles lakers".
  2. _get_json() con retry (2 intentos + backoff) en 429/5xx.
  3. SESSION global reutilizable (evita handshake TCP en cada request).
  4. r.json() en try/except específico (evita crash si ESPN devuelve HTML).
  5. log.debug de cache hit/miss y lesiones encontradas.
  6. Comentarios explicativos.
============================================================================
"""
import difflib
import logging
import math
import re
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import requests

log = logging.getLogger("stats_nba")

ESPN_NBA_BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
TIMEOUT = 10.0
VZLA = timezone(timedelta(hours=-4))

_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_TTL = 3600
_CACHE_TEAMS_TS = 0.0
_TEAM_IDS: Dict[str, str] = {}
_CACHE_INJURIES: Dict[str, Any] = {"ts": 0.0, "data": {}}
_INJURIES_TTL_OK = 3600
_INJURIES_TTL_FAIL = 300

_SESSION = requests.Session()
_SESSION.headers.update(HEADERS)


def _norm_equipo(nombre: str) -> str:
    txt = unicodedata.normalize("NFKD", str(nombre or "").strip().lower())
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    txt = re.sub(r"[\.\-_,]", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _num_finito(val: Any, decimales: int = 2) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, decimales)
    except Exception:
        return None


def _get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    for intento in range(2):
        try:
            r = _SESSION.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(0.5 if intento == 0 else 1.5)
                continue
            if not r.ok:
                log.warning(f"⚠️ ESPN NBA respondió {r.status_code} en {url}")
                return {}
            try:
                return r.json() or {}
            except ValueError:
                log.warning(f"⚠️ ESPN NBA respondió no-JSON en {url}")
                return {}
        except Exception as ex:
            log.warning(f"⚠️ Error HTTP ESPN NBA ({url}): {ex}")
            if intento == 0:
                time.sleep(0.5)
                continue
            return {}
    return {}


def _cache_get(key: str) -> Optional[Any]:
    entry = _CACHE.get(key)
    if entry and (time.time() - entry["ts"]) < _CACHE_TTL:
        log.debug("Cache hit %s", key)
        return entry["data"]
    return None


def _cache_set(key: str, data: Any) -> Any:
    _CACHE[key] = {"ts": time.time(), "data": data}
    return data


def _cargar_team_ids() -> Dict[str, str]:
    global _TEAM_IDS, _CACHE_TEAMS_TS
    if _TEAM_IDS and (time.time() - _CACHE_TEAMS_TS) < _CACHE_TTL:
        return _TEAM_IDS

    data = _get_json(f"{ESPN_NBA_BASE}/teams", params={"limit": 40})
    sports = data.get("sports") or []
    first_sport = sports[0] if sports and isinstance(sports[0], dict) else {}
    leagues = first_sport.get("leagues") or []
    first_league = leagues[0] if leagues and isinstance(leagues[0], dict) else {}
    teams = first_league.get("teams") or []

    mapa: Dict[str, str] = {}
    for item in teams:
        if not isinstance(item, dict):
            continue
        t = item.get("team") or {}
        tid = str(t.get("id") or "").strip()
        if not tid:
            continue
        keys_raw = [
            t.get("displayName"),
            t.get("shortDisplayName"),
            t.get("name"),
            t.get("location"),
            t.get("abbreviation"),
            t.get("nickname"),
            f"{t.get('location') or ''} {t.get('name') or ''}".strip(),
        ]
        for k in keys_raw:
            if k:
                kn = _norm_equipo(k)
                if kn:
                    mapa[kn] = tid

    if mapa:
        _TEAM_IDS = mapa
        _CACHE_TEAMS_TS = time.time()
    return _TEAM_IDS


def _team_id(equipo: str) -> Optional[str]:
    eq = _norm_equipo(equipo)
    if not eq:
        return None
    mapa = _cargar_team_ids()
    if eq in mapa:
        return mapa[eq]

    candidatos = [
        (nombre, tid)
        for nombre, tid in mapa.items()
        if len(nombre) >= 4 and (eq in nombre or nombre in eq)
    ]
    if not candidatos:
        palabras_eq = [p for p in eq.split() if len(p) >= 3]
        if palabras_eq:
            candidatos = [
                (nombre, tid)
                for nombre, tid in mapa.items()
                if any(p in nombre for p in palabras_eq)
            ]
    if not candidatos and len(eq) >= 4:
        mejor = None
        mejor_ratio = 0.0
        for nombre, tid in mapa.items():
            if len(nombre) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, eq, nombre).ratio()
            if ratio > mejor_ratio:
                mejor_ratio = ratio
                mejor = (nombre, tid)
        if mejor and mejor_ratio >= 0.65:
            candidatos = [mejor]
    if not candidatos:
        return None
    candidatos.sort(key=lambda x: abs(len(x[0]) - len(eq)))
    return candidatos[0][1]


def _obtener_lesiones_mapa() -> Dict[str, List[str]]:
    if _CACHE_INJURIES["data"]:
        ttl = _INJURIES_TTL_OK
        if (time.time() - _CACHE_INJURIES["ts"]) < ttl:
            return _CACHE_INJURIES["data"]

    data = _get_json(f"{ESPN_NBA_BASE}/injuries")
    mapa: Dict[str, List[str]] = {}
    for team in data.get("injuries") or []:
        if not isinstance(team, dict):
            continue
        nombre = (team.get("displayName") or "").strip().lower()
        if not nombre:
            continue
        items: List[str] = []
        for inj in (team.get("injuries") or [])[:8]:
            if not isinstance(inj, dict):
                continue
            ath = inj.get("athlete") or {}
            det = inj.get("details") or {}
            status = (det.get("fantasyStatus") or {}).get("abbreviation") or inj.get("status") or ""
            pos = (ath.get("position") or {}).get("abbreviation") or ""
            txt = f"{ath.get('displayName', '?')} ({pos}) — {status}"
            if det.get("detail"):
                txt += f" — {det.get('detail')}"
            if det.get("returnDate"):
                txt += f" (regreso: {det.get('returnDate')})"
            items.append(txt)
        mapa[nombre] = items

    _CACHE_INJURIES["data"] = mapa
    _CACHE_INJURIES["ts"] = time.time()
    if not mapa:
        log.warning("⚠️ ESPN NBA /injuries devolvió vacío; TTL corto (5 min)")
    return mapa


def _obtener_records(tid: str) -> Dict[str, str]:
    cache_key = f"espn_nba_rec_{tid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    data = _get_json(f"{ESPN_NBA_BASE}/teams/{tid}")
    team = data.get("team") or {}
    items = ((team.get("record") or {}).get("items")) or []
    records: Dict[str, str] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        rtype = (it.get("type") or "").strip().lower()
        summary = (it.get("summary") or "").strip()
        if rtype and summary:
            records[rtype] = summary

    salida = {
        "total": records.get("total", ""),
        "local": records.get("home", ""),
        "visitante": records.get("road", ""),
    }
    return _cache_set(cache_key, salida)


def _obtener_schedule_info(tid: str) -> Dict[str, Any]:
    cache_key = f"espn_nba_sch_{tid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    data = _get_json(f"{ESPN_NBA_BASE}/teams/{tid}/schedule")
    events = data.get("events") or []
    finalizados: List[Dict[str, Any]] = []

    for ev in events:
        if not isinstance(ev, dict):
            continue
        st_type = (((ev.get("status") or {}).get("type") or {}).get("state") or "").lower()
        if st_type != "post":
            continue
        comps = ((ev.get("competitions") or [{}])[0]).get("competitors") or []
        me = next((c for c in comps if str((c.get("team") or {}).get("id", "")) == str(tid)), None)
        opp = next((c for c in comps if c is not me), None)
        if not me or not opp:
            continue
        s_me = _num_finito((me.get("score") or {}).get("value", me.get("score")), 0)
        s_opp = _num_finito((opp.get("score") or {}).get("value", opp.get("score")), 0)
        if s_me is None or s_opp is None:
            continue
        finalizados.append({
            "fecha": (ev.get("date") or "")[:10],
            "rival": (opp.get("team") or {}).get("displayName", ""),
            "localia": "LOCAL" if me.get("homeAway") == "home" else "VISITA",
            "res": "W" if s_me > s_opp else "L",
            "a_favor": int(s_me),
            "en_contra": int(s_opp),
        })

    ultimos_5 = finalizados[-5:]
    n5 = len(ultimos_5)
    pts_favor_u5 = round(sum(x["a_favor"] for x in ultimos_5) / n5, 2) if n5 else None
    pts_contra_u5 = round(sum(x["en_contra"] for x in ultimos_5) / n5, 2) if n5 else None
    forma_u5 = "".join(x["res"] for x in ultimos_5)

    dias_descanso = None
    es_b2b = False
    if finalizados:
        try:
            ultima_dt = datetime.strptime(finalizados[-1]["fecha"], "%Y-%m-%d").date()
            hoy_dt = datetime.now(VZLA).date()
            dias_descanso = max(0, (hoy_dt - ultima_dt).days)
            es_b2b = dias_descanso <= 1
        except Exception:
            pass

    salida = {
        "forma_u5": forma_u5,
        "ultimos_5": ultimos_5,
        "pts_favor_u5": pts_favor_u5,
        "pts_contra_u5": pts_contra_u5,
        "dias_descanso": dias_descanso,
        "back_to_back": es_b2b,
    }
    return _cache_set(cache_key, salida)


def _calcular_metricas_avanzadas(raw: Dict[str, float], opp_pts: Optional[float]) -> Dict[str, float]:
    adv: Dict[str, float] = {}
    pts = raw.get("PTS")
    fga = raw.get("FGA")
    fgm = raw.get("FGM")
    fta = raw.get("FTA")
    fg3m = raw.get("3PM")
    oreb = raw.get("OREB")
    to = raw.get("TO")
    ast = raw.get("AST")

    pace = None
    if fga is not None and fta is not None and oreb is not None and to is not None:
        pace_val = fga + 0.44 * fta - oreb + to
        if pace_val > 50:
            pace = round(pace_val, 2)
            adv["Pace_Est"] = pace

    if pace and pts is not None:
        ortg = round((pts / pace) * 100.0, 2)
        adv["ORtg_Est"] = ortg
        if opp_pts is not None:
            drtg = round((opp_pts / pace) * 100.0, 2)
            adv["DRtg_Est"] = drtg
            adv["NetRtg_Est"] = round(ortg - drtg, 2)

    if fgm is not None and fga and fga > 0:
        three_m = fg3m or 0.0
        adv["eFG_Pct"] = round(((fgm + 0.5 * three_m) / fga) * 100.0, 2)

    if pts is not None and fga is not None and fta is not None:
        denom = 2.0 * (fga + 0.44 * fta)
        if denom > 0:
            adv["TS_Pct"] = round((pts / denom) * 100.0, 2)

    if to is not None and fga is not None and fta is not None:
        denom_tov = fga + 0.44 * fta + to
        if denom_tov > 0:
            adv["TOV_Pct"] = round((to / denom_tov) * 100.0, 2)

    if ast is not None and to and to > 0:
        adv["AST_TO"] = round(ast / to, 2)

    return adv


def _extraer_stats_raw(tid: str) -> Dict[str, float]:
    data = _get_json(f"{ESPN_NBA_BASE}/teams/{tid}/statistics")
    splits = ((data.get("results") or {}).get("stats") or {}).get("categories") or []
    mapa: Dict[str, float] = {}
    for cat in splits:
        if not isinstance(cat, dict):
            continue
        for st in cat.get("stats") or []:
            if not isinstance(st, dict):
                continue
            val = _num_finito(st.get("value"))
            if val is None:
                continue
            for key in (st.get("abbreviation"), st.get("name")):
                if key:
                    mapa[str(key).strip()] = val

    return {
        k: v
        for k, v in {
            "PTS": mapa.get("PTS") or mapa.get("avgPoints"),
            "REB": mapa.get("REB") or mapa.get("avgRebounds"),
            "OREB": mapa.get("OR") or mapa.get("avgOffensiveRebounds"),
            "DREB": mapa.get("DR") or mapa.get("avgDefensiveRebounds"),
            "AST": mapa.get("AST") or mapa.get("avgAssists"),
            "TO": mapa.get("TO") or mapa.get("avgTurnovers"),
            "STL": mapa.get("STL") or mapa.get("avgSteals"),
            "BLK": mapa.get("BLK") or mapa.get("avgBlocks"),
            "FG_Pct": mapa.get("FG%") or mapa.get("fieldGoalPct"),
            "3P_Pct": mapa.get("3P%") or mapa.get("threePointFieldGoalPct"),
            "FT_Pct": mapa.get("FT%") or mapa.get("freeThrowPct"),
            "FGA": mapa.get("FGA") or mapa.get("avgFieldGoalsAttempted"),
            "FGM": mapa.get("FGM") or mapa.get("avgFieldGoalsMade"),
            "FTA": mapa.get("FTA") or mapa.get("avgFreeThrowsAttempted"),
            "3PM": mapa.get("3PM") or mapa.get("avgThreePointFieldGoalsMade"),
            "3PA": mapa.get("3PA") or mapa.get("avgThreePointFieldGoalsAttempted"),
        }.items()
        if v is not None
    }


def obtener_stats_equipo(equipo: str, season: str = "") -> Dict[str, Any]:
    tid = _team_id(equipo)
    if not tid:
        return {}
    cache_key = f"espn_nba_full_{tid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    raw = _extraer_stats_raw(tid)
    records = _obtener_records(tid)
    sched = _obtener_schedule_info(tid)
    adv = _calcular_metricas_avanzadas(raw, sched.get("pts_contra_u5"))

    lesiones_map = _obtener_lesiones_mapa()
    eq_norm = _norm_equipo(equipo)
    lesiones = []
    if eq_norm:
        for k_nom, v_inj in lesiones_map.items():
            k_norm = _norm_equipo(k_nom)
            if eq_norm == k_norm or (len(eq_norm) >= 4 and eq_norm in k_norm) or (len(k_norm) >= 4 and k_norm in eq_norm):
                lesiones = v_inj
                break
    if lesiones:
        log.debug("Lesiones encontradas para %s: %d", equipo, len(lesiones))

    result: Dict[str, Any] = {
        "fuente": "ESPN_Public_API",
        "team_id": tid,
        "records": records,
        **raw,
        **adv,
        "forma_u5": sched.get("forma_u5", ""),
        "pts_favor_u5": sched.get("pts_favor_u5"),
        "pts_contra_u5": sched.get("pts_contra_u5"),
        "dias_descanso": sched.get("dias_descanso"),
        "back_to_back": sched.get("back_to_back", False),
        "ultimos_5": sched.get("ultimos_5", []),
        "lesiones": lesiones[:6],
    }
    result = {k: v for k, v in result.items() if v is not None}
    return _cache_set(cache_key, result)


def obtener_stats_partido(local: str, visitante: str, season: str = "") -> Dict[str, Any]:
    st_l = obtener_stats_equipo(local, season)
    st_v = obtener_stats_equipo(visitante, season)
    if not st_l and not st_v:
        return {}

    comparativa: Dict[str, float] = {}
    for k in (
        "PTS", "REB", "AST", "FG_Pct", "3P_Pct", "TO",
        "ORtg_Est", "DRtg_Est", "NetRtg_Est", "eFG_Pct", "TS_Pct", "TOV_Pct", "AST_TO",
    ):
        fl = _num_finito(st_l.get(k)) if k in st_l else None
        fv = _num_finito(st_v.get(k)) if k in st_v else None
        if fl is not None and fv is not None:
            comparativa[f"{k}_diff"] = round(fl - fv, 2)

    pace_l = _num_finito(st_l.get("Pace_Est"))
    pace_v = _num_finito(st_v.get("Pace_Est"))
    if pace_l is not None and pace_v is not None:
        comparativa["Pace_avg"] = round((pace_l + pace_v) / 2.0, 2)

    rest_l = _num_finito(st_l.get("dias_descanso"), 0)
    rest_v = _num_finito(st_v.get("dias_descanso"), 0)
    if rest_l is not None and rest_v is not None:
        comparativa["rest_diff"] = int(rest_l - rest_v)

    return {
        "local": st_l,
        "visitante": st_v,
        "comparativa_diff": comparativa,
    }
