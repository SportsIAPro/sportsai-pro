"""
KromoScore · backend/autoaprendizaje.py — ciclo de auto-mejora.
1) Busca pronósticos FALLADOS (ganador) recientes que aún no se analizaron.
2) Pide a Gemini una lección corta y concreta de por qué falló.
3) La guarda en lecciones_liga/<liga>; main.py la inyecta en el prompt de los próximos partidos de esa liga.
"""
import os
import json
import time
import logging
from datetime import datetime, timezone, timedelta

import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("aprende")
VZLA = timezone(timedelta(hours=-4))
MODELO_IA = os.environ.get("MODELO_IA", "gemini-3.5-flash-lite")
MAX_POR_CORRIDA = 12
MAX_LECCIONES = 8

info = json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"])
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def pedir_leccion(m, analisis):
    p = (analisis or {}).get("seccion7_pronostico", {})
    prompt = (
        "Eres auditor de un modelo de pronósticos deportivos. Un pronóstico FALLÓ.\n"
        f"Liga: {m.get('league')} | {m.get('away')} vs {m.get('home')}\n"
        f"Probabilidades del modelo: local {m.get('prob_local')}%, empate {m.get('prob_empate')}%, visitante {m.get('prob_visitante')}%\n"
        f"Pick: {p.get('pick_recomendado', '')}\nMarcador estimado: {m.get('marcador_estimado', p.get('marcador_estimado', ''))}\n"
        f"Resultado real: visitante {m.get('goles_visitante')} - local {m.get('goles_local')}\n"
        f"Razonamiento previo: {str((analisis or {}).get('cadena_razonamiento_quant', ''))[:600]}\n\n"
        "Responde con UNA sola lección accionable (máx 200 caracteres, en español) sobre qué factor se sobrevaloró o "
        "ignoró (ej. localía vs defensa cerrada, descanso, bajas) y cómo ajustar futuros pronósticos de esta liga. "
        "Sin saludos, sin comillas, sin inventar datos que no estén arriba."
    )
    resp = client.models.generate_content(model=MODELO_IA, contents=prompt,
                                          config=types.GenerateContentConfig(temperature=0.3))
    texto = (resp.text or "").strip().replace("\n", " ")
    if len(texto) < 20:
        raise ValueError("Lección vacía")
    return texto[:220]


def main():
    desde = (datetime.now(VZLA) - timedelta(days=4)).strftime("%Y-%m-%d")
    fallos = [d for d in db.collection("matches").where("resultado_ia", "==", "FALLO").stream()
              if (d.to_dict() or {}).get("fecha", "") >= desde and not (d.to_dict() or {}).get("leccion_hecha")]
    log.info(f"🔎 Fallos por analizar: {len(fallos)}")
    hechos = 0
    for d in fallos[:MAX_POR_CORRIDA]:
        m = d.to_dict() or {}
        try:
            analisis = m.get("analisis")
            if not analisis:
                v = db.collection("matches_vip").document(d.id).get()
                analisis = (v.to_dict() or {}).get("analisis") if v.exists else None
            if not analisis:
                d.reference.set({"leccion_hecha": True}, merge=True)
                continue
            leccion = pedir_leccion(m, analisis)
            ref = db.collection("lecciones_liga").document(str(m.get("league", "General")).replace("/", "-"))
            snap = ref.get()
            ls = (snap.to_dict() or {}).get("lecciones", []) if snap.exists else []
            ls = (ls + [leccion])[-MAX_LECCIONES:]
            ref.set({"liga": m.get("league"), "lecciones": ls, "actualizado_en": firestore.SERVER_TIMESTAMP})
            d.reference.set({"leccion_hecha": True}, merge=True)
            hechos += 1
            log.info(f"🧠 Lección {m.get('league')}: {leccion}")
            time.sleep(4)
        except Exception as e:
            log.warning(f"⚠️ No se pudo aprender de {d.id}: {e}")
    log.info(f"🏁 Lecciones guardadas: {hechos}")


if __name__ == "__main__":
    main()
