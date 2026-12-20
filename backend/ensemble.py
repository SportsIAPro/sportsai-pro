# -*- coding: utf-8 -*-
"""
KromoScore - Ensemble selectivo Gemini + Groq · v2.1
- Modelo 1: Gemini (Google AI Studio) — gemini-3.5-flash-lite
- Modelo 2: Groq (Llama/GPT OSS) — openai/gpt-oss-120b
- Promedia probabilidades y calcula confianza del consenso
- Si un modelo falla, usa el otro (fallback elegante)
- Cap 50-84% en probabilidades (regla de oro #2)
- Manejo de 401/403 en Gemini (sin reintentar)
- Validación de candidates/choices vacíos
- Parseo robusto de JSON con backticks y comillas simples
- Logging con logging (no print)
- API keys leídas en runtime (no al importar)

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
import logging
from typing import Dict, Any, Optional, Tuple

try:
    import requests  # type: ignore
except Exception:
    requests = None

log = logging.getLogger("ensemble")

CAP_PROB_MIN = 50
CAP_PROB_MAX = 84


def _gemini_key():
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def _gemini_model():
    return (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()


def _groq_key():
    return (os.environ.get("GROQ_API_KEY") or "").strip()


def _groq_model():
    return (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()


def _pausa():
    return float(os.environ.get("ENSEMBLE_PAUSA", "4.2"))


def _timeout():
    return float(os.environ.get("ENSEMBLE_TIMEOUT", "60"))


def _llamar_gemini(prompt: str, system_prompt: str) -> Dict[str, Any]:
    if not _gemini_key() or requests is None:
        return {}
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{_gemini_model()}:generateContent?key={_gemini_key()}")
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
            r = requests.post(url, json=body, timeout=_timeout())
            if r.status_code in (401, 403):
                log.error(f"  [Gemini {r.status_code}] API key inválida")
                return {}
            if r.status_code == 429:
                time.sleep(_pausa() * (intento + 1))
                continue
            if r.status_code == 400:
                try:
                    err_msg = r.json().get("error", {}).get("message", "")
                    log.warning(f"  [Gemini 400] {err_msg}")
                except Exception:
                    pass
                time.sleep(2.0)
                continue
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return {}
            texto = (candidates[0].get("content", {}).get("parts", [{}])[0].get("text") or "")
            return _parsear_json(texto)
        except Exception as e:
            log.warning(f"  [Gemini excepción] {e}")
            time.sleep(2.0)
    return {}


def _llamar_groq(prompt: str, system_prompt: str) -> Dict[str, Any]:
    if not _groq_key() or requests is None:
        return {}
    headers = {
        "Authorization": f"Bearer {_groq_key()}",
        "Content-Type": "application/json",
    }
    body = {
        "model": _groq_model(),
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
            r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                              headers=headers, json=body, timeout=_timeout())
            if r.status_code == 401:
                log.error("  [Groq 401] API key inválida")
                return {}
            if r.status_code == 429:
                time.sleep(_pausa() * (intento + 1))
                continue
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            choices = data.get("choices") or []
            if not choices:
                return {}
            texto = (choices[0].get("message", {}).get("content") or "")
            return _parsear_json(texto)
        except Exception as e:
            log.warning(f"  [Groq excepción] {e}")
            time.sleep(2.0)
    return {}


def _parsear_json(texto: str) -> Dict[str, Any]:
    if not texto:
        return {}
    t = texto.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```$", "", t)
    t = re.sub(r"^(?:json)?\s*", "", t, flags=re.IGNORECASE)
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
            try:
                limpio2 = t[i:j+1].replace("'", '"')
                return json.loads(limpio2)
            except Exception:
                return {}


def _cap(v, lo=CAP_PROB_MIN, hi=CAP_PROB_MAX):
    try:
        x = float(v)
    except Exception:
        x = 0.0
    return int(round(max(lo, min(hi, x))))


def _promediar_probs(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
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
    if not pick_final:
        pick_final = "GANAR"

    orden_sem = {"verde": 0, "amarillo": 1, "rojo": 2}
    sem_a = (a.get("semaforo") or "amarillo").lower()
    sem_b = (b.get("semaforo") or "amarillo").lower()
    sem_final = sem_a if orden_sem.get(sem_a, 1) >= orden_sem.get(sem_b, 1) else sem_b

    return {
        "prob_local": _cap(prob_local),
        "prob_empate": _cap(prob_empate) if prob_empate > 0 else 0,
        "prob_visitante": _cap(prob_visitante),
        "prob_pick": _cap(prob_pick),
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


def analizar_ensemble(
    prompt: str,
    system_prompt: str,
    solo_gemini: bool = False,
) -> Tuple[Dict[str, Any], str]:
    if not prompt or not system_prompt:
        return {}, "sin_datos"
    if not _gemini_key() and not _groq_key():
        return {}, "sin_datos"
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
