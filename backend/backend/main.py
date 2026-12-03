import os
import json
import logging
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types
import sys

# Configuramos el logging para ver qué pasa
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

# Conectamos con Firebase usando la clave secreta del entorno
cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()
log.info("✅ Conectado a Firebase")

# Conectamos con Gemini usando la clave del entorno
ai = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
log.info("✅ Conectado a Gemini IA")

# Importamos el prompt profesional que creamos antes
sys.path.append(os.path.dirname(os.path.abspath(_file_)))
import prompts

# Lista de partidos de prueba (luego esto vendrá de APIs reales)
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

# Función que analiza un partido con la IA
def analizar_partido(partido):
    datos = json.dumps(partido, ensure_ascii=False)
    prompt_texto = prompts.construir(partido["sport"], datos)
    
    respuesta = ai.models.generate_content(
        model="gemini-2.0-flash",
        contents=prompt_texto,
        config=types.GenerateContentConfig(
            system_instruction=prompts.SYSTEM,
            temperature=0.1,
            response_mime_type="application/json"
        )
    )
    
    analisis = json.loads(respuesta.text)
    return analisis

# Función que guarda el análisis en Firebase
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

# Función principal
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

if _name_ == "_main_":
    main()
