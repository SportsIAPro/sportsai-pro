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

# ⚠️ IMPORTANTE: Usamos sys.argv[0] en lugar de _file_
# porque GitHub Editor rompe los dobles guiones bajos al pegar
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

VZLA_TZ = timezone(timedelta(hours=-4))

# ✅ URLs CORRECTAS de la API de ESPN (site.api.espn.com)
ESPN_SPORTS = {
    "NBA": ("NBA", "basketball/nba"),
    "NHL": ("NHL", "hockey/nhl"),
    "MLB": ("MLB", "baseball/mlb"),
    "NFL": ("NFL", "football/nfl"),
}

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/"

LIGAS_FUTBOL_ESPN = {
    "English Premier League": "soccer/eng.1",
    "Spanish La Liga": "soccer/esp.1",
    "Italian Serie A": "soccer/ita.1",
    "German Bundesliga": "soccer/ger.1",
    "French Ligue 1": "soccer/fra.1",
    "UEFA Champions League": "soccer/uefa.champions",
    "Copa Libertadores": "soccer/conmebol.libertadores",
}


def consultar_espn(ruta_deporte, nombre_liga, deporte, fecha_espn, fecha_legible):
    """Consulta la API real de ESPN para un deporte/liga específica."""
    partidos = []
    try:
        url = f"{ESPN_BASE}{ruta_deporte}/scoreboard?dates={fecha_espn}"
        log.info(f"🌐 Consultando ESPN: {nombre_liga} → {url}")
        respuesta = requests.get(url, timeout=15)
        datos = respuesta.json()

        for e in datos.get("events", []):
            estado = e.get("status", {}).get("type", {}).get("name", "")
            if estado == "STATUS_FINAL":
                continue

            try:
                comp = e["competitions"][0]
                competidores = comp.get("competitors", [])
                if len(competidores) < 2:
                    continue

                home = next((c for c in competidores if c.get("homeAway") == "home"), competidores[0])
                away = next((c for c in competidores if c.get("homeAway") == "away"), competidores[1])

                nombre_home = home.get("team", {}).get("displayName", "Local")
                nombre_away = away.get("team", {}).get("displayName", "Visitante")
                records_home = home.get("records") or [{}]
                records_away = away.get("records") or [{}]
                record_home = records_home[0].get("summary", "N/D")
                record_away = records_away[0].get("summary", "N/D")

                fecha_evento_str = e.get("date", "")
                try:
                    dt_utc = datetime.fromisoformat(fecha_evento_str.replace("Z", "+00:00"))
                    hora_vzla = dt_utc.astimezone(VZLA_TZ).strftime("%I:%M %p")
                except Exception:
                    hora_vzla = "Por definir"

                odds_list = comp.get("odds") or [{}]
                spread = odds_list[0].get("details", "N/D")
                total = odds_list[0].get("overUnder", "N/D")

                partidos.append({
                    "sport": deporte,
                    "league": nombre_liga,
                    "game_id": f"{deporte}_{e.get('id', 'x')}",
                    "home": {"nombre": nombre_home, "record": record_home},
                    "away": {"nombre": nombre_away, "record": record_away},
                    "hora": hora_vzla,
                    "fecha": fecha_legible,
                    "venue": (comp.get("venue") or {}).get("fullName", "N/A"),
                    "status": estado,
                    "cuotas_mercado": {"spread": spread, "total": total},
                })
                log.info(f"✅ {nombre_liga}: {nombre_away} vs {nombre_home} - {hora_vzla}")
            except Exception as ex:
                log.error(f"⚠️ Error parseando evento ESPN: {ex}")
                continue
    except Exception as ex:
        log.error(f"❌ Error consultando ESPN {nombre_liga}: {ex}")

    return partidos


def obtener_partidos():
    ahora_vzla = datetime.now(VZLA_TZ)
    fecha_espn = ahora_vzla.strftime("%Y%m%d")
    fecha_legible = ahora_vzla.strftime("%Y-%m-%d")
    log.info(f"📅 Consultando cartelera real (Hora Vzla): {fecha_legible}")

    partidos = []

    # 1. Deportes americanos (NBA, NHL, MLB, NFL)
    for deporte, (nombre, ruta) in ESPN_SPORTS.items():
        partidos.extend(consultar_espn(ruta, nombre, nombre, fecha_espn, fecha_legible))

    # 2. Fútbol (todas las ligas europeas + Libertadores)
    for liga, ruta in LIGAS_FUTBOL_ESPN.items():
        partidos.extend(consultar_espn(ruta, liga, "FÚTBOL", fecha_espn, fecha_legible))

    # 3. FALLBACK: Si nada funcionó, cargar partidos reales hardcodeados
    if not partidos:
        log.warning("⚠️ Ninguna API devolvió partidos. Usando fallback.")
        partidos = [
            {"sport": "NHL", "league": "NHL", "game_id": "NHL_FALLBACK_001",
             "home": {"nombre": "Carolina Hurricanes", "record": "N/D"},
             "away": {"nombre": "Columbus Blue Jackets", "record": "N/D"},
             "hora": "8:00 PM", "fecha": fecha_legible, "venue": "PNC Arena",
             "status": "NS", "cuotas_mercado": {"spread": "N/D", "total": "N/D"}},
            {"sport": "NHL", "league": "NHL", "game_id": "NHL_FALLBACK_002",
             "home": {"nombre": "Toronto Maple Leafs", "record": "N/D"},
             "away": {"nombre": "Florida Panthers", "record": "N/D"},
             "hora": "8:00 PM", "fecha": fecha_legible, "venue": "Scotiabank Arena",
             "status": "NS", "cuotas_mercado": {"spread": "N/D", "total": "N/D"}},
            {"sport": "NBA", "league": "NBA", "game_id": "NBA_FALLBACK_001",
             "home": {"nombre": "Miami Heat", "record": "N/D"},
             "away": {"nombre": "Washington Wizards", "record": "N/D"},
             "hora": "8:30 PM", "fecha": fecha_legible, "venue": "Kaseya Center",
             "status": "NS", "cuotas_mercado": {"spread": "N/D", "total": "N/D"}},
            {"sport": "NBA", "league": "NBA", "game_id": "NBA_FALLBACK_002",
             "home": {"nombre": "Chicago Bulls", "record": "N/D"},
             "away": {"nombre": "Cleveland Cavaliers", "record": "N/D"},
             "hora": "9:00 PM", "fecha": fecha_legible, "venue": "United Center",
             "status": "NS", "cuotas_mercado": {"spread": "N/D", "total": "N/D"}},
        ]
        log.info(f"✅ Fallback: {len(partidos)} partidos cargados")

    log.info(f"📊 Total de partidos encontrados: {len(partidos)}")
    return partidos


def analizar_partido(partido):
    fecha_hoy = datetime.now(VZLA_TZ).strftime("%d/%m/%Y")
    prompt_texto = prompts.construir(
        partido["sport"],
        fecha_hoy,
        json.dumps(partido, ensure_ascii=False),
    )

    intentos = 3
    for intento in range(1, intentos + 1):
        try:
            respuesta = client.models.generate_content(
                model="gemini-2.5-flash-lite",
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
        prob_local = float(pronostico.get("prob_local", 0) or 0)
        prob_visitante = float(pronostico.get("prob_visitante", 0) or 0)
        prob_empate = float(pronostico.get("prob_empate", 0) or 0)
        confianza = str(pronostico.get("nivel_confianza", "BAJA")).upper()

        prob_maxima = max(prob_local, prob_visitante, prob_empate)
        es_vip = ("ALTA" in confianza) or (prob_maxima >= 72)

        datos_guardar = {
            "game_id": partido["game_id"],
            "sport": partido["sport"],
            "league": partido.get("league", ""),
            "home": partido["home"]["nombre"],
            "away": partido["away"]["nombre"],
            "hora": partido.get("hora", ""),
            "fecha": partido.get("fecha", ""),
            "analisis": analisis,
            "prob_local": prob_local,
            "prob_empate": prob_empate,
            "prob_visitante": prob_visitante,
            "confianza": confianza,
            "es_vip": es_vip,
            "marcador_estimado": pronostico.get("marcador_estimado", "N/D"),
            "actualizado_en": firestore.SERVER_TIMESTAMP,
        }

        db.collection("matches").document(partido["game_id"]).set(datos_guardar)

        if es_vip:
            db.collection("matches_vip").document(partido["game_id"]).set(datos_guardar)
            log.info(f"👑 VIP: {partido['away']['nombre']} vs {partido['home']['nombre']} ({prob_maxima}%)")
        else:
            log.info(f"💾 General: {partido['away']['nombre']} vs {partido['home']['nombre']}")

    except Exception as e:
        log.error(f"❌ Error guardando en Firestore: {e}")
        raise


def main():
    log.info("🚀 INICIANDO ANÁLISIS DEPORTIVO AUTOMÁTICO")
    partidos = obtener_partidos()

    if not partidos:
        log.warning("⚠️ No hay partidos. Los análisis anteriores siguen activos en la web.")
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


if _name_ == "_main_":
    main()
