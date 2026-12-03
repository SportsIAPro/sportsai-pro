import os
import json
import logging
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()
log.info("✅ Conectado a Firebase")

ai = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
log.info("✅ Conectado a Gemini IA")

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import prompts

def obtener_partidos():
    return [
        {
            "sport": "NBA",
            "game_id": "001",
            "home": {"nombre": "Los Angeles Lakers"},
            "away": {"nombre": "Boston Celtics"},
            "injuries": [
                {"jugador": "LeBron James", "equipo": "local", "estado": "OUT", "motivo": "Lesión de tobillo"}
            ]
        },
        {
            "sport": "FUTBOL",
            "game_id": "002",
            "home": {"nombre": "Real Madrid"},
            "away": {"nombre": "Barcelona"},
            "injuries": []
        }
    ]

def analizar_partido(partido):
    import time
    datos = json.dumps(partido, ensure_ascii=False)
    prompt_texto = prompts.construir(partido["sport"], datos)
    
    intentos = 3
    for intento in range(1, intentos + 1):
        try:
            respuesta = ai.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt_texto,
                config=types.GenerateContentConfig(
                    system_instruction=prompts.SYSTEM,
                    temperature=0.1,
                    response_mime_type="application/json"
                )
            )
            analisis = json.loads(respuesta.text)
            log.info(f"✅ Análisis completado para {partido['game_id']} (intento {intento})")
            return analisis
        except Exception as e:
            log.warning(f"⚠️ Intento {intento}/{intentos} falló para {partido['game_id']}: {e}")
            if intento < intentos:
                log.info(f"⏳ Esperando 15 segundos antes de reintentar...")
                time.sleep(15)
    
    raise Exception(f"❌ Falló después de {intentos} intentos para {partido['game_id']}")

def guardar_en_firebase(partido, analisis):
    doc_id = f"{partido['sport']}_{partido['game_id']}"
    db.collection("matches").document(doc_id).set({
        "sport": partido["sport"],
        "home": partido["home"]["nombre"],
        "away": partido["away"]["nombre"],
        "analisis": analisis,
        "fecha": datetime.now().isoformat(),
        "confianza": analisis.get("seccion7_pronostico", {}).get("confianza", "MEDIA"),
        "requiere_vip": True
    })

def main():
    log.info("🧠 INICIANDO ANÁLISIS DEPORTIVO AUTOMÁTICO")
    partidos = obtener_partidos()
    log.info(f"📅 Partidos a analizar: {len(partidos)}")
    
    exito = 0
    fallo = 0
    
    for p in partidos:
        etiqueta = f"{p['home']['nombre']} vs {p['away']['nombre']}"
        try:
            log.info(f"🔍 Analizando: {etiqueta}")
            analisis = analizar_partido(p)
            guardar_en_firebase(p, analisis)
            log.info(f"✅ Guardado: {etiqueta} | Confianza: {analisis['seccion7_pronostico']['confianza']}")
            exito += 1
        except Exception as e:
            log.error(f"❌ Falló {etiqueta}: {e}")
            fallo += 1
    
    log.info(f"🏁 FIN | Éxitos: {exito} | Fallos: {fallo}")

if __name__ == "__main__":
    main()
