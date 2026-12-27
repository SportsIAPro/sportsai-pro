# -*- coding: utf-8 -*-
"""
KromoScore · backend/autoaprendizaje.py · v3.4 (Fusión completa, en 1 sola parte)
================================================================================
Modelo fijado en gemini-3.5-flash-lite con SDK google-genai y modo JSON.
Conserva FieldFilter, order_by+limit (con limit en fallback), fallback
matches_vip/matches, freno 429 y failover Groq.

Fusión v3.3 → v3.4:
  1. Paginación por cursor (start_after) y DIAS_VENTANA_FALLOS configurable
     (default 7) para superar el cuello de botella de un solo lote de 200 docs
     sin reventar cuota ni memoria (MAX_PAGINAS_SCAN).
  2. Muestreo estratificado en generar_lecciones_liga(): prioriza fallos
     recientes y de mayor edge_pct/confianza cuando hay > MAX_FALLOS_POR_LIGA.
  3. Verificación explícita de credencial de servicio Admin SDK (apoyo batch
     complementario a firestore.rules v3.1, no sustituto de reglas).
  4. Mantiene _extraer_lista_json(), _normalizar_fecha_vzla(), auditoría de
     mercados (GANAR/OVER/UNDER/RL/SPREAD/BTTS) y _marcar_leccion_hecha().
================================================================================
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
MAX_FALLOS_POR_LIGA = max(1, int(os.environ.get("MAX_FALLOS_POR_LIGA", "10")))
MAX_LECCIONES = max(1, int(os.environ.get("MAX_LECCIONES", "8")))
MAX_DOCS_SCAN = max(20, int(os.environ.get("MAX_DOCS_SCAN", "200")))
MAX_PAGINAS_SCAN = max(1, int(os.environ.get("MAX_PAGINAS_SCAN", "5")))
DIAS_VENTANA_FALLOS = max(1, int(os.environ.get("DIAS_VENTANA_FALLOS", "7")))

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")

info = json.loads(raw_creds)
if not isinstance(info, dict):
    raise RuntimeError("FIREBASE_CREDENTIALS_JSON debe ser un objeto JSON")
if not info.get("client_email") or not info.get("private_key"):
    raise RuntimeError("FIREBASE_CREDENTIALS_JSON debe ser una credencial de servicio válida (Admin SDK)")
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


def _normalizar_fecha_vzla(val):
    s = str(val or "").strip()
    if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    return ""


def _leccion_valida(texto):
    s = " ".join(str(texto or "").strip().strip('"').strip("'").split())
    if len(s) < 20:
        return ""
    s = re.sub(
        r"\b(probabilidad(?:es)?|acierto|confianza)\s*(?:de\s*)?(?:9\d|100)\s*%",
        r"\1 capeadas (<=84%)",
        s,
        flags=re.IGNORECASE,
    )
    return s[:220]


def _extraer_lista_json(texto):
    t = (texto or "").strip()
    if not t:
        return []
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```$", "", t)
    t = re.sub(r"^(?:json)?\s*", "", t, flags=re.IGNORECASE)

    data = None
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        ini_arr, fin_arr = t.find("["), t.rfind("]")
        ini_obj, fin_obj = t.find("{"), t.rfind("}")
        fragmento = ""
        if ini_arr != -1 and fin_arr > ini_arr and (ini_obj == -1 or ini_arr < ini_obj):
            fragmento = t[ini_arr:fin_arr + 1]
        elif ini_obj != -1 and fin_obj > ini_obj:
            fragmento = t[ini_obj:fin_obj + 1]
        if fragmento:
            try:
                data = json.loads(fragmento)
            except json.JSONDecodeError:
                try:
                    limpio = re.sub(r",\s*([}\]])", r"\1", fragmento)
                    data = json.loads(limpio)
                except Exception:
                    return []

    if isinstance(data, dict):
        data = data.get("lecciones") or []
    if not isinstance(data, list):
        return []
    salida = []
    for item in data[:2]:
        limpia = _leccion_valida(item)
        if limpia and limpia not in salida:
            salida.append(limpia)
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


def _iterar_fallos_paginados(col):
    """Recorre documentos FALLO con paginación por cursor y fallback seguro."""
    cursor = None
    soporta_cursor = True
    for _ in range(MAX_PAGINAS_SCAN):
        try:
            q = (
                db.collection(col)
                .where(filter=FieldFilter("resultado_ia", "==", "FALLO"))
                .order_by("fecha", direction=firestore.Query.DESCENDING)
                .limit(MAX_DOCS_SCAN)
            )
            if cursor is not None:
                q = q.start_after(cursor)
            docs = list(q.stream())
        except Exception:
            soporta_cursor = False
            docs = list(
                db.collection(col)
                .where(filter=FieldFilter("resultado_ia", "==", "FALLO"))
                .limit(MAX_DOCS_SCAN)
                .stream()
            )
        if not docs:
            break
        for snap in docs:
            yield snap
        if not soporta_cursor or len(docs) < MAX_DOCS_SCAN:
            break
        cursor = docs[-1]


def recolectar_fallos_por_liga():
    por_liga = {}
    sin_analisis = []
    vistos = set()
    limite_fecha = (datetime.now(VZLA) - timedelta(days=DIAS_VENTANA_FALLOS)).strftime("%Y-%m-%d")

    for col in ("matches", "historial"):
        for snap in _iterar_fallos_paginados(col):
            d = snap.to_dict() or {}
            gid = d.get("game_id") or snap.id
            if gid in vistos or d.get("leccion_hecha"):
                continue
            fecha = _normalizar_fecha_vzla(d.get("fecha"))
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
                "tipo_mercado": d.get("tipo_mercado") or pron.get("tipo_mercado", ""),
                "linea_mercado": d.get("linea_mercado") or pron.get("linea_mercado", ""),
                "edge_pct": d.get("edge_pct") if d.get("edge_pct") is not None else pron.get("edge_pct", ""),
                "nivel_confianza": d.get("nivel_confianza") or pron.get("nivel_confianza", ""),
                "pick": d.get("pick") or pron.get("pick_recomendado", ""),
                "razon_previa": razon,
            })

    return por_liga, sin_analisis


def _muestreo_estratificado_fallos(fallos):
    """Prioriza fallos recientes y con mayor edge/confianza cuando exceden MAX_FALLOS_POR_LIGA."""
    if len(fallos) <= MAX_FALLOS_POR_LIGA:
        return fallos

    def _score_prioridad(f):
        try:
            edge = float(f.get("edge_pct") or 0.0)
        except (TypeError, ValueError):
            edge = 0.0
        conf = {"ALTA": 3.0, "MEDIA": 2.0, "BAJA": 1.0}.get(str(f.get("nivel_confianza") or "").upper(), 0.0)
        return (f.get("fecha", ""), edge + conf)

    ordenados = sorted(fallos, key=_score_prioridad, reverse=True)
    return ordenados[:MAX_FALLOS_POR_LIGA]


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
                {
                    "role": "system",
                    "content": 'Eres un Head Quant auditor. Responde ÚNICAMENTE con JSON válido: {"lecciones": ["...", "..."]}.',
                },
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
    muestra = _muestreo_estratificado_fallos(fallos)
    resumen_fallos = []
    for f in muestra:
        linea = (
            f"- {f['fecha']} | Local: {f['home']} vs Visitante: {f['away']} | "
            f"Marcador final (Local-Visitante): {f['goles_local']}-{f['goles_visitante']}"
        )
        if f.get("marcador_estimado"):
            linea += f" | Marcador estimado: {f['marcador_estimado']}"
        linea += (
            f" | Probabilidades IA (1/X/2): {f['prob_local']}% / {f['prob_empate']}% / {f['prob_visitante']}%"
            f" | Mercado: {f.get('tipo_mercado') or 'N/D'} ({f.get('linea_mercado') or '-'})"
            f" | Edge: {f.get('edge_pct') if f.get('edge_pct') != '' else '-'}%"
            f" | Confianza: {f.get('nivel_confianza') or '-'}"
            f" | Pick: {f['pick'] or 'Ganador directo'}"
        )
        if f.get("razon_previa"):
            linea += f" | Síntesis previa: {f['razon_previa']}"
        resumen_fallos.append(linea)

    prompt = (
        f"Eres un Head Quant auditor de modelos deportivos especializado en {liga}.\n"
        f"Analiza estos pronósticos fallidos recientes (muestra {len(muestra)} de {len(fallos)} en ventana, "
        f"siempre en orden Local vs Visitante, VZLA UTC-4):\n"
        + "\n".join(resumen_fallos)
        + "\n\nIdentifica sesgos recurrentes (ej. sobrevalorar localía, ignorar bajas, subestimar empates, "
          "proyectar mal el marcador, elegir mal RL/SPREAD/OVER/UNDER/BTTS o ignorar rachas) y devuelve "
          "ÚNICAMENTE un arreglo JSON de strings con 1 o 2 lecciones cortas, concretas y accionables "
          "(mínimo 20 y máximo 220 caracteres cada una, respetando el tope realista <=84%) para mejorar "
          "los próximos pronósticos de esta liga. Sin comillas extras ni texto fuera del JSON.\n"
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


def _marcar_leccion_hecha(gid):
    for col in ("matches", "historial"):
        try:
            m_ref = db.collection(col).document(gid)
            if m_ref.get().exists:
                m_ref.set({"leccion_hecha": True}, merge=True)
        except Exception as ex:
            log.warning(f"⚠️ No se pudo marcar leccion_hecha en {col}/{gid}: {_censurar(ex)}")


def main():
    log.info(f"🧠 KromoScore Autoaprendizaje v3.4 · modelo={MODELO_IA} · ventana={DIAS_VENTANA_FALLOS}d")
    try:
        por_liga, sin_analisis = recolectar_fallos_por_liga()
    except Exception as ex:
        log.error(f"❌ Error recolectando fallos: {_censurar(ex)}")
        return

    for gid in sin_analisis:
        _marcar_leccion_hecha(gid)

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
                "fallos_detectados_ventana": len(fallos),
                "fallos_auditados_ultimo_ciclo": min(len(fallos), MAX_FALLOS_POR_LIGA),
                "zona_horaria": "America/Caracas",
                "actualizado_en": firestore.SERVER_TIMESTAMP,
            }, merge=True)

            for f in fallos:
                _marcar_leccion_hecha(f["game_id"])

            ligas_procesadas += 1
            log.info(
                f"📘 {liga}: {min(len(fallos), MAX_FALLOS_POR_LIGA)}/{len(fallos)} fallos auditados "
                f"en 1 llamada → {len(nuevas)} lecciones guardadas."
            )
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
