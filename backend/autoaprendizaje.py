# -*- coding: utf-8 -*-
"""
KromoScore · backend/autoaprendizaje.py · v3.0 (Completo, en 1 sola parte)
============================================================================
Modelo fijado en gemini-3.5-flash-lite con SDK google-genai y modo JSON.
Conserva FieldFilter, order_by+limit (con limit en fallback), fallback
matches_vip/matches, freno 429 y failover Groq.

Cambios v2.6 → v3.0:
  1. _extraer_lista_json() usa regex para quitar backticks (como ensemble.py).
     Resuelve ```json\n[...]\n``` con newlines.
  2. main(): marca leccion_hecha=True también en historial (antes solo en matches).
  3. Comentarios explicativos.
============================================================================
"""
import os
import re
import json
import time
import logging
from datetime import datetime, timezone, timedelta

import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("autoaprendizaje")

MODELO_IA = (os.environ.get("MODELO_IA") or "gemini-3.5-flash-lite").strip()
VZLA = timezone(timedelta(hours=-4))
PAUSA_ENTRE_LIGAS = max(0.0, float(os.environ.get("PAUSA_ENTRE_IA", "5")))
MAX_FALLOS_POR_LIGA = 10
MAX_LECCIONES = 8
MAX_DOCS_SCAN = 200

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")

info = json.loads(raw_creds)
if not isinstance(info, dict):
    raise RuntimeError("FIREBASE_CREDENTIALS_JSON debe ser un objeto JSON")
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()

api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
client = genai.Client(api_key=api_key) if api_key else None

GROQ_API_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
GROQ_MODEL = (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


def _censurar(txt):
    out = str(txt or "")
    for secret in (api_key, GROQ_API_KEY):
        if secret:
            out = out.replace(secret, "***")
    return out


def _doc_id_seguro(liga):
    return re.sub(r"[^A-Za-z0-9_.-]", "-", str(liga or "GENERAL"))[:100]


def _es_error_429(err):
    txt = str(err).upper()
    return "429" in txt or "RESOURCE_EXHAUSTED" in txt or "QUOTA" in txt


def _extraer_lista_json(texto):
    t = (texto or "").strip()
    if not t:
        return []
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```$", "", t)
    t = re.sub(r"^(?:json)?\s*", "", t, flags=re.IGNORECASE)
    ini, fin = t.find("["), t.rfind("]")
    if ini != -1 and fin > ini:
        t = t[ini:fin + 1]
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        try:
            limpio = re.sub(r",\s*([}\]])", r"\1", t)
            data = json.loads(limpio)
        except Exception:
            return []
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
    marcador_est = str(d.get("marcador_estimado") or "").strip()
    if not analisis and gid:
        for col in ("matches_vip", "matches"):
            try:
                v = db.collection(col).document(gid).get()
                if v.exists:
                    vd = v.to_dict() or {}
                    analisis = vd.get("analisis")
                    marcador_est = marcador_est or str(vd.get("marcador_estimado") or "").strip()
                    if analisis:
                        break
            except Exception:
                pass
    if not marcador_est and isinstance(analisis, dict):
        marcador_est = str((analisis.get("seccion7_pronostico") or {}).get("marcador_estimado") or "").strip()
    return analisis or {}, marcador_est


def recolectar_fallos_por_liga():
    por_liga = {}
    sin_analisis = []
    vistos = set()
    limite_fecha = (datetime.now(VZLA) - timedelta(days=7)).strftime("%Y-%m-%d")

    for col in ("matches", "historial"):
        try:
            query = (
                db.collection(col)
                .where(filter=FieldFilter("resultado_ia", "==", "FALLO"))
                .order_by("fecha", direction=firestore.Query.DESCENDING)
                .limit(MAX_DOCS_SCAN)
            )
            docs = list(query.stream())
        except Exception:
            docs = list(
                db.collection(col)
                .where(filter=FieldFilter("resultado_ia", "==", "FALLO"))
                .limit(MAX_DOCS_SCAN)
                .stream()
            )
        for snap in docs:
            d = snap.to_dict() or {}
            gid = d.get("game_id") or snap.id
            if gid in vistos or d.get("leccion_hecha"):
                continue
            fecha = str(d.get("fecha", ""))
            if not fecha or fecha < limite_fecha:
                continue
            vistos.add(gid)

            analisis, marcador_est = _obtener_analisis_y_marcador(d, gid)
            if not analisis:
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


def _fallback_groq(prompt):
    if not GROQ_API_KEY:
        return []
    try:
        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        }
        body = {
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": "Eres un Head Quant auditor. Responde ÚNICAMENTE con un arreglo JSON de strings."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_completion_tokens": 1024,
            "response_format": {"type": "json_object"},
        }
        with requests.Session() as s:
            r = s.post(GROQ_URL, headers=headers, json=body, timeout=30)
        if r.status_code != 200:
            return []
        data = r.json() or {}
        texto = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return _extraer_lista_json(texto)
    except Exception as ex:
        log.warning(f"⚠️ Fallback Groq falló: {_censurar(ex)}")
        return []


def generar_lecciones_liga(liga, fallos):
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

    if client is None:
        return _fallback_groq(prompt)

    try:
        config = types.GenerateContentConfig(temperature=0.2, response_mime_type="application/json")
        resp = client.models.generate_content(model=MODELO_IA, contents=prompt, config=config)
        return _extraer_lista_json(resp.text)
    except Exception as e:
        if _es_error_429(e):
            raise
        log.warning(f"⚠️ Gemini falló en {liga}: {_censurar(e)}. Intentando fallback Groq.")
        return _fallback_groq(prompt)


def main():
    log.info(f"🧠 KromoScore Autoaprendizaje v3.0 · modelo={MODELO_IA}")
    try:
        por_liga, sin_analisis = recolectar_fallos_por_liga()
    except Exception as ex:
        log.error(f"❌ Error recolectando fallos: {_censurar(ex)}")
        return

    for gid in sin_analisis:
        for col in ("matches", "historial"):
            try:
                m_ref = db.collection(col).document(gid)
                if m_ref.get().exists:
                    m_ref.set({"leccion_hecha": True}, merge=True)
            except Exception as ex:
                log.warning(f"⚠️ No se pudo marcar leccion_hecha en {col}/{gid}: {_censurar(ex)}")

    if not por_liga:
        log.info("✅ No hay fallos con análisis pendientes por auditar.")
        return

    ligas_procesadas = 0
    for liga, fallos in por_liga.items():
        try:
            nuevas = generar_lecciones_liga(liga, fallos)
            doc_id = _doc_id_seguro(liga)
            ref = db.collection("lecciones_liga").document(doc_id)
            anteriores = []
            try:
                snap = ref.get()
                if snap.exists:
                    raw_lec = (snap.to_dict() or {}).get("lecciones", [])
                    if isinstance(raw_lec, list):
                        anteriores = raw_lec
            except Exception:
                anteriores = []

            combinadas = [str(x).strip() for x in anteriores if str(x or "").strip()]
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
            log.error(f"❌ Error auditando liga {liga}: {_censurar(e)}")

    log.info(f"🏁 Autoaprendizaje finalizado | Ligas auditadas: {ligas_procesadas}/{len(por_liga)}")


if __name__ == "__main__":
    main()
