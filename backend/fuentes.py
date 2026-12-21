# -*- coding: utf-8 -*-
"""
KromoScore · backend/fuentes.py · v2.5
- Fuente principal LVBP: MLB Stats API (statsapi.mlb.com, sportId=17, leagueId=135)
  con calendario, marcadores en vivo, lanzadores probables y standings.
- Respaldo automático: TheSportsDB con validación estricta de JSON (evita errores de parseo).
- Mantiene _es_lvbp_texto(), parse_fecha_tsdb(), cascada de temporadas, cálculo
  cronológico estricto sin fuga de datos futuros, variables explícitas
  (pond_favor, pond_contra, prom_loc_favor, prom_loc_contra, prom_vis_favor, prom_vis_contra)
  y conversión UTC -> VZLA (-4).
"""
import logging
import re
from datetime import datetime, timezone, timedelta
import requests

log = logging.getLogger("fuentes")
MLB_STATS_API = "https://statsapi.mlb.com/api/v1"
TSDB = "https://www.thesportsdb.com/api/v1/json/123"
VZLA = timezone(timedelta(hours=-4))
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

_CACHE_TEMPORADAS = {}
_CACHE_MLB_STANDINGS = {}


def parse_fecha_tsdb(fecha_str):
    """Parsea una fecha de TheSportsDB (YYYY-MM-DD o ISO) a datetime UTC aware."""
    if not fecha_str:
        return None
    try:
        s = str(fecha_str).strip()
        if len(s) == 10:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _es_lvbp_texto(txt):
    """Detecta si un texto corresponde a LVBP o a equipos/regiones de Venezuela."""
    t = (txt or "").lower()
    return any(k in t for k in (
        "lvbp", "venezuel", "caracas", "magallanes", "cardenales",
        "tiburones", "caribes", "aguilas", "águilas", "tigres",
        "bravos", "lara", "zulia", "aragua", "margarita", "anzoategui", "anzoátegui"
    ))


def _temporada_lvbp(fecha_str=None):
    try:
        dt = datetime.strptime(str(fecha_str)[:10], "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    anio = dt.year if dt.month >= 8 else dt.year - 1
    return f"{anio}-{anio + 1}"


def _anio_temporada_mlb(fecha_str=None):
    try:
        dt = datetime.strptime(str(fecha_str)[:10], "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    return str(dt.year)


def _estado_tsdb(ev):
    s = (ev.get("strStatus") or "").upper()
    if ev.get("intHomeScore") is not None and any(
        k in s for k in ("FT", "FIN", "FINISHED", "POST", "AOT", "AP", "AET", "FINAL")
    ):
        return "FINALIZADO", "FIN"
    if any(
        k in s
        for k in ("IN", "LIVE", "PROGRESS", "PLAY", "1ST", "2ND", "3RD", "4TH", "5TH", "6TH", "7TH", "8TH", "9TH", "HT", "TOP", "BOT")
    ):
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
        r = SESSION.get(f"{TSDB}/eventsseason.php", params={"id": "5112", "s": temp}, timeout=15)
        data = _json_seguro(r)
        if isinstance(data, dict):
            eventos = data.get("events") or []
    except Exception as ex:
        log.warning(f"⚠️ LVBP calendario no disponible ({temp}): {ex}")

    try:
        rt = SESSION.get(f"{TSDB}/lookuptable.php", params={"l": "5112", "s": temp}, timeout=15)
        data_t = _json_seguro(rt)
        if isinstance(data_t, dict):
            for row in data_t.get("table") or []:
                eq = row.get("strTeam", "")
                if eq:
                    tabla[eq] = row
        else:
            log.info(f"ℹ️ LVBP tabla TSDB no disponible ({temp}, status={rt.status_code})")
    except Exception as ex:
        log.warning(f"⚠️ LVBP tabla no disponible ({temp}): {ex}")

    return eventos, tabla


def _cargar_lvbp(fecha_ref=None):
    temp = _temporada_lvbp(fecha_ref)
    if temp in _CACHE_TEMPORADAS:
        return _CACHE_TEMPORADAS[temp]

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
                _, fecha_vzla = _convertir_hora_vzla(e.get("dateEvent", ""), e.get("strTime", ""), e.get("dateEvent", ""))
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
        _CACHE_TEMPORADAS[temp] = resultado
    return resultado


def _resumen_historico_hasta(finalizados, fecha_limite):
    stats = {}

    def _init(eq):
        if eq not in stats:
            stats[eq] = {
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
        _init(h)
        _init(a)
        stats[h]["jj"] += 1
        stats[h]["cf"] += hs
        stats[h]["cc"] += aws
        stats[a]["jj"] += 1
        stats[a]["cf"] += aws
        stats[a]["cc"] += hs
        if f > stats[h]["ultima_fecha"]:
            stats[h]["ultima_fecha"] = f
        if f > stats[a]["ultima_fecha"]:
            stats[a]["ultima_fecha"] = f

        if hs > aws:
            stats[h]["loc_g"] += 1
            stats[a]["vis_p"] += 1
            stats[h]["loc_cf"] += hs
            stats[h]["loc_cc"] += aws
            stats[a]["vis_cf"] += aws
            stats[a]["vis_cc"] += hs
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "W", "a_favor": hs, "en_contra": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "L", "a_favor": aws, "en_contra": hs})
        elif aws > hs:
            stats[a]["vis_g"] += 1
            stats[h]["loc_p"] += 1
            stats[h]["loc_cf"] += hs
            stats[h]["loc_cc"] += aws
            stats[a]["vis_cf"] += aws
            stats[a]["vis_cc"] += hs
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "L", "a_favor": hs, "en_contra": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "W", "a_favor": aws, "en_contra": hs})
        else:
            stats[h]["loc_cf"] += hs
            stats[h]["loc_cc"] += aws
            stats[a]["vis_cf"] += aws
            stats[a]["vis_cc"] += hs
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "D", "a_favor": hs, "en_contra": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "D", "a_favor": aws, "en_contra": hs})

    return stats, previos


def _h2h_reciente(previos, home, away):
    duelos = []
    for j in previos:
        if {j["home"], j["away"]} == {home, away}:
            duelos.append({
                "fecha": j["fecha"],
                "local": j["home"],
                "visitante": j["away"],
                "marcador": f"{j['gl']}-{j['gv']}",
            })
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
    if not u5 or jj <= 0:
        return None
    n5 = len(u5)
    favor5 = sum(x["a_favor"] for x in u5) / n5
    contra5 = sum(x["en_contra"] for x in u5) / n5
    favor_temp = cf / jj
    contra_temp = cc / jj
    favor_pond = round(0.60 * favor5 + 0.40 * favor_temp, 2)
    contra_pond = round(0.60 * contra5 + 0.40 * contra_temp, 2)
    return favor_pond, contra_pond


def _cargar_standings_mlb_lvbp(season):
    if season in _CACHE_MLB_STANDINGS:
        return _CACHE_MLB_STANDINGS[season]
    standings = {}
    try:
        r = SESSION.get(
            f"{MLB_STATS_API}/standings",
            params={"leagueId": "135", "season": season, "standingsTypes": "regularSeason"},
            timeout=15,
        )
        data = _json_seguro(r)
        if isinstance(data, dict):
            for rec in data.get("records") or []:
                for tr in rec.get("teamRecords") or []:
                    team = tr.get("team") or {}
                    nombre = (team.get("name") or "").strip()
                    if not nombre:
                        continue
                    streak = (tr.get("streak") or {}).get("streakCode") or ""
                    standings[nombre.lower()] = {
                        "posicion": tr.get("divisionRank") or tr.get("leagueRank") or "",
                        "wins": tr.get("wins", 0),
                        "losses": tr.get("losses", 0),
                        "pct": tr.get("winningPercentage", ""),
                        "runs_scored": tr.get("runsScored", 0),
                        "runs_allowed": tr.get("runsAllowed", 0),
                        "racha": streak,
                    }
    except Exception as ex:
        log.warning(f"⚠️ MLB Stats API standings LVBP ({season}) no disponible: {ex}")
    _CACHE_MLB_STANDINGS[season] = standings
    return standings


def _lvbp_mlb_api(fecha):
    season = _anio_temporada_mlb(fecha)
    standings = _cargar_standings_mlb_lvbp(season)
    try:
        r = SESSION.get(
            f"{MLB_STATS_API}/schedule",
            params={
                "sportId": "17",
                "leagueId": "135",
                "date": fecha,
                "hydrate": "probablePitcher,linescore,team",
            },
            timeout=15,
        )
        data = _json_seguro(r)
    except Exception as ex:
        log.warning(f"⚠️ MLB Stats API schedule LVBP ({fecha}) falló: {ex}")
        return []

    if not isinstance(data, dict):
        return []

    out = []
    for fecha_obj in data.get("dates") or []:
        for g in fecha_obj.get("games") or []:
            teams = g.get("teams") or {}
            home_obj = teams.get("home") or {}
            away_obj = teams.get("away") or {}
            h = ((home_obj.get("team") or {}).get("name") or "").strip()
            a = ((away_obj.get("team") or {}).get("name") or "").strip()
            if not h or not a:
                continue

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

            def _lado_mlb(nombre, obj):
                st = standings.get(nombre.lower()) or {}
                rec_obj = obj.get("leagueRecord") or {}
                wins = rec_obj.get("wins", st.get("wins", ""))
                losses = rec_obj.get("losses", st.get("losses", ""))
                rec = f"{wins}-{losses}" if (wins != "" and losses != "") else ""
                pitcher = ((obj.get("probablePitcher") or {}).get("fullName") or "").strip()
                bloque = {
                    "nombre": nombre,
                    "record_total": rec,
                    "forma_reciente": st.get("racha", ""),
                    "lanzador_probable": pitcher,
                    "promedios_reales": {
                        k: v for k, v in {
                            "carreras_favor_temp": st.get("runs_scored"),
                            "carreras_contra_temp": st.get("runs_allowed"),
                            "pct_victorias": st.get("pct"),
                        }.items() if v not in ("", None)
                    },
                }
                if st.get("posicion"):
                    bloque["estadisticas_equipo"] = {"posicion": st["posicion"]}
                return {k: v for k, v in bloque.items() if v not in ("", [], {}, None)}

            game_pk = g.get("gamePk") or f"{h}_{a}"
            venue = ((g.get("venue") or {}).get("name")) or "Estadio LVBP"
            out.append({
                "sport": "LVBP",
                "league": "LVBP · Venezuela",
                "game_id": f"LVBP_MLB_{game_pk}",
                "solo_marcador": False,
                "home": {"nombre": h, "escudo": ""},
                "away": {"nombre": a, "escudo": ""},
                "goles_local": gl,
                "goles_visitante": gv,
                "estado": est,
                "minuto": min_txt or detailed_state,
                "hora": hora_vzla,
                "fecha": fecha_vzla or fecha,
                "venue": venue,
                "datos_local": _lado_mlb(h, home_obj),
                "datos_visitante": _lado_mlb(a, away_obj),
                "h2h_reciente": [],
            })
    return out


def lvbp(fecha):
    juegos_mlb = _lvbp_mlb_api(fecha)
    if juegos_mlb:
        return juegos_mlb

    eventos, tabla, finalizados = _cargar_lvbp(fecha)
    if not eventos:
        return []

    hist_stats, previos = _resumen_historico_hasta(finalizados, fecha)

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

        escudo_h = tabla.get(h, {}).get("strTeamBadge", "") or e.get("strHomeTeamBadge", "")
        escudo_a = tabla.get(a, {}).get("strTeamBadge", "") or e.get("strAwayTeamBadge", "")

        def lado(nombre):
            t = tabla.get(nombre, {})
            st = hist_stats.get(nombre, {})
            u5 = st.get("ultimos_5", [])[-5:]
            jj = st.get("jj", 0)
            prom_favor = round(st["cf"] / jj, 2) if jj else None
            prom_contra = round(st["cc"] / jj, 2) if jj else None
            dif_prom = round((st["cf"] - st["cc"]) / jj, 2) if jj else None
            forma = "".join(x["res"] for x in u5) or t.get("strForm", "")
            racha = _calcular_racha(u5)
            g = t.get("intWin", "")
            p = t.get("intLoss", "")
            rec = (
                f"{g}-{p}"
                if (g != "" or p != "")
                else (f"{st.get('loc_g', 0) + st.get('vis_g', 0)}-{st.get('loc_p', 0) + st.get('vis_p', 0)}" if jj else "")
            )
            pct_vic = round(100.0 * (st.get("loc_g", 0) + st.get("vis_g", 0)) / jj, 1) if jj else None
            total_carreras = round((st["cf"] + st["cc"]) / jj, 2) if jj else None
            descanso = _dias_descanso(st.get("ultima_fecha", ""), fecha) if st.get("ultima_fecha") else None
            pond = _promedio_ponderado(u5, st["cf"], st["cc"], jj)
            pond_favor = pond[0] if pond else None
            pond_contra = pond[1] if pond else None
            loc_jj = st.get("loc_g", 0) + st.get("loc_p", 0)
            vis_jj = st.get("vis_g", 0) + st.get("vis_p", 0)
            prom_loc_favor = round(st.get("loc_cf", 0) / loc_jj, 2) if loc_jj else None
            prom_loc_contra = round(st.get("loc_cc", 0) / loc_jj, 2) if loc_jj else None
            prom_vis_favor = round(st.get("vis_cf", 0) / vis_jj, 2) if vis_jj else None
            prom_vis_contra = round(st.get("vis_cc", 0) / vis_jj, 2) if vis_jj else None

            stats_dest = {}
            if t or jj:
                stats_dest = {
                    k: v for k, v in {
                        "posicion": t.get("intRank", ""),
                        "juegos_jugados": t.get("intPlayed", jj),
                        "racha_actual": racha,
                        "diferencial_carreras_prom": dif_prom,
                        "carreras_favor_temp": t.get("intGoalsFor", ""),
                        "carreras_contra_temp": t.get("intGoalsAgainst", ""),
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
                "ultimos_5_juegos": u5,
                "dias_descanso": descanso,
                "n_muestra": jj,
                "promedio_ponderado_reciente": {
                    k: v for k, v in {
                        "a_favor_pond": pond_favor,
                        "en_contra_pond": pond_contra,
                    }.items() if v is not None
                },
                "promedios_reales": {
                    k: v for k, v in {
                        "a_favor_prom": prom_favor,
                        "en_contra_prom": prom_contra,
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
            if t.get("intRank"):
                bloque["estadisticas_equipo"] = {"posicion": t["intRank"]}
            return {k: v for k, v in bloque.items() if v not in ("", [], {}, None)}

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
            "datos_local": lado(h),
            "datos_visitante": lado(a),
            "h2h_reciente": _h2h_reciente(previos, h, a),
        })
    return out


def obtener(liga, fecha):
    try:
        return lvbp(fecha) if (liga or "").upper() == "LVBP" else []
    except Exception:
        return []
