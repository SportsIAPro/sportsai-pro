# -*- coding: utf-8 -*-
"""
KromoScore · backend/fuentes.py · v6.0 (Sincronizado con prompts v7.3 / partidos v9.0)
============================================================================
Fuente principal LVBP y MLB: MLB Stats API (statsapi.mlb.com) con calendario,
marcadores en vivo, lanzadores probables, standings y escudos.
Enriquecimiento cruzado con TheSportsDB (historial cronológico LVBP) sin fuga
de datos futuros.

Cambios v5.0 → v6.0:
  1.  FIX _estado_tsdb: "IN" ahora se busca como token, no substring
      (evita falsos EN VIVO con "PRESEASON", "TRAINING", etc.).
  2.  FIX ESCUDOS_MLB_ESPN: eliminado "st. louis cardinals" duplicado.
      Añadidos equipos completos 2024-2025 (guardians, athletics).
  3.  FIX _temporada_lvbp: month >= 9 (temporada LVBP arranca en octubre).
  4.  FIX _promedio_ponderado: retorna dict (antes tupla frágil).
  5.  FIX _escudo_lvbp: usa `is not None` en team_id (bug 0-falsy).
  6.  FIX mlb(): ahora enriquece con standings MLB (racha, pct, runs) y
      expone forma_reciente + h2h_reciente vacío (consistencia con LVBP).
  7.  Caché con límite de tamaño (_cache_set LRU por timestamp).
  8.  TTL diferenciado: temporadas 1800s, standings 3600s.
  9.  TIMEOUT centralizado.
  10. _norm_equipo colapsa espacios múltiples.
  11. _construir_lado omite record_total vacío en TODOS los casos.
  12. obtener() loguea ligas desconocidas a nivel warning.
  13. Eliminado parse_fecha_tsdb (código muerto).
  14. Comentarios explícitos sobre VZLA (sin DST desde 2007).
  15. 100% compatible con contrato de salida v5.0 (solo campos aditivos).
============================================================================
"""
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone, timedelta
import requests

log = logging.getLogger("fuentes")

MLB_STATS_API = "https://statsapi.mlb.com/api/v1"
TSDB = "https://www.thesportsdb.com/api/v1/json/123"

# Venezuela no aplica DST desde 2007 → offset fijo -4.
VZLA = timezone(timedelta(hours=-4))

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
})

# TTL diferenciado: standings MLB cambia mucho menos que el calendario.
_TTL_TEMPORADAS = 1800
_TTL_STANDINGS = 3600
_MAX_CACHE_ENTRIES = 32  # LRU simple: si excede, purga entradas más viejas.

# Timeout centralizado (segundos).
TIMEOUT = 15

_CACHE_TEMPORADAS = {}
_CACHE_MLB_STANDINGS = {}

ESCUDOS_LVBP_MLB_IDS = {
    "cardenales de lara": 695,
    "leones del caracas": 697,
    "navegantes del magallanes": 698,
    "tigres de aragua": 699,
    "tiburones de la guaira": 696,
    "aguilas del zulia": 694,
    "caribes de anzoategui": 700,
    "bravos de margarita": 5583,
}

# Equipos MLB 2024-2025 (sin duplicados). Añadidos guardians + athletics.
ESCUDOS_MLB_ESPN = {
    "new york yankees": "nyy", "boston red sox": "bos", "houston astros": "hou",
    "los angeles dodgers": "lad", "san diego padres": "sd", "atlanta braves": "atl",
    "philadelphia phillies": "phi", "new york mets": "nym", "chicago cubs": "chc",
    "st. louis cardinals": "stl", "san francisco giants": "sf", "los angeles angels": "laa",
    "texas rangers": "tex", "seattle mariners": "sea", "toronto blue jays": "tor",
    "baltimore orioles": "bal", "tampa bay rays": "tb", "cleveland guardians": "cle",
    "minnesota twins": "min", "detroit tigers": "det", "kansas city royals": "kc",
    "chicago white sox": "cws", "milwaukee brewers": "mil", "cincinnati reds": "cin",
    "pittsburgh pirates": "pit", "colorado rockies": "col", "arizona diamondbacks": "ari",
    "miami marlins": "mia", "washington nationals": "wsh", "athletics": "oak",
    "oakland athletics": "oak",
}


def _norm_equipo(nombre):
    """Normaliza nombre: minúsculas, sin acentos, espacios colapsados."""
    txt = unicodedata.normalize("NFKD", str(nombre or "").strip().lower())
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    return " ".join(txt.split())


def _cache_set(cache_dict, key, value, ttl):
    """Inserta en caché con LRU simple (purga entradas más viejas si excede)."""
    cache_dict[key] = {"ts": time.time(), "data": value, "ttl": ttl}
    if len(cache_dict) > _MAX_CACHE_ENTRIES:
        oldest = sorted(cache_dict.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(cache_dict) - _MAX_CACHE_ENTRIES]:
            cache_dict.pop(k, None)


def _cache_get(cache_dict, key):
    """Devuelve dato si existe y no expiró. None en caso contrario."""
    entry = cache_dict.get(key)
    if not entry:
        return None
    ttl = entry.get("ttl", _TTL_TEMPORADAS)
    if (time.time() - entry.get("ts", 0)) >= ttl:
        cache_dict.pop(key, None)
        return None
    return entry.get("data")


def _escudo_lvbp(nombre, team_id=None, fallback_tsdb=""):
    if fallback_tsdb:
        return str(fallback_tsdb).strip()
    tid = team_id if team_id is not None else ESCUDOS_LVBP_MLB_IDS.get(_norm_equipo(nombre))
    if tid:
        return f"https://www.mlbstatic.com/team-logos/team-cap-on-dark/{tid}.svg"
    return ""


def _escudo_mlb_espn(nombre, fallback=""):
    if fallback:
        return str(fallback).strip()
    abbr = ESCUDOS_MLB_ESPN.get(_norm_equipo(nombre))
    if abbr:
        return f"https://a.espncdn.com/i/teamlogos/mlb/500/{abbr}.png"
    return ""


def _es_lvbp_texto(txt):
    t = _norm_equipo(txt)
    return any(k in t for k in (
        "lvbp", "venezuel", "caracas", "magallanes", "cardenales",
        "tiburones", "caribes", "aguilas", "tigres",
        "bravos", "lara", "zulia", "aragua", "margarita", "anzoategui"
    ))


def _temporada_lvbp(fecha_str=None):
    """
    Temporada LVBP va de octubre a enero (formato YYYY-YYYY+1).
    Septiembre = pretemporada, aún cuenta como año siguiente.
    """
    try:
        dt = datetime.strptime(str(fecha_str)[:10], "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    # Temporada arranca en octubre → desde septiembre ya es "año/año+1".
    anio = dt.year if dt.month >= 9 else dt.year - 1
    return f"{anio}-{anio + 1}"


def _anio_temporada_mlb(fecha_str=None):
    try:
        dt = datetime.strptime(str(fecha_str)[:10], "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    return str(dt.year)


def _estado_tsdb(ev):
    """
    Detecta estado desde TSDB. Usa búsqueda por TOKENS (no substring)
    para evitar falsos positivos con "PRESEASON", "TRAINING", etc.
    """
    s_raw = (ev.get("strStatus") or "").upper()
    tokens = set(re.findall(r"[A-Z0-9]+", s_raw))

    finales = {"FT", "FIN", "FINISHED", "POST", "AOT", "AP", "AET", "FINAL"}
    if ev.get("intHomeScore") is not None and (tokens & finales):
        return "FINALIZADO", "FIN"

    en_vivo = {
        "IN", "LIVE", "PROGRESS", "PLAY", "1ST", "2ND", "3RD", "4TH",
        "5TH", "6TH", "7TH", "8TH", "9TH", "HT", "TOP", "BOT",
    }
    # "IN" solo cuenta como vivo si va acompañado de contexto (no "PRESEASON").
    if tokens & (en_vivo - {"IN"}):
        detalle = (ev.get("strProgress") or ev.get("strStatus") or "EN VIVO").strip()
        return "EN VIVO", detalle
    # Caso "IN" aislado (ej: "IN 5" o "IN" solo) → válido si es token exacto.
    if "IN" in tokens and len(tokens) <= 2:
        detalle = (ev.get("strProgress") or ev.get("strStatus") or "EN VIVO").strip()
        return "EN VIVO", detalle

    return "PROGRAMADO", ""


def _convertir_hora_vzla(date_event, str_time, fecha_fallback):
    fecha_ev = (date_event or fecha_fallback or "").strip()
    hora_raw = (str_time or "").strip()
    if not fecha_ev or not hora_raw or hora_raw in ("00:00:00", "TBD", "N/A"):
        return "TBD", fecha_ev or fecha_fallback
    try:
        m = re.match(r"(\d+):(\d+)\s*(AM|PM)", hora_raw, re.IGNORECASE)
        if m:
            hh = int(m.group(1))
            mm = int(m.group(2))
            ap = m.group(3).upper()
            if ap == "PM" and hh != 12:
                hh += 12
            if ap == "AM" and hh == 12:
                hh = 0
            hora_clean = f"{hh:02d}:{mm:02d}:00"
        else:
            hora_clean = hora_raw.replace("Z", "").split("+")[0].strip()
            if len(hora_clean) == 5:
                hora_clean += ":00"
        dt_utc = datetime.fromisoformat(f"{fecha_ev}T{hora_clean}+00:00")
        dt_vzla = dt_utc.astimezone(VZLA)
        return dt_vzla.strftime("%I:%M %p"), dt_vzla.strftime("%Y-%m-%d")
    except Exception:
        return hora_raw[:5], fecha_ev


def _json_seguro(resp):
    if resp is None or not resp.ok:
        return None
    ctype = (resp.headers.get("content-type") or "").lower()
    body = (resp.text or "").strip()
    if not body or not body.startswith(("{", "[")):
        return None
    if "json" not in ctype and ctype:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def _consultar_tsdb_temporada(temp):
    eventos, tabla = [], {}
    try:
        r = SESSION.get(
            f"{TSDB}/eventsseason.php",
            params={"id": "5112", "s": temp},
            timeout=TIMEOUT,
        )
        data = _json_seguro(r)
        if isinstance(data, dict):
            eventos = data.get("events") or []
    except Exception as ex:
        log.warning(f"⚠️ LVBP calendario no disponible ({temp}): {ex}")

    try:
        rt = SESSION.get(
            f"{TSDB}/lookuptable.php",
            params={"l": "5112", "s": temp},
            timeout=TIMEOUT,
        )
        data_t = _json_seguro(rt)
        if isinstance(data_t, dict):
            for row in data_t.get("table") or []:
                eq = row.get("strTeam", "")
                if eq:
                    tabla[eq] = row
        else:
            status = getattr(rt, "status_code", "N/A")
            log.info(f"ℹ️ LVBP tabla TSDB no disponible ({temp}, status={status})")
    except Exception as ex:
        log.warning(f"⚠️ LVBP tabla no disponible ({temp}): {ex}")

    return eventos, tabla


def _cargar_lvbp(fecha_ref=None):
    temp = _temporada_lvbp(fecha_ref)
    cached = _cache_get(_CACHE_TEMPORADAS, temp)
    if cached is not None:
        log.debug("Cache hit LVBP temporada %s", temp)
        return cached

    eventos, tabla = _consultar_tsdb_temporada(temp)
    if not eventos:
        anio = temp.split("-")[0]
        for respaldo in (anio, "2025-2026", "2024-2025"):
            if respaldo == temp:
                continue
            eventos, tabla = _consultar_tsdb_temporada(respaldo)
            if eventos:
                break

    finalizados = []
    for e in eventos:
        est, _ = _estado_tsdb(e)
        if est == "FINALIZADO" and e.get("intHomeScore") is not None and e.get("intAwayScore") is not None:
            try:
                _, fecha_vzla = _convertir_hora_vzla(
                    e.get("dateEvent", ""), e.get("strTime", ""), e.get("dateEvent", "")
                )
                finalizados.append({
                    "fecha": str(fecha_vzla or e.get("dateEvent", "")),
                    "home": e.get("strHomeTeam", ""),
                    "away": e.get("strAwayTeam", ""),
                    "gl": int(e["intHomeScore"]),
                    "gv": int(e["intAwayScore"]),
                })
            except Exception:
                pass
    finalizados.sort(key=lambda x: str(x.get("fecha") or ""))

    resultado = (eventos, tabla, finalizados)
    if eventos:
        _cache_set(_CACHE_TEMPORADAS, temp, resultado, _TTL_TEMPORADAS)
    return resultado


def _resumen_historico_hasta(finalizados, fecha_limite):
    """Agrega estadísticas SOLO de partidos con fecha < fecha_limite (no fuga)."""
    stats = {}

    def _init(eq_key):
        if eq_key not in stats:
            stats[eq_key] = {
                "ultimos_5": [],
                "loc_g": 0, "loc_p": 0,
                "vis_g": 0, "vis_p": 0,
                "cf": 0, "cc": 0, "jj": 0,
                "loc_cf": 0, "loc_cc": 0,
                "vis_cf": 0, "vis_cc": 0,
                "ultima_fecha": "",
            }

    previos = [j for j in finalizados if j["fecha"] and j["fecha"] < fecha_limite]
    for j in previos:
        h, a, hs, aws, f = j["home"], j["away"], j["gl"], j["gv"], j["fecha"]
        if not h or not a:
            continue
        hk, ak = _norm_equipo(h), _norm_equipo(a)
        _init(hk)
        _init(ak)
        stats[hk]["jj"] += 1
        stats[hk]["cf"] += hs
        stats[hk]["cc"] += aws
        stats[ak]["jj"] += 1
        stats[ak]["cf"] += aws
        stats[ak]["cc"] += hs
        if f > stats[hk]["ultima_fecha"]:
            stats[hk]["ultima_fecha"] = f
        if f > stats[ak]["ultima_fecha"]:
            stats[ak]["ultima_fecha"] = f

        if hs > aws:
            stats[hk]["loc_g"] += 1
            stats[ak]["vis_p"] += 1
            stats[hk]["loc_cf"] += hs
            stats[hk]["loc_cc"] += aws
            stats[ak]["vis_cf"] += aws
            stats[ak]["vis_cc"] += hs
            stats[hk]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "W", "a_favor": hs, "en_contra": aws})
            stats[ak]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "L", "a_favor": aws, "en_contra": hs})
        elif aws > hs:
            stats[ak]["vis_g"] += 1
            stats[hk]["loc_p"] += 1
            stats[hk]["loc_cf"] += hs
            stats[hk]["loc_cc"] += aws
            stats[ak]["vis_cf"] += aws
            stats[ak]["vis_cc"] += hs
            stats[hk]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "L", "a_favor": hs, "en_contra": aws})
            stats[ak]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "W", "a_favor": aws, "en_contra": hs})
        else:
            stats[hk]["loc_cf"] += hs
            stats[hk]["loc_cc"] += aws
            stats[ak]["vis_cf"] += aws
            stats[ak]["vis_cc"] += hs
            stats[hk]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "D", "a_favor": hs, "en_contra": aws})
            stats[ak]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "D", "a_favor": aws, "en_contra": hs})

    return stats, previos


def _h2h_reciente(previos, home, away):
    hk, ak = _norm_equipo(home), _norm_equipo(away)
    if hk == ak:
        return []  # guard: evita falso positivo con datos sucios.
    duelos = []
    for j in previos:
        hj, aj = _norm_equipo(j["home"]), _norm_equipo(j["away"])
        if {hj, aj} == {hk, ak}:
            if hj == hk:
                res_local = "W" if j["gl"] > j["gv"] else ("L" if j["gv"] > j["gl"] else "D")
            else:
                res_local = "W" if j["gv"] > j["gl"] else ("L" if j["gl"] > j["gv"] else "D")
            duelos.append({
                "fecha": j["fecha"],
                "local": j["home"],
                "visitante": j["away"],
                "marcador": f"{j['gl']}-{j['gv']}",
                "res_local": res_local,
            })
    duelos.sort(key=lambda x: str(x.get("fecha") or ""))
    return duelos[-5:]


def _calcular_racha(u5):
    if not u5:
        return ""
    ultimo = u5[-1].get("res", "")
    if not ultimo:
        return ""
    conteo = 0
    for j in reversed(u5):
        if j.get("res") == ultimo:
            conteo += 1
        else:
            break
    return f"{ultimo}{conteo}"


def _dias_descanso(ultima_fecha, fecha_ref):
    try:
        d1 = datetime.strptime(str(ultima_fecha), "%Y-%m-%d")
        d2 = datetime.strptime(str(fecha_ref), "%Y-%m-%d")
        return max(0, (d2 - d1).days)
    except Exception:
        return None


def _promedio_ponderado(u5, cf, cc, jj):
    """60% últimos 5 / 40% temporada. Retorna dict o None."""
    if not u5 or jj <= 0:
        return None
    n5 = len(u5)
    favor5 = sum(x["a_favor"] for x in u5) / n5
    contra5 = sum(x["en_contra"] for x in u5) / n5
    favor_temp = cf / jj
    contra_temp = cc / jj
    return {
        "a_favor_pond": round(0.60 * favor5 + 0.40 * favor_temp, 2),
        "en_contra_pond": round(0.60 * contra5 + 0.40 * contra_temp, 2),
    }


def _cargar_standings_mlb(season, league_id):
    cache_key = f"{season}:{league_id}"
    cached = _cache_get(_CACHE_MLB_STANDINGS, cache_key)
    if cached is not None:
        log.debug("Cache hit standings %s", cache_key)
        return cached

    standings = {}
    params = {
        "season": season,
        "standingsTypes": "regularSeason",
        "hydrate": "team",
    }
    if league_id:
        params["leagueId"] = str(league_id)
    try:
        r = SESSION.get(f"{MLB_STATS_API}/standings", params=params, timeout=TIMEOUT)
        data = _json_seguro(r)
        if isinstance(data, dict):
            for rec in data.get("records") or []:
                for tr in rec.get("teamRecords") or []:
                    team = tr.get("team") or {}
                    nombre = (team.get("name") or "").strip()
                    if not nombre:
                        continue
                    streak = (tr.get("streak") or {}).get("streakCode") or ""
                    standings[_norm_equipo(nombre)] = {
                        "posicion": tr.get("divisionRank") or tr.get("leagueRank") or "",
                        "wins": tr.get("wins", 0),
                        "losses": tr.get("losses", 0),
                        "pct": tr.get("winningPercentage", ""),
                        "runs_scored": tr.get("runsScored", 0),
                        "runs_allowed": tr.get("runsAllowed", 0),
                        "racha": streak,
                    }
    except Exception as ex:
        log.warning(f"⚠️ MLB Stats API standings {cache_key} no disponible: {ex}")

    _cache_set(_CACHE_MLB_STANDINGS, cache_key, standings, _TTL_STANDINGS)
    return standings


def _construir_lado(nombre, fecha, tabla_norm, hist_stats, st_mlb=None, rec_mlb="", pitcher=""):
    eq_key = _norm_equipo(nombre)
    t = tabla_norm.get(eq_key, {})
    st = hist_stats.get(eq_key, {})
    st_mlb = st_mlb or {}
    u5 = st.get("ultimos_5", [])[-5:]
    jj = st.get("jj", 0)

    prom_favor = round(st["cf"] / jj, 2) if jj else None
    prom_contra = round(st["cc"] / jj, 2) if jj else None
    dif_prom = round((st["cf"] - st["cc"]) / jj, 2) if jj else None

    forma = "".join(x["res"] for x in u5) or st_mlb.get("racha", "") or t.get("strForm", "")
    racha = st_mlb.get("racha", "") or _calcular_racha(u5)

    g = t.get("intWin", "")
    p = t.get("intLoss", "")
    rec_hist = f"{st.get('loc_g', 0) + st.get('vis_g', 0)}-{st.get('loc_p', 0) + st.get('vis_p', 0)}" if jj else ""
    rec = rec_mlb or (f"{g}-{p}" if (g != "" or p != "") else rec_hist)

    pct_vic = st_mlb.get("pct") or (
        round(100.0 * (st.get("loc_g", 0) + st.get("vis_g", 0)) / jj, 1) if jj else None
    )
    total_carreras = round((st["cf"] + st["cc"]) / jj, 2) if jj else None
    descanso = _dias_descanso(st.get("ultima_fecha", ""), fecha) if st.get("ultima_fecha") else None

    pond = _promedio_ponderado(u5, st["cf"], st["cc"], jj) or {}

    loc_jj = st.get("loc_g", 0) + st.get("loc_p", 0)
    vis_jj = st.get("vis_g", 0) + st.get("vis_p", 0)
    prom_loc_favor = round(st.get("loc_cf", 0) / loc_jj, 2) if loc_jj else None
    prom_loc_contra = round(st.get("loc_cc", 0) / loc_jj, 2) if loc_jj else None
    prom_vis_favor = round(st.get("vis_cf", 0) / vis_jj, 2) if vis_jj else None
    prom_vis_contra = round(st.get("vis_cc", 0) / vis_jj, 2) if vis_jj else None

    posicion = st_mlb.get("posicion") or t.get("intRank", "")
    cf_temp = st_mlb.get("runs_scored") if st_mlb.get("runs_scored") is not None else t.get("intGoalsFor", "")
    cc_temp = st_mlb.get("runs_allowed") if st_mlb.get("runs_allowed") is not None else t.get("intGoalsAgainst", "")

    stats_dest = {}
    if t or jj or st_mlb:
        stats_dest = {
            k: v for k, v in {
                "posicion": posicion,
                "juegos_jugados": t.get("intPlayed", jj),
                "racha_actual": racha,
                "diferencial_carreras_prom": dif_prom,
                "carreras_favor_temp": cf_temp,
                "carreras_contra_temp": cc_temp,
                "pct_victorias": pct_vic,
                "total_carreras_juego_prom": total_carreras,
            }.items() if v not in ("", None)
        }

    bloque = {
        "nombre": nombre,
        "record_total": rec,
        "record_local": f"{st.get('loc_g', 0)}-{st.get('loc_p', 0)}" if jj else "",
        "record_visitante": f"{st.get('vis_g', 0)}-{st.get('vis_p', 0)}" if jj else "",
        "forma_reciente": forma,
        "lanzador_probable": pitcher,
        "ultimos_5_juegos": u5,
        "dias_descanso": descanso,
        "n_muestra": jj,
        "promedio_ponderado_reciente": pond,
        "promedios_reales": {
            k: v for k, v in {
                "a_favor_prom": prom_favor,
                "en_contra_prom": prom_contra,
                "carreras_favor_temp": cf_temp,
                "carreras_contra_temp": cc_temp,
                "pct_victorias": pct_vic,
                "stats_destacadas": stats_dest,
            }.items() if v not in ("", {}, None)
        },
        "splits": {
            k: v for k, v in {
                "prom_local_favor": prom_loc_favor,
                "prom_local_contra": prom_loc_contra,
                "prom_visita_favor": prom_vis_favor,
                "prom_visita_contra": prom_vis_contra,
            }.items() if v is not None
        },
    }
    if posicion:
        bloque["estadisticas_equipo"] = {"posicion": posicion}

    # Limpieza consistente: elimina claves vacías (str/lista/dict/None).
    return {k: v for k, v in bloque.items() if v not in ("", [], {}, None)}


def _schedule_mlb_stats(sport_id, league_id, fecha, tabla_norm=None, hist_stats=None, previos=None, prefix="LVBP"):
    season = _anio_temporada_mlb(fecha)
    standings = _cargar_standings_mlb(season, league_id)
    tabla_norm = tabla_norm or {}
    hist_stats = hist_stats or {}
    previos = previos or []

    params = {
        "sportId": str(sport_id),
        "date": fecha,
        "hydrate": "probablePitcher,linescore,team",
    }
    if league_id:
        params["leagueId"] = str(league_id)

    try:
        r = SESSION.get(f"{MLB_STATS_API}/schedule", params=params, timeout=TIMEOUT)
        data = _json_seguro(r)
    except Exception as ex:
        log.warning(f"⚠️ MLB Stats API schedule {prefix} ({fecha}) falló: {ex}")
        return []

    if not isinstance(data, dict):
        return []

    out = []
    for fecha_obj in data.get("dates") or []:
        for g in fecha_obj.get("games") or []:
            teams = g.get("teams") or {}
            home_obj = teams.get("home") or {}
            away_obj = teams.get("away") or {}
            home_team_obj = home_obj.get("team") or {}
            away_team_obj = away_obj.get("team") or {}
            h = (home_team_obj.get("name") or "").strip()
            a = (away_team_obj.get("name") or "").strip()
            if not h or not a:
                continue

            home_team_id = home_team_obj.get("id")
            away_team_id = away_team_obj.get("id")

            status_obj = g.get("status") or {}
            abstract_state = (status_obj.get("abstractGameState") or "").upper()
            detailed_state = (status_obj.get("detailedState") or "").strip()
            if abstract_state == "FINAL":
                est, min_txt = "FINALIZADO", "FIN"
                gl = int(home_obj.get("score") or 0)
                gv = int(away_obj.get("score") or 0)
            elif abstract_state == "LIVE":
                est = "EN VIVO"
                ls = g.get("linescore") or {}
                inning = ls.get("currentInningOrdinal") or ls.get("currentInning") or "LIVE"
                half = "▲" if ls.get("isTopInning") else "▼"
                min_txt = f"{half} {inning}"
                gl = int(home_obj.get("score") or 0)
                gv = int(away_obj.get("score") or 0)
            else:
                est, min_txt = "PROGRAMADO", ""
                gl, gv = "-", "-"

            hora_vzla, fecha_vzla = _convertir_hora_vzla(
                (g.get("gameDate") or "")[:10],
                (g.get("gameDate") or "")[11:19],
                fecha,
            )

            def _rec_y_pitcher(obj, st_mlb):
                rec_obj = obj.get("leagueRecord") or {}
                wins = rec_obj.get("wins", st_mlb.get("wins", ""))
                losses = rec_obj.get("losses", st_mlb.get("losses", ""))
                rec = f"{wins}-{losses}" if (wins != "" and losses != "") else ""
                pitcher = ((obj.get("probablePitcher") or {}).get("fullName") or "").strip()
                return rec, pitcher

            st_h = standings.get(_norm_equipo(h)) or {}
            st_a = standings.get(_norm_equipo(a)) or {}
            rec_h, pit_h = _rec_y_pitcher(home_obj, st_h)
            rec_a, pit_a = _rec_y_pitcher(away_obj, st_a)

            if prefix == "LVBP":
                escudo_h = _escudo_lvbp(h, home_team_id, fallback_tsdb=tabla_norm.get(_norm_equipo(h), {}).get("strTeamBadge", ""))
                escudo_a = _escudo_lvbp(a, away_team_id, fallback_tsdb=tabla_norm.get(_norm_equipo(a), {}).get("strTeamBadge", ""))
            else:
                escudo_h = _escudo_mlb_espn(h, fallback=(home_team_obj.get("logo") or ""))
                escudo_a = _escudo_mlb_espn(a, fallback=(away_team_obj.get("logo") or ""))

            game_pk = g.get("gamePk") or f"{h}_{a}"
            venue = ((g.get("venue") or {}).get("name")) or ("Estadio LVBP" if prefix == "LVBP" else "Estadio MLB")

            out.append({
                "sport": prefix,
                "league": "LVBP · Venezuela" if prefix == "LVBP" else "MLB",
                "game_id": f"{prefix}_MLB_{game_pk}",
                "solo_marcador": False,
                "home": {"nombre": h, "escudo": escudo_h},
                "away": {"nombre": a, "escudo": escudo_a},
                "goles_local": gl,
                "goles_visitante": gv,
                "estado": est,
                "minuto": min_txt or detailed_state,
                "hora": hora_vzla,
                "fecha": fecha_vzla or fecha,
                "venue": venue,
                "datos_local": _construir_lado(h, fecha, tabla_norm, hist_stats, st_h, rec_h, pit_h),
                "datos_visitante": _construir_lado(a, fecha, tabla_norm, hist_stats, st_a, rec_a, pit_a),
                "h2h_reciente": _h2h_reciente(previos, h, a),
            })

    if out:
        log.info("%s MLB Stats API devolvió %d juegos para %s", prefix, len(out), fecha)
    else:
        log.info("%s MLB Stats API no devolvió juegos para %s", prefix, fecha)
    return out


def _lvbp_mlb_api(fecha, tabla_norm=None, hist_stats=None, previos=None):
    return _schedule_mlb_stats(
        17, 135, fecha,
        tabla_norm=tabla_norm, hist_stats=hist_stats, previos=previos, prefix="LVBP"
    )


def lvbp(fecha):
    eventos, tabla, finalizados = _cargar_lvbp(fecha)
    tabla_norm = {_norm_equipo(k): v for k, v in (tabla or {}).items()}
    hist_stats, previos = _resumen_historico_hasta(finalizados, fecha) if finalizados else ({}, [])

    juegos_mlb = _lvbp_mlb_api(fecha, tabla_norm=tabla_norm, hist_stats=hist_stats, previos=previos)
    if juegos_mlb:
        return juegos_mlb

    if not eventos:
        return []

    out = []
    for e in eventos:
        est, min_txt = _estado_tsdb(e)
        hora_vzla, fecha_vzla = _convertir_hora_vzla(e.get("dateEvent", ""), e.get("strTime", ""), fecha)
        if fecha_vzla != fecha and e.get("dateEvent", "") != fecha:
            continue

        h, a = e.get("strHomeTeam", ""), e.get("strAwayTeam", "")
        if not h or not a:
            continue

        gl = "-" if est == "PROGRAMADO" else int(e.get("intHomeScore") or 0)
        gv = "-" if est == "PROGRAMADO" else int(e.get("intAwayScore") or 0)

        escudo_h = _escudo_lvbp(
            h,
            fallback_tsdb=tabla_norm.get(_norm_equipo(h), {}).get("strTeamBadge", "") or e.get("strHomeTeamBadge", ""),
        )
        escudo_a = _escudo_lvbp(
            a,
            fallback_tsdb=tabla_norm.get(_norm_equipo(a), {}).get("strTeamBadge", "") or e.get("strAwayTeamBadge", ""),
        )

        out.append({
            "sport": "LVBP",
            "league": "LVBP · Venezuela",
            "game_id": f'LVBP_{e.get("idEvent", h + a)}',
            "solo_marcador": False,
            "home": {"nombre": h, "escudo": escudo_h},
            "away": {"nombre": a, "escudo": escudo_a},
            "goles_local": gl,
            "goles_visitante": gv,
            "estado": est,
            "minuto": min_txt,
            "hora": hora_vzla,
            "fecha": fecha_vzla,
            "venue": e.get("strVenue") or "Estadio LVBP",
            "datos_local": _construir_lado(h, fecha, tabla_norm, hist_stats),
            "datos_visitante": _construir_lado(a, fecha, tabla_norm, hist_stats),
            "h2h_reciente": _h2h_reciente(previos, h, a),
        })
    if out:
        log.info("LVBP TSDB fallback devolvió %d juegos para %s", len(out), fecha)
    return out


def _hist_stats_desde_standings_mlb(standings):
    """
    Construye un hist_stats mínimo desde standings MLB para que _construir_lado
    funcione igual que en LVBP (racha, pct, carreras). Sin partidos individuales
    no podemos calcular ultimos_5 ni h2h, pero sí la forma y el pct.
    """
    out = {}
    for k, st in (standings or {}).items():
        out[k] = {
            "ultimos_5": [],       # MLB Stats API no da últimos 5 aquí.
            "loc_g": 0, "loc_p": 0,
            "vis_g": 0, "vis_p": 0,
            "cf": st.get("runs_scored", 0) or 0,
            "cc": st.get("runs_allowed", 0) or 0,
            "jj": (st.get("wins", 0) or 0) + (st.get("losses", 0) or 0),
            "loc_cf": 0, "loc_cc": 0,
            "vis_cf": 0, "vis_cc": 0,
            "ultima_fecha": "",
        }
    return out


def mlb(fecha):
    """
    Obtiene los juegos de MLB del día usando MLB Stats API (sportId=1).
    Enriquece con standings MLB (racha, pct, runs) para que los campos
    disponibles sean consistentes con LVBP.
    """
    season = _anio_temporada_mlb(fecha)
    standings = _cargar_standings_mlb(season, None)
    hist_stats = _hist_stats_desde_standings_mlb(standings)
    return _schedule_mlb_stats(
        1, None, fecha,
        tabla_norm={}, hist_stats=hist_stats, previos=[],
        prefix="MLB",
    )


def obtener(liga, fecha):
    """
    Punto de entrada compatible con main.py.
    - "LVBP" → lvbp(fecha)
    - "MLB"  → mlb(fecha)
    - Otros  → [] (logueado a warning)
    """
    lg = (liga or "").strip().upper()
    try:
        if lg == "LVBP":
            return lvbp(fecha)
        if lg == "MLB":
            return mlb(fecha)
        log.warning("fuentes.obtener: liga desconocida '%s'", liga)
        return []
    except Exception:
        log.exception("fuentes.obtener(%s, %s) falló", liga, fecha)
        return []
