"""KromoScore · /api/pago — GET: datos de pago públicos · POST: reportar pago."""
import json
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists

from comun import (
    get_db, config, config_publica, h, notify_telegram, notify_whatsapp,
    verificar_tx_bep20, aprobar_pago, buscar_pago_por_referencia,
    plan_por_id, exceso_limite, ip_hash, TX_RE
)

MAX_BODY = 600000
CAPTURE_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[^@\s<>\"']{1,200}\.[^@\s<>\"']{2,}$")
REF_RE = re.compile(r"^[A-Za-z0-9._\- ]{4,60}$")

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="no-store"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_GET(self):
        try:
            self._json(200, {"ok": True, "config": config_publica()}, cache="public, s-maxage=300")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._json(500, {"ok": False, "error": "Error interno"})

    def do_POST(self):
        ref_lock = None
        lock_creado = False
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})
            if n <= 0 or n > MAX_BODY:
                return self._json(413 if n > MAX_BODY else 400, {"ok": False, "error": "Cuerpo inválido o demasiado grande"})
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            metodo = str(d.get("metodo", "")).strip().lower()
            referencia = re.sub(r"\s+", " ", str(d.get("referencia", "")).strip()).upper()
            email = str(d.get("email", "")).strip().lower()[:80]
            nombre = re.sub(r"[<>\"']", "", str(d.get("nombre", "")).strip())[:60]
            telefono = re.sub(r"\D", "", str(d.get("telefono", "")))[:20]
            capture = str(d.get("capture", ""))
            txid = str(d.get("txid", "")).strip().lower()
            plan_id = str(d.get("plan_id") or "7d").strip().lower()

            plan = plan_por_id(plan_id)
            if not plan:
                return self._json(400, {"ok": False, "error": "Selecciona un plan VIP válido"})
            dias = int(plan.get("dias", 7))
            monto_usdt = float(plan.get("monto_usdt", 5))
            plan_nombre = str(plan.get("nombre", plan_id))

            if metodo not in ("pago_movil", "binance", "usdt_bep20"):
                return self._json(400, {"ok": False, "error": "Método inválido"})
            if not REF_RE.match(referencia):
                return self._json(400, {"ok": False, "error": "Referencia inválida (4-60 letras, números, - _ .)"})
            if email and not EMAIL_RE.match(email):
                return self._json(400, {"ok": False, "error": "Correo inválido"})
            if not email and len(telefono) < 7:
                return self._json(400, {"ok": False, "error": "Indica tu correo o tu WhatsApp para entregarte la clave"})
            if capture and (len(capture) > 400000 or not CAPTURE_RE.match(capture)):
                return self._json(400, {"ok": False, "error": "Comprobante inválido o muy grande"})
            if metodo == "usdt_bep20" and not TX_RE.match(txid):
                return self._json(400, {"ok": False, "error": "TXID inválido (0x + 64 caracteres)"})
            if metodo != "usdt_bep20":
                txid = ""

            db = get_db()
            if exceso_limite(db, "pago", ip_hash(self.headers), 8, 3600):
                return self._json(429, {"ok": False, "error": "Demasiados reportes. Intenta más tarde."})

            previo = buscar_pago_por_referencia(db, referencia)
            if previo and previo.get("estado") in ("APROBADO", "PENDIENTE"):
                return self._json(400, {"ok": False, "error": "Esa referencia ya fue reportada. Si es un error, contacta soporte."})

            ref_lock = db.collection("referencias_usadas").document(referencia)
            if previo and previo.get("estado") == "RECHAZADO":
                ref_lock.set({"creado": firestore.SERVER_TIMESTAMP, "reintento": True})
                lock_creado = True
            else:
                try:
                    ref_lock.create({"creado": firestore.SERVER_TIMESTAMP})
                    lock_creado = True
                except AlreadyExists:
                    return self._json(400, {"ok": False, "error": "Esa referencia ya fue reportada. Si es un error, contacta soporte."})

            if txid and db.collection("txids_usados").document(txid).get().exists:
                try:
                    ref_lock.delete()
                except Exception:
                    pass
                lock_creado = False
                notify_telegram(
                    f"⚠️ <b>TXID DUPLICADO</b> reportado de nuevo\nTXID: <code>{h(txid)}</code>\nRef: {h(referencia)}"
                )
                return self._json(400, {"ok": False, "error": "Ese TXID ya fue usado. Contacta soporte."})

            cfg = config()
            doc = {
                "referencia": referencia,
                "fecha": datetime.now(timezone.utc).isoformat(),
                "estado": "PENDIENTE",
                "metodo": metodo,
                "email": email,
                "nombre": nombre,
                "telefono": telefono,
                "capture": capture,
                "txid": txid,
                "plan_id": plan_id,
                "plan_nombre": plan_nombre,
                "dias": dias,
                "monto_usdt": monto_usdt,
            }
            ref = db.collection("pagos_pendientes").add(doc)[1]
            pago_id = ref.id
            ref_lock.set({"pago_id": pago_id, "creado": firestore.SERVER_TIMESTAMP})

            verificado = ""
            if metodo == "usdt_bep20":
                ok, detalle, emisor = verificar_tx_bep20(txid, cfg.get("bep20_address", ""), monto_usdt)
                upd = {"verificacion_chain": detalle, "chain_ok": bool(ok)}
                if emisor:
                    upd["chain_emisor"] = emisor
                ref.set(upd, merge=True)
                if ok:
                    try:
                        db.collection("txids_usados").document(txid).create(
                            {"pago_id": pago_id, "creado": firestore.SERVER_TIMESTAMP}
                        )
                    except AlreadyExists:
                        ref.set({"verificacion_chain": "TXID ya usado por otro pago"}, merge=True)
                        ok = False
                        detalle = "TXID ya usado por otro pago"
                if ok and os.environ.get("AUTO_APPROVE_CHAIN", "0") == "1":
                    clave, err = aprobar_pago(db, pago_id, por="auto-chain")
                    if clave:
                        return self._json(200, {
                            "ok": True,
                            "id": pago_id,
                            "referencia": referencia,
                            "plan_id": plan_id,
                            "plan_nombre": plan_nombre,
                            "dias": dias,
                            "monto_usdt": monto_usdt,
                            "estado": "APROBADO",
                            "clave": clave,
                            "detalle": detalle,
                        })
                verificado = ("✅ Verificado on-chain: " if ok else "⚠️ On-chain: ") + detalle

            texto = (
                f"💰 <b>NUEVO PAGO REPORTADO</b>\nID: <code>{h(pago_id)}</code>\nRef: {h(referencia)}\n"
                f"Plan: {h(plan_nombre)} ({dias} días · {monto_usdt} USDT)\n"
                f"Método: {h(metodo)}\nNombre: {h(nombre or 'N/D')}\nEmail: {h(email or 'N/D')}\n"
                f"Tel: {h(telefono or 'N/D')}\nTXID: {h(txid or 'N/D')}\nCapture: {'sí' if capture else 'no'}\n{h(verificado)}"
            )
            notify_telegram(
                texto,
                botones=[[
                    {"text": "✅ Aprobar", "callback_data": f"ap:{pago_id}"},
                    {"text": "❌ Rechazar", "callback_data": f"re:{pago_id}"},
                ]],
            )
            notify_whatsapp(
                os.environ.get("WHATSAPP_ADMIN_NUMBER", ""),
                f"💰 KromoScore: nuevo pago {metodo} ({plan_nombre}) ref {referencia} de {nombre or email or 'cliente'}. Revisa Telegram o el panel.",
            )
            return self._json(200, {
                "ok": True,
                "id": pago_id,
                "referencia": referencia,
                "plan_id": plan_id,
                "plan_nombre": plan_nombre,
                "dias": dias,
                "monto_usdt": monto_usdt,
                "estado": "PENDIENTE",
            })
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            if lock_creado and ref_lock is not None:
                try:
                    ref_lock.delete()
                except Exception:
                    pass
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
```[cite: 18]

---

### 2. `api/vip.py`
```python
"""KromoScore · /api/vip (v2.3) — puerta VIP server-side (valida clave, entrega picks ordenados y combinada)."""
import json
import os
import re
import sys
import time
import traceback
from datetime import timedelta
from http.server import BaseHTTPRequestHandler

from google.cloud.firestore_v1.base_query import FieldFilter
from comun import get_db, limpiar, exceso_limite, ip_hash, ahora, parsear_fecha

CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{10}$")
MAX_BODY = 2048
MAX_VIP_PICKS = 300
ORDEN_ESTADO = {"EN VIVO": 0, "PROGRAMADO": 1, "FINALIZADO": 2}
CAMPOS_INTERNOS = (
    "actualizado_en",
    "creado_en",
    "intentos_ia",
    "schema_version",
    "analisis_error",
    "leccion_registrada",
    "archivado",
)
DEFAULT_ORIGINS = "https://kromoscore.vercel.app,https://sportsai-pro.vercel.app,https://sportsai-pro-backend.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]


def serializar(doc):
    data = doc.to_dict() or {}
    for campo in CAMPOS_INTERNOS:
        data.pop(campo, None)
    if not data.get("game_id"):
        data["game_id"] = doc.id
    if not data.get("id"):
        data["id"] = data["game_id"]
    return limpiar(data)


def _prob_segura(x):
    try:
        return float(x.get("prob_max") or 0)
    except (TypeError, ValueError):
        return 0.0


def _ordenar_picks(lista, fecha_hoy, fecha_manana):
    def _rank_fecha(f):
        if f == fecha_hoy:
            return 0
        if f == fecha_manana:
            return 1
        return 2

    return sorted(
        lista,
        key=lambda x: (
            _rank_fecha(str(x.get("fecha", ""))),
            ORDEN_ESTADO.get(str(x.get("estado", "")).upper(), 3),
            -_prob_segura(x),
            str(x.get("league", "")),
            str(x.get("hora", "99:99")),
            str(x.get("game_id", "")),
        ),
    )


def _serializar_parlay(doc):
    pdata = serializar(doc)
    if not pdata:
        return None
    patas = pdata.get("patas") or []
    if patas and not pdata.get("jugadas"):
        pdata["jugadas"] = [
            {
                "game_id": p.get("game_id", ""),
                "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                "mercado": p.get("pick") or p.get("mercado", ""),
                "prob": p.get("prob", 0),
            }
            for p in patas
        ]
    if "prob_combinada" in pdata and "prob_promedio" not in pdata:
        pdata["prob_promedio"] = pdata["prob_combinada"]
    return pdata


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_GET(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_POST(self):
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})

            if length <= 0 or length > MAX_BODY:
                return self._json(413, {"ok": False, "error": "Solicitud inválida o demasiado grande"})

            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            clave = str(data.get("clave", "")).strip().upper()
            if not CLAVE_RE.match(clave):
                return self._json(400, {"ok": False, "error": "Formato de clave inválido (KROMO-XXXXXXXXXX)"})

            db = get_db()
            if exceso_limite(db, "vip", ip_hash(self.headers), 40, 600):
                return self._json(429, {"ok": False, "error": "Demasiados intentos. Espera unos minutos."})

            snap = db.collection("suscriptores_vip").document(clave).get()
            if not snap.exists:
                time.sleep(0.4)
                return self._json(401, {"ok": False, "error": "Clave inválida"})

            sub = snap.to_dict() or {}
            if sub.get("activo") is not True:
                return self._json(401, {"ok": False, "error": "Clave desactivada"})

            vence = parsear_fecha(sub.get("vence"))
            if vence is None:
                return self._json(401, {"ok": False, "error": "Clave sin fecha de vencimiento"})

            hoy_dt = ahora()
            if vence < hoy_dt.date():
                return self._json(401, {"ok": False, "error": "Clave vencida (" + vence.isoformat() + ")"})

            fechas = [(hoy_dt + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            picks_raw = [
                serializar(d)
                for d in db.collection("matches_vip")
                .where(filter=FieldFilter("fecha", "in", fechas))
                .limit(MAX_VIP_PICKS)
                .stream()
            ]
            picks = _ordenar_picks([p for p in picks_raw if p], fechas[1], fechas[2])

            parlay = None
            for f in (fechas[1], fechas[2]):
                p = db.collection("parlays_vip").document(f).get()
                if p.exists:
                    parlay = _serializar_parlay(p)
                    break

            return self._json(200, {"ok": True, "vence": vence.isoformat(), "picks": picks, "parlay": parlay})
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno. Intenta de nuevo."})
```[cite: 19]
