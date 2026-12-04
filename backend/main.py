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

# URLs REALES de la API de ESPN (site.api.espn.com)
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


def obtener_partidos():
    hoy = datetime.now(VZLA)
    fecha_espn = hoy.strftime("%Y%m%d")
    fecha_legible = hoy.strftime("%Y-%m-%d")
    log.info(f"📅 Fecha Venezuela: {fecha_legible}")

    partidos = []

    for nombre_liga, ruta in ESPN_LIGAS.items():
        try:
            url = f"{ESPN_BASE}{ruta}/scoreboard?dates={fecha_espn}"
            log.info(f"🌐 ESPN: {nombre_liga}")
            r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
            data = r.json()

            for e in data.get("events", []):
                estado = e.get("status", {}).get("type", {}).get("name", "")
                if estado == "STATUS_FINAL":
                    continue
                try:
                    comp = e["competitions"][0]
                    comps = comp.get("competitors", [])
                    if len(comps) < 2:
                        continue
                    home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
                    away = next((c for c in comps if c.get("homeAway") == "away"), comps[1])
                    nombre_h = home.get("team", {}).get("displayName", "Local")
                    nombre_a = away.get("team", {}).get("displayName", "Visitante")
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
                        "hora": hora_vzla,
                        "fecha": fecha_legible,
                        "venue": (comp.get("venue") or {}).get("fullName", "N/A"),
                        "status": estado,
                    })
                    log.info(f"✅ {nombre_liga}: {nombre_a} vs {nombre_h} - {hora_vzla}")
                except Exception as ex:
                    log.warning(f"⚠️ Evento saltado: {ex}")
        except Exception as ex:
            log.error(f"❌ Error {nombre_liga}: {ex}")

    if not partidos:
        log.warning("⚠️ Sin partidos de API. Usando fallback.")
        partidos = [
            {"sport": "NBA", "league": "NBA", "game_id": "NBA_FB_001",
             "home": {"nombre": "Miami Heat"}, "away": {"nombre": "Washington Wizards"},
             "hora": "8:30 PM", "fecha": fecha_legible, "venue": "Kaseya Center", "status": "NS"},
            {"sport": "NBA", "league": "NBA", "game_id": "NBA_FB_002",
             "home": {"nombre": "Chicago Bulls"}, "away": {"nombre": "Cleveland Cavaliers"},
             "hora": "9:00 PM", "fecha": fecha_legible, "venue": "United Center", "status": "NS"},
            {"sport": "NHL", "league": "NHL", "game_id": "NHL_FB_001",
             "home": {"nombre": "Toronto Maple Leafs"}, "away": {"nombre": "Florida Panthers"},
             "hora": "8:00 PM", "fecha": fecha_legible, "venue": "Scotiabank Arena", "status": "NS"},
        ]
        log.info(f"✅ Fallback: {len(partidos)} partidos")

    log.info(f"📊 Total: {len(partidos)} partidos")
    return partidos


def analizar_partido(partido):
    fecha_hoy = datetime.now(VZLA).strftime("%d/%m/%Y")
    prompt = prompts.construir(partido["sport"], fecha_hoy, json.dumps(partido, ensure_ascii=False))
    for intento in range(1, 4):
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.2, response_mime_type="application/json"),
            )
            texto = resp.text.strip()
            if texto.startswith("```"):
                texto = texto.strip("`").replace("json", "", 1).strip()
            analisis = json.loads(texto)
            log.info(f"✅ OK {partido['game_id']} (intento {intento})")
            return analisis
        except Exception as e:
            log.warning(f"⚠️ Intento {intento}/3 falló: {e}")
            if intento < 3:
                time.sleep(15)
    raise Exception(f"Falló {partido['game_id']}")


def guardar(partido, analisis):
    try:
        p = analisis.get("seccion7_pronostico", {})
        prob_l = float(p.get("prob_local", 0) or 0)
        prob_v = float(p.get("prob_visitante", 0) or 0)
        prob_e = float(p.get("prob_empate", 0) or 0)
        conf = str(p.get("nivel_confianza", "BAJA")).upper()
        prob_max = max(prob_l, prob_v, prob_e)
        es_vip = ("ALTA" in conf) or (prob_max >= 72)
        datos = {
            "game_id": partido["game_id"],
            "sport": partido["sport"],
            "league": partido.get("league", ""),
            "home": partido["home"]["nombre"],
            "away": partido["away"]["nombre"],
            "hora": partido.get("hora", ""),
            "fecha": partido.get("fecha", ""),
            "analisis": analisis,
            "prob_local": prob_l,
            "prob_empate": prob_e,
            "prob_visitante": prob_v,
            "confianza": conf,
            "es_vip": es_vip,
            "marcador_estimado": p.get("marcador_estimado", "N/D"),
            "actualizado_en": firestore.SERVER_TIMESTAMP,
        }
        db.collection("matches").document(partido["game_id"]).set(datos)
        if es_vip:
            db.collection("matches_vip").document(partido["game_id"]).set(datos)
            log.info(f"👑 VIP: {partido['away']['nombre']} vs {partido['home']['nombre']} ({prob_max}%)")
        else:
            log.info(f"💾 General: {partido['away']['nombre']} vs {partido['home']['nombre']}")
    except Exception as e:
        log.error(f"❌ Error guardando: {e}")
        raise


def main():
    log.info("🚀 INICIANDO")
    partidos = obtener_partidos()
    if not partidos:
        log.warning("⚠️ Sin partidos. Saliendo.")
        return
    exitos, fallos = 0, 0
    for p in partidos:
        try:
            a = analizar_partido(p)
            guardar(p, a)
            exitos += 1
            time.sleep(2)
        except Exception as e:
            log.error(f"❌ Falló {p['game_id']}: {e}")
            fallos += 1
    log.info(f"🏁 FIN | Éxitos: {exitos} | Fallos: {fallos}")


main()
