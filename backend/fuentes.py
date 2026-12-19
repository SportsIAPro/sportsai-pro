"""
KromoScore · backend/fuentes.py · v2.0
LVBP (TheSportsDB id=5112) con:
- Normalización explícita LVBP (sport="LVBP", league="LVBP · Venezuela").
- Cascada de temporadas: 2026-2027 → 2026 → 2025-2026.
- Cálculo cronológico estricto (fecha < fecha_limite) sin fuga de datos futuros.
- Conversión exacta UTC -> VZLA (-4) en formato %I:%M %p y escudos oficiales.
- Diferencial de carreras promedio, racha activa, dias_descanso, promedio_ponderado_reciente,
  pct_victorias, total_carreras_juego_prom, n_muestra y splits Local/Visita.
- Manejo de strTime en formato 12h ("7:00 PM") y 24h ("19:00:00").
- JSON ultra-compacto sin claves vacías para minimizar tokens enviados a Gemini.
"""
import logging
import re
from datetime import datetime, timezone, timedelta
import requests

log = logging.getLogger("fuentes")
TSDB = "https://www.thesportsdb.com/api/v1/json/3"
VZLA = timezone(timedelta(hours=-4))
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

_CACHE_TEMPORADAS = {}

EQUIPOS_LVBP_NORM = {
    "leones": "Leones del Caracas",
    "caracas": "Leones del Caracas",
    "magallanes": "Navegantes del Magallanes",
    "cardenales": "Cardenales de Lara",
    "lara": "Cardenales de Lara",
    "tiburones": "Tiburones de La Guaira",
    "caribes": "Caribes de Anzoátegui",
    "anzoategui": "Caribes de Anzoátegui",
    "anzoátegui": "Caribes de Anzoátegui",
    "aguilas": "Águilas del Zulia",
    "águilas": "Águilas del Zulia",
    "zulia": "Águilas del Zulia",
    "tigres": "Tigres de Aragua",
    "aragua": "Tigres de Aragua",
    "bravos": "Bravos de Margarita",
    "margarita": "Bravos de Margarita",
}


def _es_lvbp_texto(txt):
    t = (txt or "").lower()
    return any(k in t for k in (
        "lvbp", "venezuel", "caracas", "magallanes", "cardenales",
        "tiburones", "caribes", "aguilas", "águilas", "tigres",
        "bravos", "lara", "zulia", "aragua", "margarita", "anzoategui", "anzoátegui"
    ))


def _temporada_lvbp(fecha_str=None):
    try:
        dt = datetime.strptime(fecha_str, "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    anio = dt.year if dt.month >= 8 else dt.year - 1
    return f"{anio}-{anio + 1}"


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


def _consultar_tsdb_temporada(temp):
    eventos, tabla = [], {}
    try:
        r = SESSION.get(f"{TSDB}/eventsseason.php?id=5112&s={temp}", timeout=15)
        if r.ok:
            eventos = (r.json() or {}).get("events") or []
    except Exception as ex:
        log.warning(f"⚠️ LVBP calendario no disponible ({temp}): {ex}")

    try:
        rt = SESSION.get(f"{TSDB}/lookuptable.php?l=5112&s={temp}", timeout=15)
        if rt.ok:
            for row in (rt.json() or {}).get("table") or []:
                eq = row.get("strTeam", "")
                if eq:
                    tabla[eq] = row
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
                    "fecha": fecha_vzla or e.get("dateEvent", ""),
                    "home": e.get("strHomeTeam", ""),
                    "away": e.get("strAwayTeam", ""),
                    "gl": int(e["intHomeScore"]),
                    "gv": int(e["intAwayScore"]),
                })
            except Exception:
                pass
    finalizados.sort(key=lambda x: x["fecha"])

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


def lvbp(fecha):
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
