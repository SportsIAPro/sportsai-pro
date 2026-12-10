"""
KromoScore · backend/fuentes.py · v1.5
LVBP (TheSportsDB id=5112) con:
- Escudos oficiales desde la tabla de posiciones.
- Conversión exacta de hora/fecha UTC a zona horaria VZLA (-4) en formato %I:%M %p.
- Estadísticas compactas (posicion en tabla) para ahorrar tokens en Gemini.
"""
import logging
from datetime import datetime, timezone, timedelta
import requests

log = logging.getLogger("fuentes")
TSDB = "https://www.thesportsdb.com/api/v1/json/3"
VZLA = timezone(timedelta(hours=-4))
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

_CACHE_LVBP = None


def _temporada_lvbp():
    hoy = datetime.now(VZLA)
    anio = hoy.year if hoy.month >= 9 else hoy.year - 1
    return f"{anio}-{anio + 1}"


def _estado_tsdb(s):
    s = (s or "").upper()
    if any(k in s for k in ("FT", "FIN", "FINISHED", "POST", "AOT", "AP")):
        return "FINALIZADO", "FIN"
    if any(k in s for k in ("IN", "LIVE", "1ST", "2ND", "3RD", "4TH", "5TH", "6TH", "7TH", "8TH", "9TH", "HT", "TOP", "BOT")):
        return "EN VIVO", s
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


def _cargar_lvbp():
    global _CACHE_LVBP
    if _CACHE_LVBP is not None:
        return _CACHE_LVBP

    temp = _temporada_lvbp()
    eventos, tabla = [], {}
    try:
        r = SESSION.get(f"{TSDB}/eventsseason.php?id=5112&s={temp}", timeout=15)
        if r.ok:
            eventos = (r.json() or {}).get("events") or []
    except Exception as ex:
        log.warning(f"⚠️ LVBP calendario no disponible: {ex}")

    try:
        rt = SESSION.get(f"{TSDB}/lookuptable.php?l=5112&s={temp}", timeout=15)
        if rt.ok:
            for row in (rt.json() or {}).get("table") or []:
                eq = row.get("strTeam", "")
                if eq:
                    tabla[eq] = row
    except Exception as ex:
        log.warning(f"⚠️ LVBP tabla no disponible: {ex}")

    finalizados = []
    for e in eventos:
        est, _ = _estado_tsdb(e.get("strStatus"))
        if est == "FINALIZADO" and e.get("intHomeScore") is not None and e.get("intAwayScore") is not None:
            try:
                finalizados.append({
                    "fecha": e.get("dateEvent", ""),
                    "home": e.get("strHomeTeam", ""),
                    "away": e.get("strAwayTeam", ""),
                    "gl": int(e["intHomeScore"]),
                    "gv": int(e["intAwayScore"]),
                })
            except Exception:
                pass
    finalizados.sort(key=lambda x: x["fecha"])

    _CACHE_LVBP = (eventos, tabla, finalizados)
    return _CACHE_LVBP


def _ultimos_5_equipo(finalizados, equipo):
    juegos = []
    for j in finalizados:
        if j["home"] == equipo:
            res = "W" if j["gl"] > j["gv"] else ("L" if j["gv"] > j["gl"] else "D")
            juegos.append({
                "fecha": j["fecha"],
                "rival": j["away"],
                "localia": "LOCAL",
                "res": res,
                "a_favor": j["gl"],
                "en_contra": j["gv"],
            })
        elif j["away"] == equipo:
            res = "W" if j["gv"] > j["gl"] else ("L" if j["gl"] > j["gv"] else "D")
            juegos.append({
                "fecha": j["fecha"],
                "rival": j["home"],
                "localia": "VISITA",
                "res": res,
                "a_favor": j["gv"],
                "en_contra": j["gl"],
            })
    return juegos[-5:]


def _h2h_reciente(finalizados, home, away):
    duelos = []
    for j in finalizados:
        if {j["home"], j["away"]} == {home, away}:
            duelos.append({
                "fecha": j["fecha"],
                "local": j["home"],
                "visitante": j["away"],
                "marcador": f"{j['gl']}-{j['gv']}",
            })
    return duelos[-5:]


def lvbp(fecha):
    eventos, tabla, finalizados = _cargar_lvbp()
    if not eventos:
        return []

    out = []
    for e in eventos:
        est, min_txt = _estado_tsdb(e.get("strStatus"))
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
            u5 = _ultimos_5_equipo(finalizados, nombre)
            n = len(u5)
            prom_favor = round(sum(x["a_favor"] for x in u5) / n, 2) if n else None
            prom_contra = round(sum(x["en_contra"] for x in u5) / n, 2) if n else None
            forma = "".join(x["res"] for x in u5) or t.get("strForm", "")
            rec = f'{t.get("intWin", 0)}-{t.get("intLoss", 0)}' if t else ""
            return {
                "nombre": nombre,
                "record_total": rec,
                "record_local": "",
                "record_visitante": "",
                "forma_reciente": forma,
                "ultimos_5_juegos": u5,
                "promedios_reales": {
                    "a_favor_prom": prom_favor,
                    "en_contra_prom": prom_contra,
                    "stats_destacadas": {
                        "posicion": t.get("intRank", ""),
                        "juegos_jugados": t.get("intPlayed", ""),
                        "ganados": t.get("intWin", ""),
                        "perdidos": t.get("intLoss", ""),
                        "carreras_favor_temp": t.get("intGoalsFor", ""),
                        "carreras_contra_temp": t.get("intGoalsAgainst", ""),
                    } if t else {},
                },
                "estadisticas_equipo": {"posicion": t.get("intRank", "")},
                "lideres": [],
                "titulares_probables": [],
            }

        out.append({
            "sport": "LVBP",
            "league": "LVBP",
            "game_id": f'LVBP_{e.get("idEvent", "x")}',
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
            "h2h_reciente": _h2h_reciente(finalizados, h, a),
            "lesiones_local": [],
            "lesiones_visitante": [],
            "mercado_apuestas": {},
        })
    return out


def obtener(liga, fecha):
    return lvbp(fecha) if (liga or "").upper() == "LVBP" else []
