import os
import sys
import json
import time
import logging
import requests
from datetime import datetime, timezone, timedelta
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types

BASE_DIR = os.path.dirname(os.path.realpath(sys.argv[0]))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import prompts

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()
log.info("✅ Conectado a Firebase")

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
log.info("✅ Conectado a Gemini IA")

VZLA = timezone(timedelta(hours=-4))

ESPN_LIGAS = {
    "NBA": "basketball/nba",
    "NHL": "hockey/nhl",
    "MLB": "baseball/mlb",
    "NFL": "football/nfl",
    "Premier League": "soccer/eng.1",
    "La Liga": "soccer/esp.1",
    "Serie A": "soccer/ita.1",
    "Bundesliga": "soccer/ger.1",
    "Ligue 1": "soccer/fra.1",
    "Champions League": "soccer/uefa.champions",
}
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
MODELO_IA = "gemini-3.5-flash-lite"


def mapear_estado(status_obj):
    state = status_obj.get("type", {}).get("state", "pre")
    reloj = status_obj.get("displayClock", "")
    detalle = status_obj.get("type", {}).get("shortDetail", "")
    if state == "in":
        return "EN VIVO", (reloj or detalle or "EN VIVO")
    elif state == "post":
        return "FINALIZADO", "FIN"
    return "PROGRAMADO", ""


def evaluar_acierto(prob_l, prob_v, prob_e, goles_l, goles_v, estado):
    if estado != "FINALIZADO":
        return ""
    try:
        gl = int(goles_l)
        gv = int(goles_v)
    except (ValueError, TypeError):
        return ""
    prob_max = max(prob_l, prob_v, prob_e)
    if prob_max <= 0:
        return ""
    if prob_l == prob_max and gl > gv:
        return "ACIERTO"
    if prob_v == prob_max and gv > gl:
        return "ACIERTO"
    if prob_e == prob_max and gl == gv:
        return "ACIERTO"
    return "FALLO"


def obtener_partidos():
    hoy = datetime.now(VZLA)
    ayer = hoy - timedelta(days=1)
    partidos = []

    for fecha_dt in [ayer, hoy]:
        fecha_espn = fecha_dt.strftime("%Y%m%d")
        fecha_legible = fecha_dt.strftime("%Y-%m-%d")
        log.info(f"📅 Consultando fecha Venezuela: {fecha_legible}")

        for nombre_liga, ruta in ESPN_LIGAS.items():
            try:
                url = f"{ESPN_BASE}{ruta}/scoreboard?dates={fecha_espn}"
                r = requests.get(url, timeout=15, headers=HEADERS)
                data = r.json()

                for e in data.get("events", []):
                    try:
                        estado, minuto = mapear_estado(e.get("status", {}))

                        if fecha_dt.date() < hoy.date() and estado == "PROGRAMADO":
                            continue

                        comp = e["competitions"][0]
                        comps = comp.get("competitors", [])
                        if len(comps) < 2:
                            continue

                        home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
                        away = next((c for c in comps if c.get("homeAway") == "away"), comps[1])
                        nombre_h = home.get("team", {}).get("displayName", "Local")
                        nombre_a = away.get("team", {}).get("displayName", "Visitante")

                        goles_h = "-" if estado == "PROGRAMADO" else int(home.get("score", 0) or 0)
                        goles_a = "-" if estado == "PROGRAMADO" else int(away.get("score", 0) or 0)

                        fecha_str = e.get("date", "")
                        try:
                            dt_utc = datetime.fromisoformat(fecha_str.replace("Z", "+00:00"))
                            hora_vzla = dt_utc.astimezone(VZLA).strftime("%I:%M %p")
                        except Exception:
                            hora_vzla = "TBD"

                        deporte = "FÚTBOL" if "soccer" in ruta else nombre_liga.upper()
                        partidos.append({
                            "sport": deporte,
                            "league": nombre_liga,
                            "game_id": f"{deporte}_{e.get('id', 'x')}",
                            "home": {"nombre": nombre_h},
                            "away": {"nombre": nombre_a},
                            "goles_local": goles_h,
                            "goles_visitante": goles_a,
                            "estado": estado,
                            "minuto": minuto,
                            "hora": hora_vzla,
                            "fecha": fecha_legible,
                            "venue": (comp.get("venue") or {}).get("fullName", "N/A"),
                        })
                    except Exception as ex:
                        log.warning(f"⚠️ Evento saltado: {ex}")
            except Exception as ex:
                log.error(f"❌ Error {nombre_liga}: {ex}")

    log.info(f"📊 Total eventos procesados: {len(partidos)}")
    return partidos


def analizar_partido(partido):
    fecha_hoy = datetime.now(VZLA).strftime("%d/%m/%Y")
    prompt = prompts.construir(partido["sport"], fecha_hoy, json.dumps(partido, ensure_ascii=False))
    for intento in range(1, 4):
        try:
            resp = client.models.generate_content(
                model=MODELO_IA,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.2, response_mime_type="application/json"),
            )
            texto = resp.text.strip()
            if texto.startswith("```"):
                texto = texto.strip("`").replace("json", "", 1).strip()
            analisis = json.loads(texto)
            log.info(f"✅ IA OK {partido['game_id']} (intento {intento})")
            return analisis
        except Exception as e:
            log.warning(f"⚠️ Intento {intento}/3 falló: {e}")
            if intento < 3:
                time.sleep(10)
    raise Exception(f"Falló IA {partido['game_id']}")


def procesar_y_guardar(partido):
    doc_ref = db.collection("matches").document(partido["game_id"])
    doc_snap = doc_ref.get()

    if doc_snap.exists:
        prev = doc_snap.to_dict()
        prob_l = float(prev.get("prob_local", 0) or 0)
        prob_v = float(prev.get("prob_visitante", 0) or 0)
        prob_e = float(prev.get("prob_empate", 0) or 0)
        es_vip = bool(prev.get("es_vip", False))

        veredicto = evaluar_acierto(prob_l, prob_v, prob_e, partido["goles_local"], partido["goles_visitante"], partido["estado"])

        actualizacion = {
            "estado": partido["estado"],
            "minuto": partido["minuto"],
            "goles_local": partido["goles_local"],
            "goles_visitante": partido["goles_visitante"],
            "resultado_ia": veredicto,
            "actualizado_en": firestore.SERVER_TIMESTAMP,
        }
        doc_ref.set(actualizacion, merge=True)
        if es_vip:
            db.collection("matches_vip").document(partido["game_id"]).set(actualizacion, merge=True)

        log.info(f"🔄 Actualizado {partido['game_id']} | {partido['estado']} ({partido['goles_local']}-{partido['goles_visitante']}) {veredicto}")
        return

    if partido["estado"] == "FINALIZADO":
        return

    analisis = analizar_partido(partido)
    p = analisis.get("seccion7_pronostico", {})
    prob_l = float(p.get("prob_local", 0) or 0)
    prob_v = float(p.get("prob_visitante", 0) or 0)
    prob_e = float(p.get("prob_empate", 0) or 0)
    conf = str(p.get("nivel_confianza", "BAJA")).upper()
    prob_max = max(prob_l, prob_v, prob_e)
    es_vip = ("ALTA" in conf) or (prob_max >= 72)

    veredicto = evaluar_acierto(prob_l, prob_v, prob_e, partido["goles_local"], partido["goles_visitante"], partido["estado"])

    datos = {
        "game_id": partido["game_id"],
        "sport": partido["sport"],
        "league": partido.get("league", ""),
        "home": partido["home"]["nombre"],
        "away": partido["away"]["nombre"],
        "hora": partido.get("hora", ""),
        "fecha": partido.get("fecha", ""),
        "estado": partido["estado"],
        "minuto": partido["minuto"],
        "goles_local": partido["goles_local"],
        "goles_visitante": partido["goles_visitante"],
        "resultado_ia": veredicto,
        "analisis": analisis,
        "prob_local": prob_l,
        "prob_empate": prob_e,
        "prob_visitante": prob_v,
        "confianza": conf,
        "es_vip": es_vip,
        "marcador_estimado": p.get("marcador_estimado", "N/D"),
        "actualizado_en": firestore.SERVER_TIMESTAMP,
    }

    doc_ref.set(datos)
    if es_vip:
        db.collection("matches_vip").document(partido["game_id"]).set(datos)
        log.info(f"👑 VIP NUEVO: {partido['away']['nombre']} vs {partido['home']['nombre']} ({prob_max}%)")
    else:
        log.info(f"💾 NUEVO: {partido['away']['nombre']} vs {partido['home']['nombre']}")


def main():
    log.info("🚀 INICIANDO ANÁLISIS DEPORTIVO AUTOMÁTICO")
    partidos = obtener_partidos()

    if not partidos:
        log.warning("⚠️ No hay partidos. Los análisis anteriores siguen activos en la web.")
        return

    exitos, fallos = 0, 0
    for p in partidos:
        try:
            procesar_y_guardar(p)
            exitos += 1
            time.sleep(1)
        except Exception as e:
            log.error(f"❌ Falló {p['game_id']}: {e}")
            fallos += 1

    log.info(f"🏁 FIN | Procesados: {exitos} | Fallos: {fallos}")


main()
