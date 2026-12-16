import json
from typing import Any, Dict, List


def construir_prompt_partido(
    partido: Dict[str, Any],
    lecciones_liga: List[str] | None = None,
    es_vip: bool = False,
) -> str:
    lecciones = [str(x).strip() for x in (lecciones_liga or []) if str(x).strip()][:5]
    bloque_lecciones = (
        "LECCIONES RECIENTES DE ESTA LIGA (EVITAR REPETIR ERRORES):\n- " + "\n- ".join(lecciones)
        if lecciones
        else "LECCIONES RECIENTES DE ESTA LIGA: Ninguna registrada aún."
    )

    payload_partido: Dict[str, Any] = {
        "id": partido.get("id", ""),
        "liga": partido.get("liga", ""),
        "nombre_liga": partido.get("nombre_liga", ""),
        "deporte": partido.get("deporte", ""),
        "local": partido.get("local", ""),
        "visita": partido.get("visita", ""),
        "fecha": partido.get("fecha", ""),
        "hora": partido.get("hora", ""),
        "estado": partido.get("estado", "PENDIENTE"),
        "metricas_local": partido.get("metricas_local", {}),
        "metricas_visita": partido.get("metricas_visita", {}),
        "h2h_resumen": partido.get("h2h_resumen", []),
        "lesiones_local": partido.get("lesiones_local", []),
        "lesiones_visita": partido.get("lesiones_visita", []),
        "cuotas": partido.get("cuotas", {}),
    }

    return f"""Eres el motor estadístico y cuantitativo de KromoScore. Analiza el partido usando ÚNICAMENTE los datos reales provistos en `datos_partido`.

REGLAS ESTRICTAS DE VERACIDAD (CERO INVENCIÓN):
1. Nunca inventes nombres de jugadores, abridores, cuotas, líneas ni porcentajes de victorias/derrotas que no estén en `datos_partido`. Si no hay dato de lesión o cuota, indícalo como "No reportado en fuente".
2. Si el partido es de un deporte sin empate regulatorio (NBA, MLB, LVBP, NHL, NFL), `prob_empate` SIEMPRE debe ser `0`. Solo en Fútbol puede haber `prob_empate > 0` (habitualmente entre `15` y `32`).
3. Las probabilidades `prob_local`, `prob_empate` y `prob_visitante` deben sumar `100` (o quedar ajustadas con coherencia matemática) y estar en rangos realistas (`50` a `84` para el favorito claro). Nunca uses `95` ni `100`.
4. Calcula `edge_pct` (ventaja estadística estimada entre `1.5` y `11.5`) comparando la probabilidad real del modelo con la probabilidad implícita si existe cuota en `datos_partido`, o con la línea base de la liga si no hay cuota.

FÓRMULAS DE PROYECCIÓN POR DEPORTE (APLICAR ANTES DE ELEGIR EL PICK):
- **MLB y LVBP (Béisbol):** Cruza `prom_anotado_5`, `prom_permitido_5`, `prom_split_anotado`, `prom_split_permitido` y bajas/ausencias. Proyecta carreras totales (`carreras_proyectadas_total`) y margen del favorito. Usa `tipo_mercado`:
  - `RL` (Run Line, ej. `-1.5`) si el favorito local proyecta ventaja clara y consistencia ofensiva/pitcheo.
  - `OVER` o `UNDER` (ej. `OVER 8.5` o `UNDER 7.5`) si el total proyectado supera o queda por debajo de la línea esperada.
  - `GANAR` (Moneyline) si el margen proyectado es cerrado o competitivo.
- **NBA (Básquet):** Cruza puntos anotados/permitidos recientes y bajas OUT/GTD. Proyecta total de puntos y ganador/margen usando `GANAR`, `SPREAD`, `OVER` o `UNDER`.
- **NHL (Hockey):** Cruza goles a favor/en contra y tendencia de goles usando `GANAR`, `OVER`, `UNDER` o `RL` (Puckline).
- **Fútbol (EPL, LALIGA, SERIEA, BUNDESLIGA, LIGUE1, UCL, UEL, LIGA_MX, LIBERTADORES, Selecciones):** Proyecta goles local y visita con base en promedios y splits (`prom_split_anotado` / `prom_split_permitido`). Usa `GANAR`, `OVER` (ej. `OVER 2.5`), `UNDER` (ej. `UNDER 2.5`) o `BTTS`.
- **NFL (Fútbol Americano):** Cruza puntos a favor/en contra y bajas clave usando `GANAR`, `SPREAD`, `OVER` o `UNDER`.

{bloque_lecciones}

DATOS DEL PARTIDO (`datos_partido`):
{json.dumps(payload_partido, ensure_ascii=False, indent=2)}

RESPONDE ÚNICAMENTE CON UN JSON VÁLIDO (SIN MARKDOWN, SIN TEXTO ANTES NI DESPUÉS) CON ESTA ESTRUCTURA EXACTA:
{{
  "prob_local": 58,
  "prob_empate": 0,
  "prob_visitante": 42,
  "confianza_pct": 74,
  "semaforo": "VERDE",
  "tipo_mercado": "GANAR",
  "pick": "Equipo Favorito GANAR",
  "marcador_estimado": "Ej. 5-3 o 112-105 o 2-1",
  "edge_pct": 5.4,
  "es_vip_sugerido": {"true" if es_vip else "false"},
  "resumen_ejecutivo": "Síntesis clara en 1-2 oraciones basada en números reales.",
  "analisis_estadistico": "Explicación cuantitativa basada en últimos 5 juegos, splits local/visita y H2H real.",
  "tendencias_clave": [
    "Tendencia real 1 con números",
    "Tendencia real 2 con números"
  ],
  "bajas_y_claves": {{
    "resumen_bajas": "Estado real de lesiones/ausencias o 'Sin bajas reportadas en fuente'.",
    "confirmados_local": [],
    "confirmados_visitante": [],
    "ausencias": [],
    "analisis_banca_y_rotacion": "Impacto real o 'Sin cambios de rotación reportados'."
  }},
  "jugadores_clave_evaluacion": [],
  "mercados_alternativos": [
    "Alternativa 1 con criterio estadístico",
    "Alternativa 2 con criterio estadístico"
  ]
}}
"""


def construir_prompt_resumen_telegram(partidos_resumen: List[Dict[str, Any]], fecha_ve: str) -> str:
    return f"""Genera un resumen breve, claro y directo en español para el canal de Telegram de KromoScore correspondiente a la jornada del {fecha_ve}.
Usa ÚNICAMENTE los datos suministrados. No inventes resultados ni cuotas.

PARTIDOS:
{json.dumps(partidos_resumen[:12], ensure_ascii=False, indent=2)}
"""
