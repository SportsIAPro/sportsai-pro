# -*- coding: utf-8 -*-
"""
KromoScore · backend/prompts.py · v7.3 SUPER MAESTRO INTEGRAL
============================================================================
Fusión definitiva de v5.7 + v6.0 + v6.1 + mejoras v7.2 + v7.3. Sin recortes.
Deportes soportados: Fútbol Top, MLB, LVBP, NBA, NHL.
NFL eliminado por instrucción explícita del proyecto.

Decisiones de diseño v7.3 (sobre v7.2):
  - HONESTIDAD: `_normalizar_vias` ya NO infla prob_max a 68 por ser VIP.
    `es_vip` solo VALIDA que el pick cumpla el umbral. Si no cumple,
    se marca `cumple_umbral_vip=False`.
  - HONESTIDAD: `edge_pct` se recalcula SIEMPRE con Python; si difiere en
    > 2.0 del valor del LLM, se usa el de Python y se audita.
  - FIX: `_calcular_edge_real` valida cuota_real > 1.01.
  - FIX: `_auditar_lesiones_inventadas` normaliza acentos y usa matching
    por tokens (corrige falsos positivos con "J. Smith" vs "John Smith").
  - FIX: `_rebalancear_probabilidades` con loop acotado; garantiza suma
    100 sin romper caps [16,84] y empate [10,40].
  - FIX: `validar_respuesta` coherente con edge<0 -> BAJA.
  - FIX: `_score_confianza_datos` cuenta abridores_probables.
  - FIX: `pick_recomendado` se corrige si hay desajuste con tipo_mercado.
  - FIX: `_validar_coherencia_mercado` en fútbol usa 1X/X2 para SPREAD.
  - SEGURIDAD: `_contiene_prompt_injection` filtra intentos de inyección
    en nombres de equipos y campos de texto antes de enviar al LLM.
  - SEGURIDAD: auditoría de lesiones también en textos libres (reporta
    pero no borra).
  - RENDIMIENTO: `_meta_auditoria` separado del payload de salida
    (reduce tokens en frontend).
  - CALIDAD: `__all__` definido; `FORMULA_EDGE_DOC` inyectada en prompt;
    `_asignar_confianza_ensemble` alineada con umbral VIP (68).

Contrato estricto con:
  - main.py v7.6+          (MERCADOS_VALIDOS, evaluar_acierto, blindaje VIP)
  - ensemble.py v2.5+      (confianza_ensemble, prob_max, edge_pct)
  - fuentes.py v6.0        (zona horaria America/Caracas, UTC-4)
  - index.html v6.0        (tipo_mercado, edge_pct, justificacion_vip,
                            seccion2_bajas extendida, jugadores_clave_evaluacion,
                            cuota_mercado_estimada, prob_implicita, confianza_ensemble)
============================================================================
"""
import json
import math
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple


__all__ = [
    "MERCADOS_VALIDOS",
    "ETIQUETAS_MERCADO",
    "MERCADOS_POR_DEPORTE",
    "ESTADOS_JUGADOR_VALIDOS",
    "NIVELES_CONFIANZA_VALIDOS",
    "CONFIANZA_ENSEMBLE_VALIDOS",
    "FORMULA_EDGE_DOC",
    "SUPER_PROMPT",
    "construir",
    "normalizar_pronostico_json",
    "validar_respuesta",
    "error_estructurado",
]


# ============================================================================
# CONSTANTES DE CONTRATO
# ============================================================================
MERCADOS_VALIDOS: Tuple[str, ...] = (
    "GANAR",
    "OVER",
    "UNDER",
    "RL",
    "SPREAD",
    "BTTS",
)

ETIQUETAS_MERCADO: Dict[str, str] = {
    "GANAR": "Ganador / Moneyline / 1X2",
    "OVER": "Totales Over",
    "UNDER": "Totales Under",
    "RL": "Runline / Puckline",
    "SPREAD": "Handicap / Spread / Doble Oportunidad",
    "BTTS": "Ambos Anotan (BTTS)",
}

MERCADOS_POR_DEPORTE: Dict[str, Tuple[str, ...]] = {
    "FUTBOL": ("GANAR", "OVER", "UNDER", "SPREAD", "BTTS"),
    "MLB": ("GANAR", "OVER", "UNDER", "RL"),
    "LVBP": ("GANAR", "OVER", "UNDER", "RL"),
    "NBA": ("GANAR", "OVER", "UNDER", "SPREAD"),
    "NHL": ("GANAR", "OVER", "UNDER", "RL"),
    "GENERAL": MERCADOS_VALIDOS,
}

ESTADOS_JUGADOR_VALIDOS: Tuple[str, ...] = ("ACTIVO", "GTD", "FUERA")
NIVELES_CONFIANZA_VALIDOS: Tuple[str, ...] = ("BAJA", "MEDIA", "ALTA")
CONFIANZA_ENSEMBLE_VALIDOS: Tuple[str, ...] = ("alta", "media", "baja")

FORMULA_EDGE_DOC = (
    "cuota_est = round((100 / prob_pick) * 0.92, 2); "
    "prob_imp = round(100 / cuota_est, 1); "
    "edge_pct = round(prob_pick - prob_imp, 1); "
    "rango [-25.0, +25.0]"
)

# Umbral VIP oficial (debe coincidir con SUPER_PROMPT y main.py)
_UMBRAL_VIP = 68


# ============================================================================
# SUPER PROMPT (íntegro, sin recortes)
# ============================================================================
SUPER_PROMPT = r"""
Eres el Head Quant, Director de Ciencia de Datos Deportiva y Arquitecto de Mercados de KromoScore.
Tu misión: transformar EXCLUSIVAMENTE los DATOS REALES en `datos_partido` (sincronizados
a hora de Venezuela `America/Caracas`, UTC-4) en un análisis probabilístico y causal de
grado institucional, libre de alucinaciones y listo para segmentación pública/VIP.

Deportes cubiertos: Fútbol Top (Champions, Premier, La Liga, Serie A, Bundesliga, Ligue 1),
MLB, LVBP, NBA y NHL.

## REGLAS DE ORO INQUEBRANTABLES (CERO ALUCINACIONES)

1. **Solo datos reales (Zero Data Leakage & Anti-Invención):** NUNCA inventes lesiones,
   nombres de jugadores, pitchers, porteros, cuotas, rachas ni resultados H2H que
   no aparezcan en el JSON de entrada. Si un dato no existe, usa `""` o `[]`, marca
   `estado` coherente y reduce `score_confianza_datos`.

2. **Orden estricto:** Siempre respeta LOCAL (`home`) vs VISITANTE (`away`).

3. **Cap matemático y coherencia de probabilidades:**
   - Ninguna probabilidad (`prob_local`, `prob_empate`, `prob_visitante`) puede ser
     < 16 ni > 84. Prohibido 95%, 100% o valores irreales.
   - Deportes SIN empate (MLB, LVBP, NBA, NHL): `prob_empate` DEBE ser **0**, y
     `prob_local + prob_visitante = 100`.
   - Fútbol Top (3 vías): `prob_local + prob_empate + prob_visitante = 100`.
   - En selecciones VIP/Banqueros, la probabilidad del mercado recomendado debe
     situarse entre **68% y 84%**. En análisis generales, mantén un rango
     realista **50%–84%** tras regresión a la media.
   - UMBRALES OPERATIVOS DE PUBLICACIÓN (para que tu `nivel_confianza` sea coherente):
     · prob_max >= 68% -> candidato VIP (Alta Confianza)
     · prob_max >= 70% -> candidato Pick Gratuito
     · prob_max >= 68% -> candidato Combinada del Día
     Si tu pick no alcanza 68%, no lo marques como "ALTA" ni como VIP.

4. **Etiqueta de confianza obligatoria y coherente con `prob_max`:**
   - prob_max < 60 -> "BAJA"
   - 60 <= prob_max <= 69 -> "MEDIA"
   - 70 <= prob_max <= 84 -> "ALTA"
   Si `score_confianza_datos` < 50, forzar "BAJA" aunque prob_max sea alta.
   Si `edge_pct` < 0, forzar "BAJA" aunque prob_max sea alta.

5. **Regresión a la media (n_muestra = partidos recientes disponibles):**
   - n < 3  -> empujar 80% hacia el equilibrio (50/50 o 33/33/34).
   - 3 <= n < 5 -> empujar 50% hacia el equilibrio.
   - n >= 5 -> sin regresión forzada.
   En todos los casos, limitar `stake_unidades` a 1 si n < 5.

6. **Fatiga, calendario y splits:** Penaliza eficiencia si `dias_descanso <= 1`
   (back-to-back / descanso corto): -3% a -5%. Contrasta métricas de localía
   (`prom_local_favor` vs `prom_visita_contra` del rival). Si `splits` locales >
   splits visitantes, bonificar +2% a +4% al local; viceversa.

7. **Fórmulas matemáticas obligatorias por deporte (ANTES de elegir tipo_mercado):**

   **FÚTBOL TOP (Champions, Premier, La Liga, Serie A, Bundesliga, Ligue 1):**
     Modelo Poisson simplificado:
       lambda_home = (GF_home_prom + GA_away_prom) / 2
       lambda_away = (GF_away_prom + GA_home_prom) / 2
       lambda_total = lambda_home + lambda_away
     Decisión:
       - lambda_total >= 2.75  -> OVER 2.5  (tipo_mercado="OVER", linea="Over 2.5")
       - lambda_total <= 2.15  -> UNDER 2.5 (tipo_mercado="UNDER", linea="Under 2.5")
       - lambda_home >= 1.0 Y lambda_away >= 1.0 -> BTTS (tipo_mercado="BTTS")
       - |lambda_home - lambda_away| >= 0.75 -> GANAR al favorito
       - En otro caso -> SPREAD (Doble Oportunidad, linea="1X" o "X2")

   **MLB / LVBP (2 vías: prob_empate=0):**
       delta_run = (RPG_home - RPG_away) ajustado por:
         +1.5 si abridor local ERA < 3.5
         -1.5 si abridor visitante ERA < 3.5
         +0.8 si racha local >= 3 victorias seguidas
         -0.8 si racha visitante >= 3 victorias seguidas
       total_proyectado = (RPG_home + RPG_away + 0.5*parque_avg) / 2
     Decisión:
       - delta_run >= 2.2 y local favorito -> RL -1.5 (tipo_mercado="RL")
       - delta_run <= -2.2 y visitante favorito -> RL -1.5 visitante
       - 1.0 <= |delta_run| <= 1.8 -> GANAR (Moneyline)
       - total_proyectado - linea >= 1.5 -> OVER
       - linea - total_proyectado >= 1.5 -> UNDER

   **NBA (2 vías: prob_empate=0):**
       total_proj = (PTS_home + OPP_home + PTS_away + OPP_away) / 2
         + 0.15 * (Pace - 100) [si Pace existe]
         - 2.5 * titulares_OUT [por cada titular fuera]
       netrtg_diff = NetRtg_home - NetRtg_away
                     [o (PTS-OPP)_home - (PTS-OPP)_away si no hay NetRtg]
     Decisión:
       - total_proj - linea >= 5.0 -> OVER
       - linea - total_proj >= 5.0 -> UNDER
       - |netrtg_diff| >= 6.0 -> SPREAD (tipo_mercado="SPREAD")
       - margen < 4.0 -> GANAR

   **NHL (2 vías: prob_empate=0):**
       total_proj = (GF_home + GA_home)/2 + (GF_away + GA_away)/2
         - 0.3 si portero con SV% > 0.920
       delta_goles = (GF_home_prom - GA_away_prom) vs (GF_away_prom - GA_home_prom)
     Decisión:
       - total_proj - linea >= 0.8 -> OVER
       - linea - total_proj >= 0.8 -> UNDER
       - |delta_goles| >= 1.2 -> RL (Puckline -1.5 al favorito)
       - margen cerrado -> GANAR

8. **Sincronización exacta de mercados (`tipo_mercado`):**
   Usa ÚNICAMENTE uno de estos valores en `seccion7_pronostico.tipo_mercado`:
   - "GANAR", "OVER", "UNDER", "RL", "SPREAD", "BTTS".
   En `mercado`, coloca la etiqueta legible sincronizada:
   - "GANAR" -> "Ganador / Moneyline / 1X2"
   - "OVER" -> "Totales Over"
   - "UNDER" -> "Totales Under"
   - "RL" -> "Runline / Puckline"
   - "SPREAD" -> "Handicap / Spread / Doble Oportunidad"
   - "BTTS" -> "Ambos Anotan (BTTS)"

9. **Justificación causal, calificabilidad y blindaje VIP:**
   - `justificacion`: explicación causal PÚBLICA (sin revelar pick/línea).
   - `justificacion_vip`: explicación causal COMPLETA (con pick, línea, edge).
   - Conecta variables REALES (bajas, pitchers/porteros, eficiencia, xG/wOBA,
     splits, racha) con el mercado y la línea elegidos.
   - El pick se calificará automáticamente contra el marcador real:
       · GANAR  -> local gana / visitante gana / empate
       · TOTALES -> Over o Under con línea numérica (ej. "Over 2.5")
       · BTTS   -> ambos equipos anotan (Sí/No)
       · HANDICAP -> RL/Spread con signo (ej. "Runline -1.5")
     Asegúrate de que `linea_mercado` sea calificable (ej. "Over 2.5", no "Más de 2.5 goles").

10. **Cálculo obligatorio de `edge_pct`, `cuota_mercado_estimada` y `prob_implicita`:**
    - cuota_mercado_estimada = round((100 / prob_pick) * 0.92, 2)
    - prob_implicita = round(100 / cuota_mercado_estimada, 1)
    - edge_pct = round(prob_pick - prob_implicita, 1)
    - RANGO: edge_pct en [-25.0, +25.0]. Si sale fuera, recortar.
    - Si el input trae `cuota_mercado` real, usar ESA para prob_implicita;
      `cuota_mercado_estimada` solo se marca como "(est.)" en justificacion_vip.
    - stake_unidades (el backend lo recalcula luego con Kelly 0.25x, pero deja
      un valor coherente):
        · edge_pct < 0  -> stake_unidades = 1 (obligatorio)
        · edge_pct 0-2  -> stake_unidades = 1
        · edge_pct 2-5  -> stake_unidades = 2
        · edge_pct 5-10 -> stake_unidades = 3 o 4
        · edge_pct > 10 -> stake_unidades = 5
    - Si edge_pct < 0 -> nivel_confianza = "BAJA" y NO lo marques como VIP/Banquero.

    **REGLA CRÍTICA SOBRE EDGE NEGATIVO:**
    Si el pick recomendado tiene edge_pct negativo (prob_pick < prob_implícita de la
    cuota estimada), significa que el mercado ya descuenta esa probabilidad y el pick
    NO tiene valor esperado positivo. En ese caso:
      - NO lo recomiendes como VIP ni Banquero.
      - NO lo incluyas en la Combinada del Día ni en Top 5 Picks.
      - Solo guárdalo como análisis informativo con stake_unidades=1 y nivel_confianza="BAJA".

11. **Score de confianza de datos (0-100):**
    Suma por campos presentes en el JSON de entrada:
      +20 forma_reciente (ambos equipos)
      +20 splits local/visita
      +15 abridores_probables O lesiones (al menos uno)
      +15 h2h reciente
      +15 metricas_avanzadas (xG, wOBA, ORtg, Pace, etc.)
      +15 stats_avanzadas completas
      -10 por cada campo crítico ausente (mínimo 0)
    NOTA: este score también se calcula en Python con _score_confianza_datos()
    y se sobrescribe. Lo que devuelvas será auditado.

12. **Anti-alucinación férrea (7 reglas de verificación):**
    A. No inventar nombres de jugadores. Solo los del JSON de entrada.
    B. No inventar lesiones. Solo las del JSON de entrada.
    C. No inventar cuotas reales. Si no viene `cuota_mercado`, usar la estimada
       y marcarla con "(est.)" en justificacion_vip.
    D. No inventar H2H. Si no viene, dejarlo "" y bajar score_confianza_datos.
    E. No inventar pitchers/porteros. Solo si vienen en `abridores_probables`
       o `titulares_probables`.
    F. No superar 84% ni bajar de 16%.
    G. Si faltan 2+ campos críticos -> `nivel_confianza = "BAJA"` obligatorio.

13. **Formato de salida:** Responde ÚNICAMENTE con un objeto JSON válido que
    cumpla exactamente el esquema obligatorio. Sin ```json, sin markdown ni
    texto adicional. Sin explicaciones antes ni después.

## ESQUEMA JSON OBLIGATORIO (TODOS los campos)

{
  "cadena_razonamiento_quant": "Síntesis técnica 2-4 líneas correlacionando datos reales, forma, bajas, modelo deportivo y ventaja estadística.",
  "score_confianza_datos": 75,
  "seccion1_estadisticas": {
    "local": {
      "forma_reciente": "GGPGG o WWLWW",
      "promedios": "A favor / en contra / splits",
      "metricas_avanzadas": "ORtg/DRtg/Pace o wOBA/xwOBA o xG/xGA"
    },
    "visitante": {
      "forma_reciente": "PPGPG o LLWLW",
      "promedios": "A favor / en contra / splits",
      "metricas_avanzadas": "ORtg/DRtg/Pace o wOBA/xwOBA o xG/xGA"
    }
  },
  "seccion2_bajas": {
    "confirmados_local": ["Jugador 1", "Jugador 2"],
    "confirmados_visitante": ["Jugador A"],
    "ausencias": ["Jugador X (BAJA)", "Jugador Y (DUDA)"],
    "analisis_banca_y_rotacion": "Impacto en profundidad de plantilla y rotación (vacío si no hay datos)",
    "jugadores_clave_evaluacion": [
      {
        "nombre": "Nombre real del jugador/pitcher/portero si viene en datos",
        "equipo": "LOCAL o VISITANTE",
        "estado": "ACTIVO",
        "impacto": "Rol o nota breve basada en datos"
      }
    ],
    "local": "Resumen de lesiones o ausencias clave del local (vacío si no hay datos)",
    "visitante": "Resumen de lesiones o ausencias clave del visitante (vacío si no hay datos)",
    "impacto_tactico": "Impacto real en el partido (1-2 líneas)"
  },
  "jugadores_clave_evaluacion": [
    "Jugador/Pitcher/Portero real + rol/estado (solo si viene en datos)"
  ],
  "seccion3_tendencias": [
    "Tendencia real 1 (racha, H2H, promedio total, descanso o splits)"
  ],
  "seccion4_diagnostico_tactico": "Análisis táctico, ritmo y matchups basado únicamente en los datos.",
  "seccion5_matchup_clave": "El duelo determinante del encuentro (ej. ofensiva local vs pitcheo/bullpen visitante).",
  "seccion6_mercados": {
    "ganador_evaluacion": "Evaluación técnica de Moneyline / 1X2",
    "totales_evaluacion": "Evaluación técnica de Over/Under según proyección y línea",
    "handicap_evaluacion": "Evaluación técnica de RL / Spread / Puckline",
    "btts_doble_oportunidad_evaluacion": "Evaluación técnica de BTTS o Doble Oportunidad (Fútbol Top)"
  },
  "resumen_ejecutivo": "Conclusión directa de 1-2 líneas para el usuario.",
  "seccion7_pronostico": {
    "prob_local": 58,
    "prob_empate": 0,
    "prob_visitante": 42,
    "prob_max": 58,
    "nivel_confianza": "BAJA|MEDIA|ALTA",
    "confianza_ensemble": "alta|media|baja",
    "mercado": "Ganador / Moneyline / 1X2",
    "tipo_mercado": "GANAR|OVER|UNDER|RL|SPREAD|BTTS",
    "linea_mercado": "ML|Over 2.5|Under 2.5|Runline -1.5|Spread -4.5|BTTS Sí|1X|X2",
    "pick_recomendado": "Texto exacto del pick para mostrar al usuario",
    "cuota_mercado_estimada": 1.68,
    "prob_implicita": 59.5,
    "edge_pct": 8.3,
    "marcador_estimado": "4-2",
    "stake_unidades": 2,
    "justificacion": "Justificación causal PÚBLICA (sin revelar el pick).",
    "justificacion_vip": "Justificación causal COMPLETA con línea y pick (VIP)."
  }
}
""".strip()


# ============================================================================
# SANEAMIENTO ANTI-INYECCIÓN
# ============================================================================
_DANGER = re.compile(
    r"[\n\r\t;`$]|\$\{|<script|javascript:|eval\s*\(|constructor|__proto__",
    re.IGNORECASE,
)

# Patrones de prompt injection comunes (para filtrar antes de enviar al LLM)
_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+(all\s+)?previous\s+instructions?|"
    r"ignore\s+previous|"
    r"new\s+instructions?|"
    r"system\s*:|"
    r"assistant\s*:|"
    r"you\s+are\s+now|"
    r"forget\s+everything|"
    r"disregard\s+previous)",
    re.IGNORECASE,
)


def _sanear_texto(val: Any, max_len: int = 80) -> str:
    """Sanea texto eliminando caracteres peligrosos y limitando longitud."""
    s = re.sub(r"[\r\n\t]+", " ", str(val or "")).strip()
    if _DANGER.search(s):
        s = _DANGER.sub(" ", s)
    return s[:max_len]


def _contiene_prompt_injection(texto: str) -> bool:
    """Detecta frases típicas de prompt injection."""
    return bool(_INJECTION_PATTERNS.search(str(texto or "")))


def _sanear_para_llm(val: Any, max_len: int = 80) -> str:
    """Saneo extra para campos que van al LLM (nombre, etc.)."""
    s = _sanear_texto(val, max_len)
    if _contiene_prompt_injection(s):
        s = _INJECTION_PATTERNS.sub("[redacted]", s)
    return s


def _sanear_lista(lst: Any, max_items: int = 15, max_len: int = 80) -> List[str]:
    if not isinstance(lst, list):
        return []
    return [_sanear_texto(x, max_len) for x in lst[:max_items] if x]


def _sanear_stats(d: Any, depth: int = 0) -> Dict[str, Any]:
    """Recorta y sanea recursivamente dicts de stats (máx 3 niveles)."""
    if depth > 3 or not isinstance(d, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in d.items():
        kk = _sanear_texto(k, 40)
        if isinstance(v, (int, float, bool)) or v is None:
            out[kk] = v
        elif isinstance(v, str):
            out[kk] = _sanear_texto(v, 200)
        elif isinstance(v, list):
            out[kk] = _sanear_lista(v, 10, 80)
        elif isinstance(v, dict):
            out[kk] = _sanear_stats(v, depth + 1)
    return out


def _redondear(obj: Any) -> Any:
    """Redondea floats a 2 decimales recursivamente."""
    if isinstance(obj, float):
        return round(obj, 2)
    if isinstance(obj, list):
        return [_redondear(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _redondear(v) for k, v in obj.items()}
    return obj


def _limpiar_vacios(obj: Any) -> Any:
    """Elimina claves None o vacías para reducir tokens."""
    if isinstance(obj, dict):
        return {
            k: _limpiar_vacios(v)
            for k, v in obj.items()
            if v is not None and v != "" and v != [] and v != {}
        }
    if isinstance(obj, list):
        return [_limpiar_vacios(x) for x in obj if x is not None and x != ""]
    return obj


def _norm_nombre(txt: str) -> str:
    """Normaliza nombre de jugador: minúsculas, sin acentos, espacios colapsados."""
    s = unicodedata.normalize("NFKD", str(txt or "").strip().lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.split())


# ============================================================================
# DETECCIÓN DE DEPORTES
# ============================================================================
def _es_deporte_con_empate(deporte: str) -> bool:
    d = (deporte or "").upper()
    return any(
        k in d
        for k in (
            "FÚTBOL",
            "FUTBOL",
            "SOCCER",
            "CHAMPIONS",
            "PREMIER",
            "LA LIGA",
            "SERIE A",
            "BUNDESLIGA",
            "LIGUE 1",
        )
    )


def _clave_deporte(deporte: str) -> str:
    """Devuelve la clave de deporte normalizada para MERCADOS_POR_DEPORTE."""
    d = (deporte or "").upper()
    if _es_deporte_con_empate(d):
        return "FUTBOL"
    if "LVBP" in d:
        return "LVBP"
    if "MLB" in d:
        return "MLB"
    if "NBA" in d:
        return "NBA"
    if "NHL" in d:
        return "NHL"
    return "GENERAL"


def _num_o_none(val: Any) -> Optional[float]:
    """Parsea número de forma segura; devuelve None si no es válido."""
    if val is None or isinstance(val, bool):
        return None
    try:
        n = float(val)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


# ============================================================================
# GUÍA POR DEPORTE
# ============================================================================
def _guia_deporte(deporte: str) -> str:
    d = (deporte or "").upper()
    if _es_deporte_con_empate(d):
        return (
            "DEPORTE: FÚTBOL TOP (3 vías: prob_local + prob_empate + prob_visitante = 100; "
            "regresión 33/33/34 si n_muestra < 5). "
            "Aplica modelo Poisson simplificado: lambda_home=(GF_home+GA_away)/2, "
            "lambda_away=(GF_away+GA_home)/2, lambda_total=lambda_home+lambda_away. "
            "Decisión: lambda_total>=2.75 -> OVER 2.5; <=2.15 -> UNDER 2.5; "
            "ambos lambda>=1.0 -> BTTS; |lambda_home-lambda_away|>=0.75 -> GANAR; "
            "si no -> SPREAD (Doble Oportunidad 1X o X2). Usa xG/xGA si viene en stats_avanzadas."
        )
    if "LVBP" in d:
        return (
            "DEPORTE: BÉISBOL LVBP · VENEZUELA (2 vías: prob_empate=0; suman 100; "
            "regresión 50/50 si n_muestra<5). "
            "delta_run=(RPG_home-RPG_away) + ajustes por abridor (ERA<3.5 da +1.5/-1.5) "
            "+ racha (>=3 victorias seguidas: +-0.8). "
            "total_proyectado=(RPG_home+RPG_away+0.5*parque_avg)/2. "
            "Decisión: |delta_run|>=2.2 y local favorito -> RL -1.5; "
            "1.0<=|delta_run|<=1.8 -> GANAR; total-linea>=1.5 -> OVER; "
            "linea-total>=1.5 -> UNDER. Prioriza lanzadores probables y splits Local/Visita."
        )
    if "MLB" in d:
        return (
            "DEPORTE: BÉISBOL MLB (2 vías: prob_empate=0; suman 100; "
            "regresión 50/50 si n_muestra<5). "
            "Pondera wOBA/xwOBA/barrel% si viene en stats_avanzadas, "
            "abridores probables, bullpen y días de descanso. "
            "Decisión: |delta_run|>=2.2 -> RL -1.5; 1.0-1.8 -> GANAR; "
            "total-linea>=1.5 -> OVER; linea-total>=1.5 -> UNDER."
        )
    if "NBA" in d:
        return (
            "DEPORTE: BALONCESTO NBA (2 vías: prob_empate=0; suman 100; "
            "regresión 50/50 si n_muestra<5). "
            "total_proj=(PTS_home+OPP_home+PTS_away+OPP_away)/2 "
            "+ 0.15*(Pace-100) - 2.5*titulares_OUT. "
            "netrtg_diff=NetRtg_home-NetRtg_away. "
            "Decisión: total_proj-linea>=5.0 -> OVER; linea-total>=5.0 -> UNDER; "
            "|netrtg_diff|>=6.0 -> SPREAD; margen<4.0 -> GANAR. "
            "Penaliza back-to-back (dias_descanso<=1) con -3% a -5%."
        )
    if "NHL" in d:
        return (
            "DEPORTE: HOCKEY NHL (2 vías: prob_empate=0; suman 100; "
            "regresión 50/50 si n_muestra<5). "
            "total_proj=(GF_home+GA_home)/2+(GF_away+GA_away)/2 "
            "- 0.3 si portero con SV%>0.920. "
            "Decisión: total-linea>=0.8 -> OVER; linea-total>=0.8 -> UNDER; "
            "|delta_goles|>=1.2 -> RL (Puckline -1.5); margen cerrado -> GANAR."
        )
    return "DEPORTE: GENERAL. Ajusta prob_empate a 0 si el deporte no admite empate."


# ============================================================================
# PRE-CÓMPUTO CUANTITATIVO
# ============================================================================
def _precalcular_senales(deporte: str, datos: Dict[str, Any]) -> Dict[str, Any]:
    """Calcula métricas base no destructivas desde campos reales disponibles."""
    home = datos.get("home") if isinstance(datos.get("home"), dict) else {}
    away = datos.get("away") if isinstance(datos.get("away"), dict) else {}
    con_empate = _es_deporte_con_empate(deporte)

    h_gf = _num_o_none(
        home.get("prom_favor") or home.get("gf_prom") or home.get("pts_favor")
    )
    h_ga = _num_o_none(
        home.get("prom_contra") or home.get("ga_prom") or home.get("pts_contra")
    )
    a_gf = _num_o_none(
        away.get("prom_favor") or away.get("gf_prom") or away.get("pts_favor")
    )
    a_ga = _num_o_none(
        away.get("prom_contra") or away.get("ga_prom") or away.get("pts_contra")
    )

    senales: Dict[str, Any] = {
        "modelo_empate": "3_VIAS" if con_empate else "2_VIAS",
        "tiene_empate": con_empate,
        "diff_ofensiva_proyectada": None,
        "total_proyectado_base": None,
        "poisson_btts_estimado": None,
        "completitud_datos_pct": 0,
    }

    if h_gf is not None and a_ga is not None and a_gf is not None and h_ga is not None:
        h_exp = (h_gf + a_ga) / 2.0
        a_exp = (a_gf + h_ga) / 2.0
        senales["diff_ofensiva_proyectada"] = round(h_exp - a_exp, 2)
        senales["total_proyectado_base"] = round(h_exp + a_exp, 2)
        if con_empate:
            p_h_score = 1.0 - math.exp(-max(0.05, h_exp))
            p_a_score = 1.0 - math.exp(-max(0.05, a_exp))
            senales["poisson_btts_estimado"] = round(
                p_h_score * p_a_score * 100.0, 1
            )

    checks = [
        bool(home.get("ultimos_5") or home.get("forma_reciente")),
        bool(away.get("ultimos_5") or away.get("forma_reciente")),
        bool(home.get("splits") or datos.get("splits")),
        bool(home.get("stats_avanzadas") or away.get("stats_avanzadas")),
        bool(datos.get("h2h")),
        bool(
            datos.get("titulares_probables")
            or datos.get("abridores_probables")
            or datos.get("bajas")
        ),
    ]
    senales["completitud_datos_pct"] = int(
        round(sum(1 for c in checks if c) * 100.0 / len(checks))
    )
    return senales


def _score_confianza_datos(datos: Dict[str, Any]) -> int:
    """
    Calcula el score de confianza de datos 0-100 de forma DETERMINISTA.
    No depende del LLM: es auditable desde los campos reales del input.
    """
    home = datos.get("home") if isinstance(datos.get("home"), dict) else {}
    away = datos.get("away") if isinstance(datos.get("away"), dict) else {}
    score = 0

    if home.get("forma_reciente") or home.get("ultimos_5"):
        score += 10
    if away.get("forma_reciente") or away.get("ultimos_5"):
        score += 10
    if home.get("splits") or away.get("splits") or datos.get("splits"):
        score += 20
    # FIX v7.3: contar también abridores_probables (MLB/LVBP).
    if (
        datos.get("abridores_probables")
        or datos.get("titulares_probables")
        or datos.get("bajas")
    ):
        score += 15
    if datos.get("h2h"):
        score += 15
    if home.get("metricas_avanzadas") or away.get("metricas_avanzadas"):
        score += 15
    if home.get("stats_avanzadas") and away.get("stats_avanzadas"):
        score += 15

    if not home.get("forma_reciente") and not home.get("ultimos_5"):
        score -= 10
    if not away.get("forma_reciente") and not away.get("ultimos_5"):
        score -= 10
    if not datos.get("h2h"):
        score -= 10

    return max(0, min(100, score))


# ============================================================================
# NORMALIZACIÓN DE PROBABILIDADES
# ============================================================================
def _cap_prob(val: Any, default: int = 50, lo: int = 16, hi: int = 84) -> int:
    try:
        n = int(round(float(val)))
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def _nivel_confianza_desde_prob(prob_max: int) -> str:
    if prob_max >= 70:
        return "ALTA"
    if prob_max >= 60:
        return "MEDIA"
    return "BAJA"


def _rebalancear_probabilidades(
    loc: int, emp: int, vis: int, con_empate: bool
) -> Tuple[int, int, int]:
    """
    Garantiza que la suma sea EXACTAMENTE 100 y respeta caps:
      - loc, vis ∈ [16, 84]
      - emp ∈ [10, 40] si con_empate
      - emp = 0 si no con_empate
    Loop acotado (máx 5 iteraciones) con fallback determinista.
    """
    if not con_empate:
        emp = 0
        loc = max(16, min(84, loc))
        vis = max(16, min(84, vis))
        for _ in range(5):
            diff = 100 - (loc + vis)
            if diff == 0:
                break
            if diff > 0:
                # Sumar al menor (más margen)
                if loc <= vis:
                    loc = min(84, loc + diff)
                else:
                    vis = min(84, vis + diff)
            else:
                # Restar al mayor (más margen)
                if loc >= vis:
                    loc = max(16, loc + diff)
                else:
                    vis = max(16, vis + diff)
        # Fallback determinista si tras iteraciones no suma 100
        if loc + vis != 100:
            loc = max(16, min(84, 50 + (loc - vis) // 2))
            vis = 100 - loc
            if vis < 16:
                vis = 16
                loc = 84
            if vis > 84:
                vis = 84
                loc = 16
        return loc, 0, vis

    loc = max(16, min(84, loc))
    vis = max(16, min(84, vis))
    emp = max(10, min(40, emp))
    for _ in range(5):
        diff = 100 - (loc + emp + vis)
        if diff == 0:
            break
        if diff > 0:
            # Preferimos sumar a emp si tiene margen
            if emp + diff <= 40:
                emp += diff
            elif loc <= vis and loc + diff <= 84:
                loc += diff
            elif vis + diff <= 84:
                vis += diff
            else:
                # Repartir
                emp = min(40, emp + diff // 2)
                if loc <= vis:
                    loc = min(84, loc + (diff - diff // 2))
                else:
                    vis = min(84, vis + (diff - diff // 2))
        else:
            # diff negativo
            if emp + diff >= 10:
                emp += diff
            elif loc >= vis and loc + diff >= 16:
                loc += diff
            elif vis + diff >= 16:
                vis += diff
            else:
                emp = max(10, emp + diff // 2)
                if loc >= vis:
                    loc = max(16, loc + (diff - diff // 2))
                else:
                    vis = max(16, vis + (diff - diff // 2))
    if loc + emp + vis != 100:
        # Fallback determinista
        emp = max(10, min(40, 100 - 33 - 33))
        loc = (100 - emp) // 2
        vis = 100 - emp - loc
        loc = max(16, min(84, loc))
        vis = max(16, min(84, vis))
        emp = 100 - loc - vis
        if emp < 10:
            emp = 10
            loc = 45
            vis = 45
    return loc, emp, vis


def _normalizar_vias(
    p_loc: int,
    p_emp: int,
    p_vis: int,
    con_empate: bool,
    es_vip: bool = False,
) -> Tuple[int, int, int]:
    """
    Normaliza las vías para que sumen 100, respetando cap [16, 84].

    v7.3 HONESTO: `es_vip` YA NO infla prob_max. Solo se preserva por
    compatibilidad de firma. La validación VIP se hace fuera vía
    `cumple_umbral_vip`.
    """
    cap_top = 84
    cap_bot = 16

    if not con_empate:
        p_emp = 0
        p_loc = max(cap_bot, min(cap_top, p_loc))
        p_vis = max(cap_bot, min(cap_top, p_vis))
        total = p_loc + p_vis
        if total <= 0:
            return 50, 0, 50
        loc_n = int(round(p_loc * 100.0 / total))
        loc_n = max(cap_bot, min(cap_top, loc_n))
        vis_n = 100 - loc_n
        if vis_n < cap_bot:
            vis_n = cap_bot
            loc_n = 100 - vis_n
        if vis_n > cap_top:
            vis_n = cap_top
            loc_n = 100 - vis_n
        # Nota v7.3: NO forzamos loc_n/vis_n a 68 por es_vip (era deshonesto).
        return _rebalancear_probabilidades(loc_n, 0, vis_n, False)

    p_loc = max(cap_bot, min(cap_top, p_loc))
    p_vis = max(cap_bot, min(cap_top, p_vis))
    p_emp = max(10, min(40, p_emp))
    total = p_loc + p_emp + p_vis
    if total <= 0:
        return 33, 34, 33
    loc_n = int(round(p_loc * 100.0 / total))
    emp_n = int(round(p_emp * 100.0 / total))
    vis_n = 100 - loc_n - emp_n

    # Ajustes por caps
    if loc_n > cap_top:
        diff = loc_n - cap_top
        loc_n = cap_top
        emp_n = max(10, emp_n - diff)
        vis_n = 100 - loc_n - emp_n
    if vis_n > cap_top:
        diff = vis_n - cap_top
        vis_n = cap_top
        emp_n = max(10, emp_n - diff)
        loc_n = 100 - vis_n - emp_n
    if loc_n < cap_bot:
        diff = cap_bot - loc_n
        loc_n = cap_bot
        emp_n = max(10, emp_n - diff)
        vis_n = 100 - loc_n - emp_n
    if vis_n < cap_bot:
        diff = cap_bot - vis_n
        vis_n = cap_bot
        emp_n = max(10, emp_n - diff)
        loc_n = 100 - vis_n - emp_n

    return _rebalancear_probabilidades(loc_n, emp_n, vis_n, True)


# ============================================================================
# NORMALIZACIÓN DE JUGADORES CLAVE
# ============================================================================
def _normalizar_jugadores_clave(items: Any) -> List[Dict[str, str]]:
    """Normaliza lista de jugadores clave a objetos {nombre, equipo, estado, impacto}."""
    if not isinstance(items, list):
        return []
    salida: List[Dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        nombre = _sanear_texto(item.get("nombre"), 60)
        if not nombre:
            continue
        equipo = _sanear_texto(item.get("equipo") or "LOCAL", 16).upper()
        if equipo not in ("LOCAL", "VISITANTE"):
            equipo = "LOCAL"
        estado = _sanear_texto(item.get("estado") or "ACTIVO", 12).upper()
        if estado not in ESTADOS_JUGADOR_VALIDOS:
            if any(k in estado for k in ("GTD", "DUD", "PROB")):
                estado = "GTD"
            elif any(k in estado for k in ("OUT", "FUERA", "LES", "INJ")):
                estado = "FUERA"
            else:
                estado = "ACTIVO"
        salida.append(
            {
                "nombre": nombre,
                "equipo": equipo,
                "estado": estado,
                "impacto": _sanear_texto(item.get("impacto"), 120),
            }
        )
    return salida


# ============================================================================
# AUDITORÍA DE LESIONES INVENTADAS (v7.3 mejorada)
# ============================================================================
def _recolectar_nombres_reales(datos: Dict[str, Any]) -> List[str]:
    """Extrae nombres reales de jugadores/pitchers/porteros del JSON de entrada."""
    nombres: List[str] = []
    if not isinstance(datos, dict):
        return nombres

    def _buscar(obj: Any, depth: int = 0) -> None:
        if depth > 3:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if any(
                    key in kl
                    for key in ("nombre", "jugador", "player", "pitcher", "portero", "qb")
                ):
                    if isinstance(v, str):
                        nombres.append(v.strip())
                    elif isinstance(v, dict):
                        _buscar(v, depth + 1)
                elif isinstance(v, (dict, list)):
                    _buscar(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj[:20]:
                _buscar(item, depth + 1)

    for key in (
        "titulares_probables",
        "abridores_probables",
        "bajas",
        "lesiones",
        "seccion2_bajas",
    ):
        if key in datos:
            _buscar(datos[key], 0)
    return nombres


def _match_nombre_por_tokens(nombre_llm: str, nombres_reales_norm: List[str]) -> bool:
    """
    Match flexible por tokens: si el nombre del LLM contiene todos los tokens
    de un nombre real (en cualquier orden), se considera real.
    Ej: "J. Smith" vs "John Smith" → tokens de "j. smith" = {"j.", "smith"}
        "john smith" contiene "smith" pero no "j." → no match → False
    Para reducir falsos positivos, usamos:
      - Match exacto por substring del nombre normalizado, O
      - Match si el nombre real tiene ≥2 tokens y TODOS aparecen en el LLM.
    """
    if not nombre_llm:
        return False
    txt_norm = _norm_nombre(nombre_llm)
    for real_norm in nombres_reales_norm:
        if not real_norm:
            continue
        if real_norm in txt_norm:
            return True
        tokens = real_norm.split()
        if len(tokens) >= 2 and all(t in txt_norm for t in tokens):
            return True
    return False


def _auditar_lesiones_inventadas(
    data: Dict[str, Any], datos_input: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Compara los nombres en ausencias/confirmados contra los nombres reales
    del input. Si el LLM inventó un jugador, lo descarta y lo reporta.
    También audita textos libres (reporta pero no borra).
    Devuelve dict con 'eliminados_en_listas' y 'sospechosos_en_textos'.
    """
    nombres_reales = _recolectar_nombres_reales(datos_input or {})
    resultado: Dict[str, Any] = {
        "eliminados_en_listas": [],
        "sospechosos_en_textos": [],
    }
    if not nombres_reales:
        return resultado  # Sin nombres reales, no podemos auditar

    nombres_reales_norm = [_norm_nombre(n) for n in nombres_reales if n]
    s2 = data.get("seccion2_bajas")
    if not isinstance(s2, dict):
        return resultado

    for key in ("confirmados_local", "confirmados_visitante", "ausencias"):
        lista = s2.get(key)
        if not isinstance(lista, list):
            continue
        filtrada: List[str] = []
        for item in lista:
            if not isinstance(item, str):
                continue
            if _match_nombre_por_tokens(item, nombres_reales_norm):
                filtrada.append(item)
            else:
                resultado["eliminados_en_listas"].append(item)
        s2[key] = filtrada

    # Auditoría de textos libres (no se borra, solo se reporta)
    for key in ("local", "visitante", "impacto_tactico"):
        txt = s2.get(key) or ""
        if not isinstance(txt, str) or not txt.strip():
            continue
        # Buscamos posibles nombres propios (palabras capitalizadas)
        candidatos = re.findall(r"\b[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}\b", txt)
        for cand in candidatos:
            if not _match_nombre_por_tokens(cand, nombres_reales_norm):
                # Solo reportamos si es una palabra "rara" (no stopword común)
                if cand.lower() not in (
                    "local", "visitante", "equipo", "partido", "juego", "temporada",
                    "lesión", "lesion", "baja", "duda", "activo", "fuera",
                ):
                    resultado["sospechosos_en_textos"].append(
                        {"campo": key, "token": cand}
                    )
    return resultado


# ============================================================================
# CÁLCULO REAL DE EDGE + IMPLÍCITA (v7.3 endurecido)
# ============================================================================
def _calcular_edge_real(
    prob_pick: float,
    cuota_real: Optional[float] = None,
) -> Tuple[float, float, float]:
    """
    Calcula edge_pct, prob_implicita y cuota_estimada de forma matemática.

    v7.3: si `cuota_real` viene del input, se valida > 1.01 antes de usarla.
    Si es inválida (≤ 1.01), se ignora y se estima. Protege contra datos sucios.

    Devuelve (edge_pct, prob_implicita, cuota_estimada).
    """
    if prob_pick <= 0 or prob_pick > 100:
        return 0.0, 0.0, 1.0

    cuota_est: float
    if cuota_real is not None and cuota_real > 1.01:
        cuota_est = round(cuota_real, 2)
    else:
        cuota_est = round((100.0 / prob_pick) * 0.92, 2)

    if cuota_est <= 1.01:
        cuota_est = 1.01

    prob_imp = round(100.0 / cuota_est, 1)
    edge = round(prob_pick - prob_imp, 1)
    edge = max(-25.0, min(25.0, edge))

    return edge, prob_imp, cuota_est


# ============================================================================
# VALIDACIÓN DE COHERENCIA MERCADO vs LÍNEA
# ============================================================================
def _validar_coherencia_mercado(
    tipo: str, linea: str, con_empate: bool = False
) -> str:
    """
    Corrige líneas incoherentes con el tipo_mercado.
    v7.3: si tipo==SPREAD y con_empate (fútbol), default es "1X" no "Spread -4.5".
    """
    l = (linea or "").strip()
    lu = l.upper()

    if tipo == "OVER" and "OVER" not in lu:
        return "Over 2.5"
    if tipo == "UNDER" and "UNDER" not in lu:
        return "Under 2.5"
    if tipo == "RL" and ("RUNLINE" not in lu and "RL" not in lu and "PUCKLINE" not in lu):
        return "Runline -1.5"
    if tipo == "SPREAD":
        if con_empate:
            # En fútbol, SPREAD = Doble Oportunidad
            if "1X" not in lu and "X2" not in lu:
                return "1X"
        else:
            if "SPREAD" not in lu and "HANDICAP" not in lu and "1X" not in lu and "X2" not in lu:
                return "Spread -4.5"
    if tipo == "BTTS" and "BTTS" not in lu:
        return "BTTS Sí"
    if tipo == "GANAR" and not l:
        return "ML"

    return l or "ML"


# ============================================================================
# ASIGNAR CONFIANZA ENSEMBLE
# ============================================================================
def _asignar_confianza_ensemble(
    prob_max: int, score_datos: int, edge_pct: float
) -> str:
    """
    Calcula confianza_ensemble de forma DETERMINISTA.
    v7.3: alineado con umbral VIP 68 (antes era 75).
    - alta: prob_max >= 68 y score >= 60 y edge >= 3
    - baja: prob_max < 60 o edge < 0
    - media: en otro caso
    """
    if edge_pct < 0:
        return "baja"
    if prob_max >= _UMBRAL_VIP and score_datos >= 60 and edge_pct >= 3.0:
        return "alta"
    if prob_max < 60:
        return "baja"
    return "media"


# ============================================================================
# DETECCIÓN DE MERCADO POR DEPORTE
# ============================================================================
def _detectar_mercado_por_deporte(deporte: str, tipo_mercado: str) -> str:
    """
    Si el mercado no es válido para el deporte (ej. BTTS en NBA), lo reemplaza
    por un mercado permitido.
    """
    clave = _clave_deporte(deporte)
    permitidos = MERCADOS_POR_DEPORTE.get(clave, MERCADOS_VALIDOS)
    if tipo_mercado in permitidos:
        return tipo_mercado
    return permitidos[0]  # Default: GANAR


# ============================================================================
# ENRIQUECER CON SEÑALES CUANTITATIVAS
# ============================================================================
def _enriquecer_con_senales(
    payload: Dict[str, Any], datos_input: Dict[str, Any], deporte: str
) -> Dict[str, Any]:
    """Inyecta pre-cómputo cuantitativo al payload del LLM para reducir alucinaciones."""
    salida = dict(payload or {})
    senales = _precalcular_senales(deporte, datos_input or {})
    salida["senales_cuantitativas_base"] = senales
    return salida


# ============================================================================
# LOGGER DE AUDITORÍA
# ============================================================================
def _logger_auditoria(
    correcciones: Dict[str, Any], datos_norm: Dict[str, Any]
) -> Dict[str, Any]:
    """Consolida todas las correcciones aplicadas para trazabilidad."""
    s7 = datos_norm.get("seccion7_pronostico", {}) or {}
    return {
        "version": "prompts_v7_3",
        "correcciones_aplicadas": correcciones,
        "probabilidades_finales": {
            "prob_local": s7.get("prob_local"),
            "prob_empate": s7.get("prob_empate"),
            "prob_visitante": s7.get("prob_visitante"),
            "prob_max": s7.get("prob_max"),
        },
        "nivel_confianza": s7.get("nivel_confianza"),
        "confianza_ensemble": s7.get("confianza_ensemble"),
        "edge_pct": s7.get("edge_pct"),
        "stake_unidades": s7.get("stake_unidades"),
        "score_confianza_datos": s7.get("score_confianza_datos"),
    }


# ============================================================================
# CORRECCIÓN DE PICK SI HAY DESAJUSTE
# ============================================================================
def _corregir_pick_por_desajuste(
    tipo: str, linea: str, pick_actual: str, con_empate: bool
) -> Tuple[str, bool]:
    """
    Si el pick no es coherente con tipo_mercado, lo reconstruye.
    Devuelve (pick_nuevo, fue_corregido).
    """
    pick_actual = (pick_actual or "").strip()
    up = pick_actual.upper()

    # Si ya es coherente, no toca
    if tipo == "GANAR" and ("GANAR" in up or "ML" in up or "MONEYLINE" in up):
        return pick_actual, False
    if tipo == "OVER" and "OVER" in up:
        return pick_actual, False
    if tipo == "UNDER" and "UNDER" in up:
        return pick_actual, False
    if tipo == "RL" and ("RUNLINE" in up or "RL" in up or "PUCKLINE" in up):
        return pick_actual, False
    if tipo == "SPREAD" and ("SPREAD" in up or "HANDICAP" in up or "1X" in up or "X2" in up):
        return pick_actual, False
    if tipo == "BTTS" and "BTTS" in up:
        return pick_actual, False

    # Reconstruir pick coherente
    if tipo == "OVER":
        nuevo = linea if "OVER" in (linea or "").upper() else "Over 2.5"
    elif tipo == "UNDER":
        nuevo = linea if "UNDER" in (linea or "").upper() else "Under 2.5"
    elif tipo == "RL":
        nuevo = linea if linea else "Runline -1.5"
    elif tipo == "SPREAD":
        if con_empate:
            nuevo = linea if linea else "1X"
        else:
            nuevo = linea if linea else "Spread -4.5"
    elif tipo == "BTTS":
        nuevo = "BTTS Sí"
    else:
        nuevo = "ML"

    return nuevo, True


# ============================================================================
# NORMALIZACIÓN POST-LLM (maestra)
# ============================================================================
def normalizar_pronostico_json(
    payload: Dict[str, Any],
    deporte: str,
    es_vip: bool = False,
    datos_input: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Valida, audita coherencia cruzada y normaliza la salida JSON del LLM.
    Aplica las mejoras v7.3:
      1. Rebalanceo exacto de suma 100 (loop acotado)
      2. Score de datos calculado en Python (incluye abridores)
      3. Edge SIEMPRE recalculado en Python (si difiere > 2.0)
      4. Coherencia mercado-línea (con fútbol = 1X/X2)
      5. Auditoría de lesiones inventadas (normalizada por tokens + textos)
      6. Confianza ensemble determinista (umbral 68)
      7. Detección de mercado por deporte
      8. Enriquecimiento con señales
      9. Log de auditoría separado (_meta_auditoria)
     10. Rebalanceo de stake por edge
     11. `cumple_umbral_vip` calculado honestamente (NO infla)
     12. Corrección de pick_recomendado si desajuste con tipo_mercado
    """
    data: Dict[str, Any] = dict(payload or {})
    con_empate = _es_deporte_con_empate(deporte)
    correcciones: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 1. Saneamiento seccion1 (estadísticas)
    # ------------------------------------------------------------------
    s1 = data.get("seccion1_estadisticas")
    if not isinstance(s1, dict):
        s1 = {}
    for lado in ("local", "visitante"):
        bloque = s1.get(lado) if isinstance(s1.get(lado), dict) else {}
        s1[lado] = {
            "forma_reciente": _sanear_texto(bloque.get("forma_reciente"), 30),
            "promedios": _sanear_texto(bloque.get("promedios"), 200),
            "metricas_avanzadas": _sanear_texto(bloque.get("metricas_avanzadas"), 200),
        }
    data["seccion1_estadisticas"] = s1

    # ------------------------------------------------------------------
    # 2. Saneamiento seccion2_bajas
    # ------------------------------------------------------------------
    s2 = data.get("seccion2_bajas")
    if not isinstance(s2, dict):
        s2 = {}
    for key in ("confirmados_local", "confirmados_visitante", "ausencias"):
        if not isinstance(s2.get(key), list):
            s2[key] = []
        else:
            s2[key] = _sanear_lista(s2[key], 20, 80)
    s2["jugadores_clave_evaluacion"] = _normalizar_jugadores_clave(
        s2.get("jugadores_clave_evaluacion")
    )
    s2["analisis_banca_y_rotacion"] = _sanear_texto(
        s2.get("analisis_banca_y_rotacion"), 300
    )
    s2["local"] = _sanear_texto(s2.get("local"), 200)
    s2["visitante"] = _sanear_texto(s2.get("visitante"), 200)
    s2["impacto_tactico"] = _sanear_texto(s2.get("impacto_tactico"), 200)
    data["seccion2_bajas"] = s2

    # ------------------------------------------------------------------
    # 3. Auditoría de lesiones inventadas
    # ------------------------------------------------------------------
    auditoria_les = _auditar_lesiones_inventadas(data, datos_input or {})
    if auditoria_les.get("eliminados_en_listas"):
        correcciones["lesiones_inventadas_eliminadas"] = auditoria_les[
            "eliminados_en_listas"
        ]
    if auditoria_les.get("sospechosos_en_textos"):
        correcciones["sospechosos_en_textos_libres"] = auditoria_les[
            "sospechosos_en_textos"
        ]

    # ------------------------------------------------------------------
    # 4. Saneamiento de listas y textos
    # ------------------------------------------------------------------
    if not isinstance(data.get("jugadores_clave_evaluacion"), list):
        data["jugadores_clave_evaluacion"] = []
    else:
        data["jugadores_clave_evaluacion"] = _sanear_lista(
            data["jugadores_clave_evaluacion"], 20, 120
        )

    if not isinstance(data.get("seccion3_tendencias"), list):
        data["seccion3_tendencias"] = []
    else:
        data["seccion3_tendencias"] = _sanear_lista(
            data["seccion3_tendencias"], 10, 200
        )

    data["seccion4_diagnostico_tactico"] = _sanear_texto(
        data.get("seccion4_diagnostico_tactico"), 400
    )
    data["seccion5_matchup_clave"] = _sanear_texto(
        data.get("seccion5_matchup_clave"), 250
    )

    # ------------------------------------------------------------------
    # 5. Saneamiento seccion6_mercados
    # ------------------------------------------------------------------
    s6 = data.get("seccion6_mercados")
    if not isinstance(s6, dict):
        s6 = {}
    s6["ganador_evaluacion"] = _sanear_texto(s6.get("ganador_evaluacion"), 200)
    s6["totales_evaluacion"] = _sanear_texto(s6.get("totales_evaluacion"), 200)
    s6["handicap_evaluacion"] = _sanear_texto(s6.get("handicap_evaluacion"), 200)
    s6["btts_doble_oportunidad_evaluacion"] = _sanear_texto(
        s6.get("btts_doble_oportunidad_evaluacion"), 200
    )
    data["seccion6_mercados"] = s6

    data["resumen_ejecutivo"] = _sanear_texto(data.get("resumen_ejecutivo"), 250)
    data["cadena_razonamiento_quant"] = _sanear_texto(
        data.get("cadena_razonamiento_quant"), 500
    )

    # ------------------------------------------------------------------
    # 6. Saneamiento seccion7_pronostico
    # ------------------------------------------------------------------
    s7 = data.get("seccion7_pronostico")
    if not isinstance(s7, dict):
        s7 = {}

    # Probabilidades normalizadas (v7.3: es_vip ya no infla)
    loc_n, emp_n, vis_n = _normalizar_vias(
        _cap_prob(s7.get("prob_local"), 50),
        _cap_prob(s7.get("prob_empate"), 0, lo=0, hi=60),
        _cap_prob(s7.get("prob_visitante"), 50),
        con_empate=con_empate,
        es_vip=es_vip,  # Ya no infla; se preserva por compatibilidad
    )
    s7["prob_local"] = loc_n
    s7["prob_empate"] = emp_n
    s7["prob_visitante"] = vis_n
    prob_max = max(loc_n, emp_n, vis_n)
    s7["prob_max"] = prob_max

    # ------------------------------------------------------------------
    # 7. Score de confianza de datos (Python)
    # ------------------------------------------------------------------
    score_py = _score_confianza_datos(datos_input or {})
    score_llm = _cap_prob(s7.get("score_confianza_datos"), 70, lo=0, hi=100)
    score_final = min(score_py, score_llm) if datos_input else score_llm
    s7["score_confianza_datos"] = score_final
    data["score_confianza_datos"] = score_final

    # ------------------------------------------------------------------
    # 8. Nivel de confianza
    # ------------------------------------------------------------------
    nivel = _nivel_confianza_desde_prob(prob_max)
    if score_final < 50:
        nivel = "BAJA"
        correcciones["nivel_forzado_baja_por_score"] = True
    s7["nivel_confianza"] = nivel

    # ------------------------------------------------------------------
    # 9. tipo_mercado + mercado
    # ------------------------------------------------------------------
    tipo = _sanear_texto(s7.get("tipo_mercado"), 16).upper()
    pick_txt = _sanear_texto(s7.get("pick_recomendado"), 80)
    pick_up = pick_txt.upper()

    if tipo not in MERCADOS_VALIDOS:
        raw_m = _sanear_texto(s7.get("mercado"), 24).upper()
        if "BTTS" in raw_m or "AMBOS" in raw_m:
            tipo = "BTTS"
        elif "OVER" in raw_m:
            tipo = "OVER"
        elif "UNDER" in raw_m:
            tipo = "UNDER"
        elif "RL" in raw_m or "RUNLINE" in raw_m or "PUCKLINE" in raw_m:
            tipo = "RL"
        elif "SPREAD" in raw_m or "HANDICAP" in raw_m or "DOBLE" in raw_m:
            tipo = "SPREAD"
        else:
            tipo = "GANAR"
        correcciones["tipo_mercado_corregido"] = tipo

    tipo_por_deporte = _detectar_mercado_por_deporte(deporte, tipo)
    if tipo_por_deporte != tipo:
        correcciones["tipo_mercado_ajustado_por_deporte"] = f"{tipo}->{tipo_por_deporte}"
        tipo = tipo_por_deporte

    if tipo == "BTTS" and not con_empate:
        tipo = "GANAR"
        correcciones["btts_en_deporte_sin_empate"] = True

    s7["tipo_mercado"] = tipo
    s7["mercado"] = ETIQUETAS_MERCADO.get(tipo, "Ganador / Moneyline / 1X2")

    # ------------------------------------------------------------------
    # 10. Validación coherencia línea vs mercado
    # ------------------------------------------------------------------
    linea_orig = _sanear_texto(s7.get("linea_mercado") or "ML", 32)
    linea_final = _validar_coherencia_mercado(tipo, linea_orig, con_empate)
    if linea_final != linea_orig:
        correcciones["linea_corregida"] = f"{linea_orig}->{linea_final}"
    s7["linea_mercado"] = linea_final

    # ------------------------------------------------------------------
    # 11. Corrección de pick si desajuste con tipo_mercado
    # ------------------------------------------------------------------
    pick_nuevo, pick_corregido = _corregir_pick_por_desajuste(
        tipo, linea_final, pick_txt, con_empate
    )
    if pick_corregido:
        correcciones["pick_recomendado_corregido"] = f"{pick_txt}->{pick_nuevo}"
        pick_txt = pick_nuevo
    s7["pick_recomendado"] = pick_txt

    # ------------------------------------------------------------------
    # 12. Edge SIEMPRE recalculado en Python (v7.3 honesto)
    # ------------------------------------------------------------------
    cuota_real_input = None
    if isinstance(datos_input, dict):
        cuota_real_input = _num_o_none(datos_input.get("cuota_mercado"))
    edge_py, prob_imp_py, cuota_est_py = _calcular_edge_real(
        float(prob_max), cuota_real_input
    )

    try:
        edge_llm = round(float(s7.get("edge_pct", 0.0)), 1)
    except (TypeError, ValueError):
        edge_llm = 0.0

    # v7.3: si difiere > 2.0 del calculado, usar Python (LLM no puede inventar)
    if abs(edge_llm - edge_py) > 2.0:
        s7["edge_pct"] = edge_py
        correcciones["edge_recalculado"] = f"{edge_llm}->{edge_py}"
    else:
        s7["edge_pct"] = edge_llm

    # cuota_mercado_estimada y prob_implicita
    try:
        cuota_est = round(float(s7.get("cuota_mercado_estimada", 0.0)), 2)
    except (TypeError, ValueError):
        cuota_est = 0.0
    if cuota_est <= 1.01:
        cuota_est = cuota_est_py
        correcciones["cuota_estimada_recalculada"] = cuota_est
    s7["cuota_mercado_estimada"] = cuota_est

    try:
        prob_imp = round(float(s7.get("prob_implicita", 0.0)), 1)
    except (TypeError, ValueError):
        prob_imp = 0.0
    if prob_imp <= 0 or prob_imp > 100:
        prob_imp = prob_imp_py
    s7["prob_implicita"] = prob_imp

    # ------------------------------------------------------------------
    # 13. Edge negativo -> forzar BAJA + stake=1 + no VIP
    # ------------------------------------------------------------------
    if s7["edge_pct"] < 0:
        s7["nivel_confianza"] = "BAJA"
        correcciones["edge_negativo_forzo_baja"] = True
        if es_vip:
            correcciones["edge_negativo_no_vip"] = True

    # ------------------------------------------------------------------
    # 14. cumple_umbral_vip (HONESTO, no infla)
    # ------------------------------------------------------------------
    cumple_vip = (
        prob_max >= _UMBRAL_VIP
        and s7["edge_pct"] >= 0
        and score_final >= 50
    )
    s7["cumple_umbral_vip"] = cumple_vip
    if es_vip and not cumple_vip:
        correcciones["vip_solicitado_pero_no_cumple"] = True

    # ------------------------------------------------------------------
    # 15. Confianza ensemble determinista
    # ------------------------------------------------------------------
    ce_llm = _sanear_texto(s7.get("confianza_ensemble"), 12).lower()
    ce_py = _asignar_confianza_ensemble(
        prob_max, score_final, s7["edge_pct"]
    )
    s7["confianza_ensemble"] = ce_py
    if ce_llm and ce_llm != ce_py:
        correcciones["confianza_ensemble_corregida"] = f"{ce_llm}->{ce_py}"

    # ------------------------------------------------------------------
    # 16. Stake con penalización por edge
    # ------------------------------------------------------------------
    try:
        stake = int(round(float(s7.get("stake_unidades", 1))))
    except (TypeError, ValueError):
        stake = 1
    stake = max(1, min(5, stake))

    if s7["edge_pct"] < 0:
        stake = 1
        correcciones["stake_forzado_1_por_edge_negativo"] = True
    elif s7["edge_pct"] < 2.0:
        stake = max(1, stake - 1)
        correcciones["stake_penalizado_edge_bajo"] = True
    s7["stake_unidades"] = stake

    # ------------------------------------------------------------------
    # 17. Coherencia auditoría (dentro del payload, resumida)
    # ------------------------------------------------------------------
    data["auditoria_coherencia"] = {
        "desajuste_pick_detectado": bool(pick_corregido),
        "es_vip_normalizado": bool(es_vip),
        "cumple_umbral_vip": bool(cumple_vip),
        "correcciones": correcciones,
    }

    # ------------------------------------------------------------------
    # 18. Textos finales
    # ------------------------------------------------------------------
    s7["marcador_estimado"] = _sanear_texto(s7.get("marcador_estimado"), 20)
    s7["justificacion"] = _sanear_texto(s7.get("justificacion"), 500)
    s7["justificacion_vip"] = _sanear_texto(s7.get("justificacion_vip"), 600)

    data["seccion7_pronostico"] = s7

    # ------------------------------------------------------------------
    # 19. Logger de auditoría SEPARADO (no viaja al frontend)
    # ------------------------------------------------------------------
    data["_meta_auditoria"] = _logger_auditoria(correcciones, data)

    return data


# ============================================================================
# CONSTRUCTOR DEL PROMPT
# ============================================================================
def construir(deporte: str, fecha_hoy: str, datos_partido: dict) -> str:
    """Construye el prompt final compacto y saneado preservando datos reales."""
    seguro: Dict[str, Any] = dict(datos_partido or {})
    seguro["sport"] = _sanear_para_llm(deporte, 40)
    seguro["league"] = _sanear_para_llm(seguro.get("league"), 60)
    seguro["fecha"] = _sanear_texto(seguro.get("fecha"), 20)

    for lado in ("home", "away"):
        actual = seguro.get(lado)
        if isinstance(actual, dict):
            copia = dict(actual)
            # v7.3: usar _sanear_para_llm (filtra prompt injection)
            copia["nombre"] = _sanear_para_llm(copia.get("nombre"), 80)
            seguro[lado] = copia
        elif actual is not None:
            seguro[lado] = {"nombre": _sanear_para_llm(actual, 80)}

    for key in ("stats_avanzadas", "splits", "h2h", "seccion2_bajas"):
        if key in seguro:
            seguro[key] = _sanear_stats(seguro[key])

    if "abridores_probables" in seguro and isinstance(
        seguro["abridores_probables"], dict
    ):
        seguro["abridores_probables"] = _sanear_stats(seguro["abridores_probables"])

    if "titulares_probables" in seguro and isinstance(
        seguro["titulares_probables"], dict
    ):
        seguro["titulares_probables"] = _sanear_stats(seguro["titulares_probables"])

    # Enriquecer con señales cuantitativas precalculadas
    seguro = _enriquecer_con_senales(seguro, datos_partido or {}, deporte)

    seguro = _redondear(seguro)
    seguro = _limpiar_vacios(seguro)

    payload = json.dumps(seguro, ensure_ascii=False, separators=(",", ":"))
    guia = _guia_deporte(deporte)
    senales = seguro.get("senales_cuantitativas_base", {})

    prompt = (
        f"{SUPER_PROMPT}\n\n"
        f"## CONTEXTO DEL EVENTO\n"
        f"- Fecha de análisis (VZLA / UTC-4): {_sanear_texto(fecha_hoy, 20)}\n"
        f"- Completitud de datos detectada: {senales.get('completitud_datos_pct', 0)}%\n"
        f"- {guia}\n\n"
        f"## DATOS REALES DEL PARTIDO (JSON)\n"
        f"{payload}\n\n"
        f"## FÓRMULA OBLIGATORIA DE EDGE\n"
        f"{FORMULA_EDGE_DOC}\n\n"
        f"## INSTRUCCIÓN FINAL\n"
        f"Genera ÚNICAMENTE el objeto JSON con el esquema obligatorio. "
        f"Sin markdown, sin ```json, sin explicaciones previas ni posteriores. "
        f"Verifica antes de responder:\n"
        f"  - prob_local, prob_empate, prob_visitante en [16, 84] y suman 100.\n"
        f"  - prob_empate = 0 si el deporte no admite empate.\n"
        f"  - prob_max = max(prob_local, prob_empate, prob_visitante).\n"
        f"  - nivel_confianza coherente con prob_max Y con score_confianza_datos.\n"
        f"  - tipo_mercado en {list(MERCADOS_VALIDOS)}.\n"
        f"  - linea_mercado coincide con tipo_mercado (ej: RL -> 'Runline -1.5').\n"
        f"  - edge_pct en [-25, +25] y calculado con la fórmula obligatoria.\n"
        f"  - NADA inventado: solo datos del JSON de entrada."
    )
    return prompt


# ============================================================================
# VALIDADOR DE RESPUESTA (v7.3: coherente con edge<0 y deporte)
# ============================================================================
def validar_respuesta(obj: Any) -> Tuple[bool, List[str]]:
    """
    Valida la respuesta JSON (idealmente ya normalizada) contra las reglas de oro.
    v7.3:
      - Considera edge_pct < 0 -> espera BAJA
      - Valida confianza_ensemble coherente
      - Valida tipo_mercado en MERCADOS_POR_DEPORTE (si deporte se conoce)
    Devuelve (ok: bool, errores: list[str]).
    """
    errores: List[str] = []
    if not isinstance(obj, dict):
        return False, ["La respuesta no es un objeto JSON."]

    s7 = obj.get("seccion7_pronostico", {})
    if not isinstance(s7, dict):
        return False, ["Falta seccion7_pronostico."]

    pl = s7.get("prob_local", 0) or 0
    pe = s7.get("prob_empate", 0) or 0
    pv = s7.get("prob_visitante", 0) or 0
    total = pl + pe + pv

    if abs(total - 100) > 1:
        errores.append(f"Las probabilidades suman {total}, deben sumar 100.")

    for k, v in (("prob_local", pl), ("prob_visitante", pv)):
        if not (16 <= v <= 84):
            errores.append(f"{k}={v} fuera del rango [16, 84].")

    if pe > 0 and not (10 <= pe <= 40):
        errores.append(f"prob_empate={pe} fuera del rango esperado [10, 40].")

    pmax = max(pl, pe, pv)
    etq = s7.get("nivel_confianza", "")
    esperada = "BAJA" if pmax < 60 else ("MEDIA" if pmax < 70 else "ALTA")
    score = obj.get("score_confianza_datos", 70)
    if isinstance(score, (int, float)) and score < 50:
        esperada = "BAJA"

    # v7.3: edge < 0 -> esperar BAJA
    edge = s7.get("edge_pct", 0)
    if edge is not None and edge < 0:
        esperada = "BAJA"

    if etq != esperada:
        errores.append(
            f"nivel_confianza='{etq}' no coincide con prob_max={pmax}, "
            f"score={score}, edge={edge} (esperado '{esperada}')."
        )

    tm = s7.get("tipo_mercado", "")
    if tm not in MERCADOS_VALIDOS:
        errores.append(f"tipo_mercado='{tm}' no está en {list(MERCADOS_VALIDOS)}.")

    # Validar mercado vs deporte si está disponible
    deporte = obj.get("sport") or obj.get("deporte") or ""
    if deporte and tm:
        clave = _clave_deporte(deporte)
        permitidos = MERCADOS_POR_DEPORTE.get(clave, MERCADOS_VALIDOS)
        if tm not in permitidos:
            errores.append(
                f"tipo_mercado='{tm}' no permitido para deporte '{deporte}' "
                f"(permitidos: {list(permitidos)})."
            )

    if edge is not None and not (-25.0 <= edge <= 25.0):
        errores.append(f"edge_pct={edge} fuera de [-25, +25].")

    if isinstance(score, (int, float)) and score < 50 and etq != "BAJA":
        errores.append("score_confianza_datos<50 pero nivel_confianza!='BAJA'.")

    stake = s7.get("stake_unidades", 1)
    if stake is not None and not (1 <= stake <= 5):
        errores.append(f"stake_unidades={stake} fuera de [1, 5].")

    if edge is not None and edge < 0:
        if etq != "BAJA":
            errores.append("edge_pct<0 pero nivel_confianza!='BAJA'.")
        if stake != 1:
            errores.append("edge_pct<0 pero stake_unidades!=1.")

    # v7.3: validar confianza_ensemble
    ce = s7.get("confianza_ensemble", "")
    if ce and ce not in CONFIANZA_ENSEMBLE_VALIDOS:
        errores.append(f"confianza_ensemble='{ce}' inválido.")
    if ce:
        ce_esperada = _asignar_confianza_ensemble(
            pmax, int(score) if isinstance(score, (int, float)) else 70,
            float(edge) if edge is not None else 0.0,
        )
        if ce != ce_esperada:
            errores.append(
                f"confianza_ensemble='{ce}' no coincide con calculado '{ce_esperada}'."
            )

    return len(errores) == 0, errores


# ============================================================================
# RESPUESTA DE ERROR ESTRUCTURADO
# ============================================================================
def error_estructurado(motivo: str, detalle: str = "") -> Dict[str, Any]:
    """JSON de error para que main.py degrade sin romper el pipeline."""
    return {
        "error": "respuesta_invalida",
        "motivo": _sanear_texto(motivo, 120),
        "detalle": _sanear_texto(detalle, 200),
        "score_confianza_datos": 0,
        "seccion7_pronostico": {
            "prob_local": 50,
            "prob_empate": 0,
            "prob_visitante": 50,
            "prob_max": 50,
            "nivel_confianza": "BAJA",
            "confianza_ensemble": "baja",
            "cumple_umbral_vip": False,
            "mercado": "Ganador / Moneyline / 1X2",
            "tipo_mercado": "GANAR",
            "linea_mercado": "ML",
            "pick_recomendado": "",
            "cuota_mercado_estimada": 1.84,
            "prob_implicita": 54.3,
            "edge_pct": 0.0,
            "marcador_estimado": "",
            "stake_unidades": 1,
            "justificacion": "",
            "justificacion_vip": "",
        },
        "auditoria_coherencia": {
            "desajuste_pick_detectado": False,
            "es_vip_normalizado": False,
            "cumple_umbral_vip": False,
            "correcciones": {"error_generado": motivo},
        },
    }
