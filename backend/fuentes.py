"""KromoScore · backend/fuentes.py · v1.4 · LVBP con últimos 5 reales, promedios y H2H."""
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


def _resumen_historico(eventos, fecha_limite):
    finalizados = []
    for item in eventos:
        f = item.get("dateEvent") or ""
        if not f or f >= fecha_limite:
            continue
        est, _ = _estado_lvbp(item)
        if est != "FINALIZADO":
            continue
        try:
            hs = int(item.get("intHomeScore"))
            aws = int(item.get("intAwayScore"))
        except (TypeError, ValueError):
            continue
        finalizados.append((f, item.get("strHomeTeam", ""), item.get("strAwayTeam", ""), hs, aws))

    finalizados.sort(key=lambda x: x[0])
    stats = {}

    def _init(eq):
        if eq not in stats:
            stats[eq] = {
                "ultimos_5": [],
                "loc_g": 0, "loc_p": 0,
                "vis_g": 0, "vis_p": 0,
                "cf": 0, "cc": 0, "jj": 0,
            }

    for f, h, a, hs, aws in finalizados:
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
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "W", "anot": hs, "rec": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "L", "anot": aws, "rec": hs})
        elif aws > hs:
            stats[a]["vis_g"] += 1
            stats[h]["loc_p"] += 1
            stats[h]["ultimos_5"].append({"fecha": f, "rival": a, "localia": "LOCAL", "res": "L", "anot": hs, "rec": aws})
            stats[a]["ultimos_5"].append({"fecha": f, "rival": h, "localia": "VISITA", "res": "W", "anot": aws, "rec": hs})

    return stats, finalizados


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
    hist_stats, finalizados = _resumen_historico(eventos, fecha)

    def lado(nombre):
        t = tabla.get(nombre, {})
        st = hist_stats.get(nombre, {})
        g = t.get("intWin", "")
        p = t.get("intLoss", "")
        rec = f"{g}-{p}" if (g != "" or p != "") else ""
        u5 = st.get("ultimos_5", [])[-5:]
        jj = st.get("jj", 0)
        prom_cf = round(st["cf"] / jj, 2) if jj else None
        prom_cc = round(st["cc"] / jj, 2) if jj else None
        return {
            "nombre": nombre,
            "record_total": rec,
            "record_local": f"{st.get('loc_g', 0)}-{st.get('loc_p', 0)}" if jj else "",
            "record_visitante": f"{st.get('vis_g', 0)}-{st.get('vis_p', 0)}" if jj else "",
            "forma_reciente": "".join(x["res"] for x in u5),
            "ultimos_5_juegos": u5,
            "promedios_reales": {
                "a_favor_por_juego": prom_cf,
                "en_contra_por_juego": prom_cc,
                "juegos_base": jj,
            },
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

        h2h = [
            {"fecha": f, "local": eq_h, "visitante": eq_a, "marcador": f"{hs}-{aws}"}
            for f, eq_h, eq_a, hs, aws in finalizados
            if {eq_h, eq_a} == {h, a}
        ][-5:]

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
            "h2h_reciente": h2h,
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
