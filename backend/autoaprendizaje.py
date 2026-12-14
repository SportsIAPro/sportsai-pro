"""
KromoScore · backend/autoaprendizaje.py · v2.2 (Súper Versión Fusionada)
- Modelo fijado en gemini-3.5-flash-lite con SDK google-genai y modo JSON.
- Agrupa los fallos recientes (resultado_ia == "FALLO" y not leccion_hecha) por liga en matches e historial usando FieldFilter.
- Recupera el análisis previo desde matches o matches_vip (incluyendo marcador_estimado y razonamiento).
- Hace 1 sola llamada a Gemini por liga con response_mime_type="application/json" y orden Local vs Visitante.
- Guarda hasta 8 lecciones accionables (<= 220 chars, mín. 20 chars) en lecciones_liga/<liga> bajo la clave "lecciones".
- Freno inmediato (break) ante error 429 / RESOURCE_EXHAUSTED sin marcar los pendientes.
"""
import os
import json
import time
import logging
from datetime import datetime, timezone, timedelta

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("autoaprendizaje")

MODELO_IA = "gemini-3.5-flash-lite"
VZLA = timezone(timedelta(hours=-4))
PAUSA_ENTRE_LIGAS = float(os.environ.get("PAUSA_ENTRE_IA", "5"))
MAX_FALLOS_POR_LIGA = 10
MAX_LECCIONES = 8

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")

info = json.loads(raw_creds)
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()

api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
if not api_key:
    raise RuntimeError("Falta GEMINI_API_KEY en variables de entorno")
client = genai.Client(api_key=api_key)


def _es_error_429(err):
    txt = str(err).upper()
    return "429" in txt or "RESOURCE_EXHAUSTED" in txt or "QUOTA" in txt


def _extraer_lista_json(texto):
    t = (texto or "").strip()
    if not t:
        return []
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    ini, fin = t.find("["), t.rfind("]")
    if ini != -1 and fin > ini:
        t = t[ini:fin + 1]
    data = json.loads(t)
    if isinstance(data, dict):
        data = data.get("lecciones") or []
    if not isinstance(data, list):
        return []
    salida = []
    for item in data[:2]:
        s = " ".join(str(item or "").strip().strip('"').strip("'").split())
        if len(s) >= 20:
            salida.append(s[:220])
    return salida


def _obtener_analisis_y_marcador(d, gid):
    analisis = d.get("analisis")
    marcador_est = d.get("marcador_estimado", "")
    if not analisis:
        try:
            v = db.collection("matches_vip").document(gid).get()
            if v.exists:
                vd = v.to_dict() or {}
                analisis = vd.get("analisis")
                marcador_est = marcador_est or vd.get("marcador_estimado", "")
        except Exception:
            pass
    if not marcador_est and isinstance(analisis, dict):
        marcador_est = (analisis.get("seccion7_pronostico") or {}).get("marcador_estimado", "")
    return analisis or {}, marcador_est


def recolectar_fallos_por_liga():
    """Busca fallos recientes en matches e historial sin lección procesada y los agrupa por liga."""
    por_liga = {}
    sin_analisis = []
    vistos = set()
    limite_fecha = (datetime.now(VZLA) - timedelta(days=7)).strftime("%Y-%m-%d")

    for col in ("matches", "historial"):
        docs = db.collection(col).where(filter=FieldFilter("resultado_ia", "==", "FALLO")).stream()
        for snap in docs:
            d = snap.to_dict() or {}
            gid = d.get("game_id") or snap.id
            if gid in vistos or d.get("leccion_hecha"):
                continue
            fecha = str(d.get("fecha", ""))
            if fecha and fecha < limite_fecha:
                continue
            vistos.add(gid)

            analisis, marcador_est = _obtener_analisis_y_marcador(d, gid)
            if not analisis and col == "matches":
                sin_analisis.append(gid)
                continue

            pron = (analisis or {}).get("seccion7_pronostico") or {}
            razon = " ".join(str((analisis or {}).get("cadena_razonamiento_quant", "")).split())[:350]
            liga = (d.get("league") or d.get("sport") or "GENERAL").strip()

            por_liga.setdefault(liga, []).append({
                "game_id": gid,
                "fecha": fecha,
                "sport": d.get("sport", ""),
                "league": liga,
                "home": d.get("home", "Local"),
                "away": d.get("away", "Visitante"),
                "goles_local": d.get("goles_local", "-"),
                "goles_visitante": d.get("goles_visitante", "-"),
                "marcador_estimado": marcador_est,
                "prob_local": d.get("prob_local", 0),
                "prob_empate": d.get("prob_empate", 0),
                "prob_visitante": d.get("prob_visitante", 0),
                "pick": d.get("pick") or pron.get("pick_recomendado", ""),
                "razon_previa": razon,
            })

    return por_liga, sin_analisis


def generar_lecciones_liga(liga, fallos):
    """Ejecuta 1 sola llamada a Gemini para extraer 1-2 lecciones cuantitativas por liga."""
    resumen_fallos = []
    for f in fallos[:MAX_FALLOS_POR_LIGA]:
        linea = (
            f"- {f['fecha']} | Local: {f['home']} vs Visitante: {f['away']} | "
            f"Marcador final (Local-Visitante): {f['goles_local']}-{f['goles_visitante']}"
        )
        if f.get("marcador_estimado"):
            linea += f" | Marcador estimado: {f['marcador_estimado']}"
        linea += (
            f" | Probabilidades IA (1/X/2): {f['prob_local']}% / {f['prob_empate']}% / {f['prob_visitante']}%"
            f" | Pick: {f['pick'] or 'Ganador directo'}"
        )
        if f.get("razon_previa"):
            linea += f" | Síntesis previa: {f['razon_previa']}"
        resumen_fallos.append(linea)

    prompt = (
        f"Eres un Head Quant auditor de modelos deportivos especializado en {liga}.\n"
        f"Analiza estos pronósticos fallidos recientes (siempre en orden Local vs Visitante):\n"
        + "\n".join(resumen_fallos)
        + "\n\nIdentifica sesgos recurrentes (ej. sobrevalorar localía, ignorar bajas, subestimar empates, "
          "proyectar mal el marcador o ignorar rachas) y devuelve ÚNICAMENTE un arreglo JSON de strings con "
          "1 o 2 lecciones cortas, concretas y accionables (mínimo 20 y máximo 220 caracteres cada una) "
          "para mejorar los próximos pronósticos de esta liga. Sin comillas extras ni texto fuera del JSON.\n"
          'Ejemplo de formato exacto: ["Lección 1...", "Lección 2..."]'
    )

    config = types.GenerateContentConfig(temperature=0.2, response_mime_type="application/json")
    resp = client.models.generate_content(model=MODELO_IA, contents=prompt, config=config)
    return _extraer_lista_json(resp.text)


def main():
    log.info(f"🧠 KromoScore Autoaprendizaje v2.2 · modelo={MODELO_IA}")
    por_liga, sin_analisis = recolectar_fallos_por_liga()

    for gid in sin_analisis:
        try:
            db.collection("matches").document(gid).set({"leccion_hecha": True}, merge=True)
        except Exception:
            pass

    if not por_liga:
        log.info("✅ No hay fallos con análisis pendientes por auditar.")
        return

    ligas_procesadas = 0
    for liga, fallos in por_liga.items():
        try:
            nuevas = generar_lecciones_liga(liga, fallos)
            doc_id = liga.replace("/", "-")
            ref = db.collection("lecciones_liga").document(doc_id)
            snap = ref.get()
            anteriores = (snap.to_dict() or {}).get("lecciones", []) if snap.exists else []

            combinadas = list(anteriores)
            for lec in nuevas:
                if lec not in combinadas:
                    combinadas.append(lec)
            combinadas = combinadas[-MAX_LECCIONES:]

            ref.set({
                "league": liga,
                "lecciones": combinadas,
                "actualizado_en": firestore.SERVER_TIMESTAMP,
            }, merge=True)

            for f in fallos:
                gid = f["game_id"]
                for col in ("matches", "historial"):
                    try:
                        m_ref = db.collection(col).document(gid)
                        if m_ref.get().exists:
                            m_ref.set({"leccion_hecha": True}, merge=True)
                    except Exception:
                        pass

            ligas_procesadas += 1
            log.info(f"📘 {liga}: {len(fallos)} fallos auditados en 1 llamada → {len(nuevas)} lecciones guardadas.")
            if PAUSA_ENTRE_LIGAS > 0:
                time.sleep(PAUSA_ENTRE_LIGAS)

        except Exception as e:
            if _es_error_429(e):
                log.error("🛑 Cuota Gemini agotada (429) en autoaprendizaje: deteniendo ciclo sin marcar pendientes.")
                break
            log.error(f"❌ Error auditando liga {liga}: {e}")

    log.info(f"🏁 Autoaprendizaje finalizado | Ligas auditadas: {ligas_procesadas}/{len(por_liga)}")


if __name__ == "__main__":
    main()
