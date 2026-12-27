# -*- coding: utf-8 -*-
"""
KromoScore - Backend package (v9.2.0)
============================================================================
Permite imports como:
    from backend import fuentes
    from backend import prompts
    from backend import main
    from backend import ensemble
    from backend import calibracion
    from backend import stats_nba
    from backend import stats_savant
    from backend import stats_fbref
    from backend import autoaprendizaje
    from backend import publicar_canal
    from backend import generar_clave

O directamente:
    from backend import *

Notas:
  - Este __init__.py NO importa los módulos hijos (import lazy).
    Importar `backend` no carga pandas/firebase-admin/google-genai;
    cada módulo se carga cuando se accede a él.
  - `main` solo ejecuta lógica cuando se invoca como script
    (`if __name__ == "__main__"`), no al importarlo.
  - Si un módulo listado en `__all__` no existe en disco,
    `from backend import *` lanzará ImportError con el nombre del
    módulo faltante. Es el comportamiento estándar de Python.
  - Usa `modulos_disponibles()` para verificar qué módulos existen
    sin importarlos (útil en tests o diagnóstico).
============================================================================
"""
import importlib.util as _ilu

__title__ = "KromoScore Backend"
__version__ = "9.2.0"
__version_info__ = (9, 2, 0)
__schema_version__ = 9
__prompts_version__ = "7.3"
__build_date__ = "2026-12-27"
__author__ = "KromoScore"
__license__ = "Proprietary"

# Módulos por capa (orden documental):
# - core:        fuentes, prompts, main
# - análisis:    ensemble, calibracion
# - stats:       stats_nba, stats_savant, stats_fbref
# - auxiliares:  autoaprendizaje, publicar_canal, generar_clave
__all__ = (
    # core
    "fuentes",
    "prompts",
    "main",
    # análisis
    "ensemble",
    "calibracion",
    # stats avanzadas
    "stats_nba",
    "stats_savant",
    "stats_fbref",
    # auxiliares
    "autoaprendizaje",
    "publicar_canal",
    "generar_clave",
)


def modulos_disponibles():
    """
    Devuelve un dict {nombre_modulo: bool} indicando si el módulo hijo
    existe en el paquete sin importarlo (usa importlib.util.find_spec).

    Útil para diagnóstico y tests sin cargar dependencias pesadas.
    """
    disponibles = {}
    for nombre in __all__:
        try:
            spec = _ilu.find_spec(f"{__name__}.{nombre}")
            disponibles[nombre] = spec is not None
        except Exception:
            disponibles[nombre] = False
    return disponibles
