import os
import sys
import json
import logging
import requests
from datetime import datetime, timezone
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import prompts

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()
log.info("✅ Conectado a Firebase")

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
log.info("✅ Conectado a Gemini IA")

API_KEY_THESPORTSDB = "123"
BASE_URL = "https://www.thesportsdb.com/api/v1/json/"

LIGAS_AUTORIZADAS = {
    "Basketball": ["NBA"],
    "Ice Hockey": ["NHL"],
    "Baseball": ["MLB"],
    "American Football": ["NFL"],
    "Soccer": [
        "English Premier League",
        "Spanish La Liga",
        "Italian Serie A",
        "German Bundesliga",
        "French Ligue 1",
        "UEFA Champions League",
        "Copa Libertadores",
    ],
}

DEPORTE_MAP = {
    "NBA": "NBA",
    "NHL": "NHL",
    "MLB": "MLB",
    "NFL": "NFL",
    "English Premier League": "FÚTBOL",
    "Spanish La Liga": "FÚTBOL",
    "Italian Serie A": "FÚTBOL",
    "German Bundesliga": "FÚTBOL",
    "French Ligue 1": "FÚTBOL",
    "UEFA Champions League": "FÚTBOL",
    "Copa Libertadores": "FÚTBOL",
}


def obtener_partidos():
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log.info(f"📅 Consultando partidos del día: {hoy}")

    partidos = []

    for sport_key, ligas in LIGAS_AUTORIZADAS.items():
        try:
            url = f"{BASE_URL}{API_KEY_THESPORTSDB}/eventsday.php?d={hoy}&s={sport_key.replace(' ', '%20')}"
            respuesta = requests.get(url, timeout=15)
            datos = respuesta.json()

            eventos = datos.get("events") or []
            for e in eventos:
                liga = e.get("strLeague", "")
                if liga not in ligas:
                    continue

                hora_utc = e.get("strTime", "00:00:00")
                hora_local = hora_utc[:5] if len(hora_utc) >= 5 else hora_utc

                partidos.append({
                    "sport": DEPORTE_MAP.get(liga, "FÚTBOL"),
                    "league": liga,
                    "game_id": f"{DEPORTE_MAP.get(liga, 'GEN').replace(' ', '')}_{e.get('idEvent', 'x')}",
                    "home": {"nombre": e.get("strHomeTeam", "Desconocido")},
                    "away": {"nombre": e.get("strAwayTeam", "Desconocido")},
                    "hora": hora_local,
                    "fecha": hoy,
                    "venue": e.get("strVenue", "N/A"),
                    "status": e.get("strStatus", "NS"),
                    "injuries": [],
                    "stats": {},
                })
                log.info(f"✅ {liga}: {e.get('strHomeTeam')} vs {e.get('strAwayTeam')}")
        except Exception as ex:
            log.error(f"❌ Error consultando {sport_key}: {ex}")

    log.info(f"📊 Total de partidos reales encontrados: {len(partidos)}")
    return partidos


def analizar_partido(partido):
    import time
    fecha_hoy = datetime.now(timezone.utc).strftime("%d/%m/%Y")
    prompt_texto = prompts.construir(partido["sport"], fecha_hoy, json.dumps(partido, ensure_ascii=False))

    intentos = 3
    for intento in range(1, intentos + 1):
        try:
            respuesta = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt_texto,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                ),
            )
            analisis = json.loads(respuesta.text)
            log.info(f"✅ Análisis OK para {partido['game_id']} (intento {intento})")
            return analisis
        except Exception as e:
            log.warning(f"⚠️ Intento {intento}/{intentos} falló: {e}")
            if intento < intentos:
                time.sleep(15)

    raise Exception(f"❌ Falló definitivamente: {partido['game_id']}")


def guardar_en_firestore(partido, analisis):
    try:
        pronostico = analisis.get("seccion7_pronostico", {})
        doc_ref = db.collection("matches").document(partido["game_id"])
        doc_ref.set({
            "game_id": partido["game_id"],
            "sport": partido["sport"],
            "league": partido.get("league", ""),
            "home": partido["home"]["nombre"],
            "away": partido["away"]["nombre"],
            "hora": partido.get("hora", ""),
            "fecha": partido.get("fecha", ""),
            "analisis": analisis,
            "prob_local": pronostico.get("prob_local", 0),
            "prob_empate": pronostico.get("prob_empate", 0),
            "prob_visitante": pronostico.get("prob_visitante", 0),
            "confianza": pronostico.get("nivel_confianza", "BAJA"),
            "marcador_estimado": pronostico.get("marcador_estimado", "N/D"),
            "actualizado_en": firestore.SERVER_TIMESTAMP,
        })
        log.info(f"💾 Guardado: {partido['home']['nombre']} vs {partido['away']['nombre']}")
    except Exception as e:
        log.error(f"❌ Error guardando en Firestore: {e}")
        raise


def main():
    log.info("🚀 INICIANDO ANÁLISIS DEPORTIVO AUTOMÁTICO")
    partidos = obtener_partidos()

    if not partidos:
        log.warning("⚠️ No hay partidos hoy. Cerrando sin generar análisis.")
        return

    exitos, fallos = 0, 0
    for p in partidos:
        try:
            analisis = analizar_partido(p)
            guardar_en_firestore(p, analisis)
            exitos += 1
        except Exception as e:
            log.error(f"❌ Falló {p['game_id']}: {e}")
            fallos += 1

    log.info(f"🏁 FIN | Éxitos: {exitos} | Fallos: {fallos}")


if __name__ == "__main__":
    main()
