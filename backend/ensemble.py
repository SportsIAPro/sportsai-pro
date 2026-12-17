# -- coding: utf-8 --
"""
KromoScore - Ensemble selectivo Gemini + Groq
- Modelo 1: Gemini (Google AI Studio) — gemini-3.5-flash-lite
- Modelo 2: Groq (Llama/GPT OSS) — openai/gpt-oss-120b
- Promedia probabilidades y calcula confianza del consenso
- Si un modelo falla, usa el otro (fallback elegante)

⚠️ IMPORTANTE sobre gemini-3.5-flash-lite:
- NO soporta temperature personalizado (sería ignorado)
- NO soporta frequencyPenalty ni presencePenalty (daría error 400)
- Solo enviamos generationConfig con maxOutputTokens y responseMimeType

⚠️ IMPORTANTE sobre Groq (openai/gpt-oss-120b):
- Endpoint OpenAI-compatible: https://api.groq.com/openai/v1/chat/completions
- Soporta temperature, max_completion_tokens, top_p, reasoning_effort
- response_format: {"type": "json_object"} compatible
"""
import os
import json
import time
import re
from typing import Dict, Any, Optional, Tuple

try:
    import requests  # type: ignore
except Exception:
    requests = None

# ---------- Configuración ----------
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

PAUSA_REINTENTO = float(os.environ.get("ENSEMBLE_PAUSA", "4.2"))
TIMEOUT = float(os.environ.get("ENSEMBLE_TIMEOUT", "60"))


# ---------- Llamada a Gemini ----------
def _llamar_gemini(prompt: str, system_prompt: str) -> Dict[str, Any]:
    """
    Llama a Gemini y devuelve el JSON parseado. {} si falla.
    Compatible con gemini-3.5-flash-lite:
    - NO incluimos temperature (sería ignorado)
    - NO incluimos frequencyPenalty ni presencePenalty (daría error 400)
    """
    if not GEMINI_API_KEY or requests is None:
        return {}

    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}")
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "generationConfig": {
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
        },
    }
    for intento in range(3):
        try:
            r = requests.post(url, json=body, timeout=TIMEOUT)
            if r.status_code == 429:
                time.sleep(PAUSA_REINTENTO * (intento + 1))
                continue
            if r.status_code == 400:
                try:
                    err_msg = r.json().get("error", {}).get("message", "")
                    print(f"  [Gemini 400] {err_msg}")
                except Exception:
                    pass
                time.sleep(2.0)
                continue
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            texto = (data["candidates"][0]["content"]["parts"][0].get("text") or "")
            return _parsear_json(texto)
        except Exception as e:
            print(f"  [Gemini excepción] {e}")
            time.sleep(2.0)
    return {}


# ---------- Llamada a Groq ----------
def _llamar_groq(prompt: str, system_prompt: str) -> Dict[str, Any]:
    """Llama a Groq (openai/gpt-oss-120b) y devuelve el JSON parseado. {} si falla."""
    if not GROQ_API_KEY or requests is None:
        return {}

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.35,
        "max_completion_tokens": 2048,
        "top_p": 1,
        "reasoning_effort": "medium",
        "response_format": {"type": "json_object"},
    }
    for intento in range(3):
        try:
            r = requests.post(GROQ_URL, headers=headers, json=body, timeout=TIMEOUT)
            if r.status_code == 429:
                time.sleep(PAUSA_REINTENTO * (intento + 1))
                continue
            if r.status_code == 401:
                print("  [Groq 401] API key inválida")
                return {}
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            texto = (data["choices"][0]["message"]["content"] or "")
            return _parsear_json(texto)
        except Exception as e:
            print(f"  [Groq excepción] {e}")
            time.sleep(2.0)
    return {}


# ---------- Parseo robusto ----------
def _parsear_json(texto: str) -> Dict[str, Any]:
    if not texto:
        return {}
    t = texto.strip()
    t = re.sub(r"^(?:json)?\s*", "", t)
    t = re.sub(r"\s*$", "", t)
    i = t.find("{")
    j = t.rfind("}")
    if i == -1 or j == -1 or j <= i:
        return {}
    try:
        return json.loads(t[i:j+1])
    except Exception:
        try:
            limpio = re.sub(r",\s*([}\]])", r"\1", t[i:j+1])
            return json.loads(limpio)
        except Exception:
            return {}


# ---------- Ensemble: combinar 2 respuestas ----------
def _promediar_probs(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    """
    Promedia probabilidades de 2 respuestas.
    Si una falta, usa la otra. Si ambas faltan, retorna {}.
    """
    if not a and not b:
        return {}
    if not a:
        return dict(b)
    if not b:
        return dict(a)

    def _num(x, default=0):
        try:
            return float(x)
        except Exception:
            return default

    prob_local = (_num(a.get("prob_local")) + _num(b.get("prob_local"))) / 2.0
    prob_empate = (_num(a.get("prob_empate")) + _num(b.get("prob_empate"))) / 2.0
    prob_visitante = (_num(a.get("prob_visitante")) + _num(b.get("prob_visitante"))) / 2.0
    prob_pick = (_num(a.get("prob_pick")) + _num(b.get("prob_pick"))) / 2.0

    pick_a = (a.get("pick_recomendado") or "").strip()
    pick_b = (b.get("pick_recomendado") or "").strip()
    if pick_a.lower() == pick_b.lower() and pick_a:
        pick_final = pick_a
        tipo_final = a.get("tipo_mercado") or b.get("tipo_mercado") or "GANAR"
        linea_final = a.get("linea_mercado") or b.get("linea_mercado") or ""
    else:
        if _num(a.get("prob_pick")) >= _num(b.get("prob_pick")):
            pick_final = pick_a or pick_b
            tipo_final = a.get("tipo_mercado") or "GANAR"
            linea_final = a.get("linea_mercado") or ""
        else:
            pick_final = pick_b or pick_a
            tipo_final = b.get("tipo_mercado") or "GANAR"
            linea_final = b.get("linea_mercado") or ""

    orden_sem = {"verde": 0, "amarillo": 1, "rojo": 2}
    sem_a = (a.get("semaforo") or "amarillo").lower()
    sem_b = (b.get("semaforo") or "amarillo").lower()
    sem_final = sem_a if orden_sem.get(sem_a, 1) >= orden_sem.get(sem_b, 1) else sem_b

    return {
        "prob_local": int(round(prob_local)),
        "prob_empate": int(round(prob_empate)),
        "prob_visitante": int(round(prob_visitante)),
        "prob_pick": int(round(prob_pick)),
        "pick_recomendado": pick_final,
        "tipo_mercado": tipo_final,
        "linea_mercado": linea_final,
        "semaforo": sem_final,
        "es_banquero": bool(prob_pick >= 75),
        "justificacion_vip": (
            a.get("justificacion_vip") if _num(a.get("prob_pick")) >= _num(b.get("prob_pick"))
            else b.get("justificacion_vip")
        ) or "",
        "seccion2_bajas": a.get("seccion2_bajas") or b.get("seccion2_bajas") or {},
        "seccion6_mercados": a.get("seccion6_mercados") or b.get("seccion6_mercados") or [],
        "cadena_razonamiento_quant": (
            a.get("cadena_razonamiento_quant") if _num(a.get("prob_pick")) >= _num(b.get("prob_pick"))
            else b.get("cadena_razonamiento_quant")
        ) or "",
        "marcador_estimado": a.get("marcador_estimado") or b.get("marcador_estimado") or "",
        "nivel_confianza": a.get("nivel_confianza") or b.get("nivel_confianza") or "MEDIA",
        "_ensemble": {
            "modelos": {
                "gemini": {
                    "pick": pick_a,
                    "prob_pick": _num(a.get("prob_pick")),
                    "prob_local": _num(a.get("prob_local")),
                    "prob_visitante": _num(a.get("prob_visitante")),
                    "tipo_mercado": a.get("tipo_mercado"),
                },
                "groq": {
                    "pick": pick_b,
                    "prob_pick": _num(b.get("prob_pick")),
                    "prob_local": _num(b.get("prob_local")),
                    "prob_visitante": _num(b.get("prob_visitante")),
                    "tipo_mercado": b.get("tipo_mercado"),
                },
            },
            "coinciden_pick": bool(pick_a.lower() == pick_b.lower() and pick_a),
            "diferencia_prob": round(abs(_num(a.get("prob_pick")) - _num(b.get("prob_pick"))), 1),
        },
    }


def _calcular_confianza(ensemble_data: Dict[str, Any]) -> str:
    """
    Confianza del consenso:
    - alta: coinciden pick Y diferencia de prob < 5%
    - media: coinciden pick Y diferencia 5-15%, O difieren pick pero prob similar
    - baja: difieren pick Y diferencia > 15%
    """
    meta = ensemble_data.get("_ensemble", {})
    coinciden = meta.get("coinciden_pick", False)
    diff = meta.get("diferencia_prob", 0)

    if coinciden and diff < 5:
        return "alta"
    if coinciden and diff < 15:
        return "media"
    if not coinciden and diff < 10:
        return "media"
    return "baja"


# ---------- Función pública ----------
def analizar_ensemble(
    prompt: str,
    system_prompt: str,
    solo_gemini: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """
    Llama a los 2 modelos (o solo Gemini si solo_gemini=True),
    promedia y calcula confianza.
    
    Args:
        prompt: prompt del partido
        system_prompt: system prompt
        solo_gemini: si True, solo llama a Gemini (para partidos no-top)
    
    Retorna (respuesta_ensemble, confianza).
    confianza: "alta" | "media" | "baja" | "sin_datos"
    """
    resp_gemini = _llamar_gemini(prompt, system_prompt)
    
    if solo_gemini:
        if not resp_gemini:
            return {}, "sin_datos"
        resp_gemini["_confianza"] = "media"
        return resp_gemini, "media"
    
    resp_groq = _llamar_groq(prompt, system_prompt)
    
    if not resp_gemini and not resp_groq:
        return {}, "sin_datos"
    
    ensemble = _promediar_probs(resp_gemini, resp_groq)
    confianza = _calcular_confianza(ensemble)
    ensemble["_confianza"] = confianza
    
    return ensemble, confianza
