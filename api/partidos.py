"""KromoScore · /api/partidos?fecha=YYYY-MM-DD (v2.1)
Lee 1 documento (snapshots/<fecha>) y responde con caché de borde:
miles de visitas = muy pocas lecturas de Firestore (0 llamadas a Gemini)."""
import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from google.cloud.firestore_v1.base_query import FieldFilter
from comun import get_db, limpiar, ahora, parsear_fecha

FECHA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_DOCS_FALLBACK = 500
ORDEN_ESTADO = {"EN VIVO": 0, "PROGRAMADO": 1, "FINALIZADO": 2}


def _leer_coleccion_fecha(db, coleccion, fecha):
    docs = list(
        db.collection(coleccion)
        .where(filter=FieldFilter("fecha", "==", fecha))
        .limit(MAX_DOCS_FALLBACK)
        .stream()
    )
    items = []
    for d in docs:
        x = d.to_dict() or {}
        if not x.get("id"):
            x["id"] = d.id
        items.append(x)
    return items


def _leer_combinada_fallback(db, fecha):
    parlay_snap = db.collection("parlays_vip").document(fecha).get()
    if not parlay_snap.exists:
        return None
    pdata = parlay_snap.to_dict() or {}
    patas = pdata.get("patas") or []
    if not patas:
        return None
    jugadas_pub = []
    for idx, p in enumerate(patas):
        abierta = idx < 2
        jugadas_pub.append({
            "game_id": p.get("game_id", ""),
            "sport": p.get("sport", ""),
            "league": p.get("league", ""),
            "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
            "tipo_mercado": p.get("tipo_mercado", "GANAR") if abierta else "VIP",
            "mercado": (p.get("pick") or p.get("mercado", "")) if abierta else "",
            "prob": p.get("prob", 0),
            "edge_pct": p.get("edge_pct", 0),
        })
    return {
        "fecha": fecha,
        "prob_promedio": pdata.get("prob_combinada", 0),
        "jugadas": jugadas_pub,
    }


def _sanear_partido(item):
    copia = dict(item)
    copia.pop("actualizado_en", None)
    if copia.get("es_vip") and not copia.get("pick_gratis"):
        copia.pop("analisis", None)
        copia.pop("marcador_estimado", None)
        copia.pop("pick", None)
        copia.pop("tipo_mercado", None)
    return limpiar(copia)


def _ordenar_partidos(lista):
    return sorted(
        lista,
        key=lambda x: (
            ORDEN_ESTADO.get(str(x.get("estado", "")).upper(), 3),
            str(x.get("league", "")),
            str(x.get("hora", "99:99")),
            str(x.get("id", "")),
        ),
    )


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload, cache="no-store"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            fecha_raw = (qs.get("fecha") or [""])[0].strip()
            fecha = fecha_raw or ahora().date().isoformat()
            f = parsear_fecha(fecha) if FECHA_RE.match(fecha) else None
            if f is None:
                return self._json(400, {"ok": False, "error": "Fecha inválida (YYYY-MM-DD)"})

            db = get_db()
            dias = (f - ahora().date()).days
            origen = "snapshot"
            partidos = []
            combinada_dia = None

            snap = db.collection("snapshots").document(fecha).get()
            if snap.exists:
                snap_data = snap.to_dict() or {}
                partidos = snap_data.get("partidos") or []
                combinada_dia = snap_data.get("combinada_dia")
                if not combinada_dia and dias >= 0:
                    combinada_dia = _leer_combinada_fallback(db, fecha)
            else:
                origen = "matches"
                partidos = _leer_coleccion_fecha(db, "matches", fecha)
                if partidos and dias >= 0:
                    combinada_dia = _leer_combinada_fallback(db, fecha)
                if not partidos:
                    origen = "historial"
                    partidos = _leer_coleccion_fecha(db, "historial", fecha)

            limpios = []
            for item in partidos:
                limpio_item = _sanear_partido(item)
                if limpio_item:
                    limpios.append(limpio_item)
            limpios = _ordenar_partidos(limpios)

            if not limpios:
                cache = "public, s-maxage=30, stale-while-revalidate=60"
            elif abs(dias) <= 1:
                cache = "public, s-maxage=60, stale-while-revalidate=120"
            elif dias < -1:
                cache = "public, s-maxage=86400, stale-while-revalidate=3600"
            else:
                cache = "public, s-maxage=300, stale-while-revalidate=60"

            payload = {
                "ok": True,
                "fecha": fecha,
                "origen": origen,
                "total": len(limpios),
                "partidos": limpios,
            }
            if combinada_dia:
                combinada_limpia = limpiar(combinada_dia)
                if combinada_limpia:
                    payload["combinada_dia"] = combinada_limpia

            return self._json(200, payload, cache=cache)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
