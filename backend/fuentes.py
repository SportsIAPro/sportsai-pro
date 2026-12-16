"""
KromoScore · backend/fuentes.py · v2.1 (Fusión Optimizada v1.9 + v2.0 + Sync prompts.py v6.5)
LVBP (TheSportsDB id=5112) con:
- Cascada inteligente de temporadas con caché negativa (evita repetir 14 peticiones HTTP en días sin juego).
- Cálculo cronológico estricto (fecha < fecha_limite) ordenado por fecha y hora (soporta doubleheaders).
- Métricas sincronizadas con prompts.py v6.5: `total_carreras_juego_prom`, `pct_victorias`, `racha_actual`.
- Conversión exacta UTC -> VZLA (-4) en formato %I:%M %p y escudos oficiales.
- JSON ultra-compacto sin claves vacías para minimizar tokens enviados a Gemini.
"""
import logging
from datetime import datetime, timezone, timedelta
import requests

log = logging.getLogger("fuentes")
TSDB = "https://thesportsdb.com"
VZLA = timezone(timedelta(hours=-4))
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

_CACHE_TEMPORADAS = {}
_CACHE_VACIAS = set()


def _temporadas_candidatas_lvbp(fecha_str=None):
    try:
        dt = datetime.strptime(fecha_str, "%Y-%m-%d") if fecha_str else datetime.now(VZLA)
    except Exception:
        dt = datetime.now(VZLA)
    anio = dt.year if dt.month >= 8 else dt.year - 1
    candidatas = [
        f"{anio}-{anio + 1}",
        str(anio),
        str(dt.year),
        f"{anio - 1}-{anio}",
        "2026-2027",
        "2026",
        "2025-2026",
    ]
    vistas, ordenadas = set(), []
    for c in candidatas:
        if c not in vistas:
            vistas.add(c)
            ordenadas.append(c)
    return ordenadas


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
        hora_clean = hora_raw.replace("Z", "").split("+")[0].strip()
        if len(hora_clean) == 5:
            hora_clean += ":00"
        dt_utc = datetime.fromisoformat(f"{fecha_ev}T{hora_clean}+00:00")
        dt_vzla = dt_utc.astimezone(VZLA)
        return dt_vzla.strftime("%I:%M %p"), dt_vzla.strftime("%Y-%m-%d")
    except Exception:
        return hora_raw[:5], fecha_ev


def _consultar_tsdb_temporada(temp):
    if temp in _CACHE_VACIAS:
        return [], {}

    eventos, tabla = [], {}
    try:
        r = SESSION.get(f"{TSDB}/eventsseason.php?id=5112&s={temp}", timeout=15)
        if r.ok:
            eventos = (r.json() or {}).get("events") or []
    except Exception as ex:
        log.warning(f"⚠️ LVBP calendario no disponible ({temp}): {ex}")

    if not eventos:
        _CACHE_VACIAS.add(temp)
        return [], {}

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
    candidatas = _temporadas_candidatas_lvbp(fecha_ref)
    clave_cache = f"{candidatas[0]}_{fecha_ref or 'hoy'}"
    if clave_cache in _CACHE_TEMPORADAS:
        return _CACHE_TEMPORADAS[clave_cache]

    eventos, tabla, temp_usada = [], {}, ""
    for temp in candidatas:
        ev_try, tab_try = _consultar_tsdb_temporada(temp)
        if ev_try:
            eventos, tabla, temp_usada = ev_try, tab_try, temp
            if fecha_ref:
                tiene_fecha = any(
                    _convertir_hora_vzla(e.get("dateEvent", ""), e.get("strTime", ""), fecha_ref)[1] == fecha_ref
                    or e.get("dateEvent", "") == fecha_ref
                    for e in ev_try
                )
                if tiene_fecha:
                    break
            else:
                break

    if temp_usada:
        log.info(f"⚾ LVBP cargada desde temporada TheSportsDB: {temp_usada} ({len(eventos)} juegos)")

    finalizados = []
    for e in eventos:
        est, _ = _estado_tsdb(e)
        if est == "FINALIZADO" and e.get("intHomeScore") is not None and e.get("intAwayScore") is not None:
            try:
                _, fecha_vzla = _convertir_hora_vzla(e.get("dateEvent", ""), e.get("strTime", ""), e.get("dateEvent", ""))
                finalizados.append({
                    "fecha": fecha_vzla or e.get("dateEvent", ""),
                    "hora_ord": (e.get("strTime") or "00:00:00").strip(),
                    "home": e.get("strHomeTeam", ""),
                    "away": e.get("strAwayTeam", ""),
                    "gl": int(e["intHomeScore"]),
                    "gv": int(e["intAwayScore"]),
                })
            except Exception:
                pass
    finalizados.sort(key=lambda x: (x["fecha"], x["hora_ord"]))

    resultado = (eventos, tabla, finalizados)
    if eventos:
        _CACHE_TEMPORADAS[clave_cache] = resultado
    return resultado


def _resumen_historico_hasta(finalizados, fecha_limite):
    """Calcula últimos 5, splits Local/Visita y promedios reales previos a fecha_limite (sin fuga futura)."""
    stats = {}

    def _init(eq):
        if eq not in stats:
            stats[eq] = {
                "ultimos_5": [],
                "loc_g": 0, "loc_p": 0,
                "vis_g": 0, "vis_p": 0,
                "cf": 0, "cc": 0, "jj": 0,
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

        if hs > aws:
            stats[h]["loc_g"] += 1
            stats[a]["vis_p"] += 1
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "W", "a_favor": hs, "en_contra": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "L", "a_favor": aws, "en_contra": hs})
        elif aws > hs:
            stats[a]["vis_g"] += 1
            stats[h]["loc_p"] += 1
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "L", "a_favor": hs, "en_contra": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "W", "a_favor": aws, "en_contra": hs})
        else:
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
                    }.items() if v not in ("", None)
                }

            bloque = {
                "nombre": nombre,
                "record_total": rec,
                "record_local": f"{st.get('loc_g', 0)}-{st.get('loc_p', 0)}" if jj else "",
                "record_visitante": f"{st.get('vis_g', 0)}-{st.get('vis_p', 0)}" if jj else "",
                "forma_reciente": forma,
                "ultimos_5_juegos": u5,
                "promedios_reales": {
                    k: v for k, v in {
                        "a_favor_prom": prom_favor,
                        "en_contra_prom": prom_contra,
                        "stats_destacadas": stats_dest,
                    }.items() if v not in ("", {}, None)
                },
            }
            if t.get("intRank"):
                bloque["estadisticas_equipo"] = {"posicion": t["intRank"]}
            return {k: v for k, v in bloque.items() if v not in ("", [], {}, None)}

        out.append({
            "sport": "LVBP",
            "league": "LVBP",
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
