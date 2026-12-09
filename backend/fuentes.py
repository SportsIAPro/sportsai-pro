"""KromoScore · backend/fuentes.py · v1.2 · LVBP (TheSportsDB 5112) con caché y temporada dinámica."""
import json
import urllib.request
from datetime import datetime, timezone, timedelta

UA = {"User-Agent": "Mozilla/5.0 (KromoScore datos deportivos)"}
VZLA = timezone(timedelta(hours=-4))
_CACHE = {}


def _get(url, timeout=12):
    if url in _CACHE:
        return _CACHE[url]
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
            _CACHE[url] = data
            return data
    except Exception:
        return {}


def _temporada_actual(fecha_str):
    try:
        dt = datetime.strptime(fecha_str, "%Y-%m-%d")
    except Exception:
        dt = datetime.now(VZLA)
    if dt.month >= 8:
        return f"{dt.year}-{dt.year + 1}"
    return f"{dt.year - 1}-{dt.year}"


def _estado_lvbp(ev):
    s = (ev.get("strStatus") or "").lower()
    if ev.get("intHomeScore") is not None and ("finished" in s or s in ("ft", "aet", "final")):
        return "FINALIZADO", "FIN"
    if "progress" in s or "live" in s or "in play" in s:
        return "EN VIVO", (ev.get("strProgress") or "EN VIVO")
    return "PROGRAMADO", ""


def lvbp(fecha, temporada=None):
    temp = temporada or _temporada_actual(fecha)
    ev = _get(f"https://www.thesportsdb.com/api/v1/json/3/eventsseason.php?id=5112&s={temp}")
    tb = _get(f"https://www.thesportsdb.com/api/v1/json/3/lookuptable.php?l=5112&s={temp}")
    eventos = ev.get("events") or []
    tabla_lista = tb.get("table") or []

    if not eventos and not temporada:
        temp_respaldo = "2025-2026" if temp != "2025-2026" else "2024-2025"
        ev = _get(f"https://www.thesportsdb.com/api/v1/json/3/eventsseason.php?id=5112&s={temp_respaldo}")
        tb = _get(f"https://www.thesportsdb.com/api/v1/json/3/lookuptable.php?l=5112&s={temp_respaldo}")
        eventos = ev.get("events") or []
        tabla_lista = tb.get("table") or []

    tabla = {t.get("strTeam"): t for t in tabla_lista if t.get("strTeam")}

    def lado(nombre):
        t = tabla.get(nombre, {})
        g = t.get("intWin", "")
        p = t.get("intLoss", "")
        rec = f"{g}-{p}" if (g != "" or p != "") else ""
        return {
            "nombre": nombre,
            "record_total": rec,
            "record_local": "",
            "record_visitante": "",
            "forma_reciente": "",
            "estadisticas_equipo": {"tabla": t},
            "lideres": [],
            "titulares_probables": [],
        }

    out = []
    for item in eventos:
        if (item.get("dateEvent") or "") != fecha:
            continue
        h = item.get("strHomeTeam", "")
        a = item.get("strAwayTeam", "")
        estado, minuto = _estado_lvbp(item)
        gl = item.get("intHomeScore") if estado != "PROGRAMADO" else "-"
        ga = item.get("intAwayScore") if estado != "PROGRAMADO" else "-"
        out.append({
            "sport": "LVBP",
            "league": "LVBP",
            "game_id": f"LVBP_{item.get('idEvent', h + a)}",
            "solo_marcador": False,
            "home": {"nombre": h, "escudo": ""},
            "away": {"nombre": a, "escudo": ""},
            "goles_local": gl if gl is not None else "-",
            "goles_visitante": ga if ga is not None else "-",
            "estado": estado,
            "minuto": minuto,
            "hora": (item.get("strTime") or "TBD")[:5],
            "fecha": fecha,
            "venue": item.get("strVenue") or "N/A",
            "datos_local": lado(h),
            "datos_visitante": lado(a),
            "lesiones_local": [],
            "lesiones_visitante": [],
            "mercado_apuestas": {},
        })
    return out


def obtener(deporte, fecha):
    try:
        if (deporte or "").upper() == "LVBP":
            return lvbp(fecha)
        return []
    except Exception:
        return []
