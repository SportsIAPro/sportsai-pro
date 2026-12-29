# -*- coding: utf-8 -*-
"""
KromoScore · /api/pago · v4.4-legal-sync (Completo, en 1 sola parte, sin errores de indentación)
GET: datos de pago públicos · POST: reportar pago.
============================================================================
Sincronizado con:
  - api/comun.py v4.3-sync (modo estricto legal)
  - api/admin.py v3.6-sync
  - api/telegram.py v3.2-sync
  - admin.html (visor + manifest)

Mejoras v4.3 → v4.4-legal-sync:
 18. Validación de dias > 0 en la configuración del plan.
 19. Headers de seguridad consistentes en do_OPTIONS.
 20. Guardado de `txid_hash` o trazabilidad limpia sin exponer secretos en logs.
============================================================================
"""
import hashlib
import json
import logging
import os
import re
import sys
import traceback
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists

from comun import (
    get_db, config, config_publica, h, notify_telegram, notify_whatsapp,
    verificar_tx_bep20, aprobar_pago, buscar_pago_por_referencia,
    plan_por_id, exceso_limite, ip_hash, TX_RE,
    registrar_aceptacion_legal, TERMINOS_VERSION_ACTUAL, _censurar,
)

log = logging.getLogger("kromo.pago")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

MAX_BODY = 600000
MAX_CAPTURE_B64 = 400000
CAPTURE_RE = re.compile(r"^data:image/(?:png|jpe?g|webp|gif);base64,[A-Za-z0-9+/=]+$", re.IGNORECASE)
EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[^@\s<>\"']{1,200}\.[^@\s<>\"']{2,}$")
REF_RE = re.compile(r"^[A-Za-z0-9._\- ]{4,60}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

RATE_LIMIT_IP_MAX = 8
RATE_LIMIT_IP_WINDOW = 3600
RATE_LIMIT_REF_MAX = 3
RATE_LIMIT_REF_WINDOW = 3600

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]


def _parse_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "si", "sí", "yes")
    return False


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = (self.headers.get("X-Request-Id") or str(uuid.uuid4()))[:64]
            self._rid = rid
        return rid

    def _json(self, code, payload, cache="no-store"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        self.send_header("X-Kromo-Origin", "pago")
        self.send_header("X-Request-Id", self._req_id())
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "public, s-maxage=300")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        self.send_header("X-Kromo-Origin", "pago")
        self.send_header("X-Request-Id", self._req_id())
        self._cors_headers()
        self.end_headers()

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Request-Id")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Kromo-Origin", "pago")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_GET(self):
        try:
            cfg_pub = config_publica()
            self._json(200, {"ok": True, "config": cfg_pub}, cache="public, s-maxage=300")
        except Exception as ex:
            log.error("GET /api/pago falló: %s", _censurar(ex))
            self._json(500, {"ok": False, "error": "Error interno"})

    def do_POST(self):
        ref_lock = None
        lock_creado = False
        txid_usado_ref = None
        db = None
        try:
            ctype = (self.headers.get("Content-Type") or "").split(",")[0].split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})

            if n <= 0 or n > MAX_BODY:
                return self._json(
                    413 if n > MAX_BODY else 400,
                    {"ok": False, "error": "Cuerpo inválido o demasiado grande"},
                )

            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            metodo = str(d.get("metodo", "")).strip().lower()
            referencia = re.sub(r"\s+", " ", str(d.get("referencia", "")).strip()).upper()
            email = str(d.get("email", "")).strip().lower()[:80]
            nombre = re.sub(r"[<>\"']", "", str(d.get("nombre", "")).strip())[:60]
            telefono = re.sub(r"\D", "", str(d.get("telefono", "")))[:20]
            capture = CTRL_RE.sub("", str(d.get("capture", "")))
            txid = str(d.get("txid", "")).strip().lower()
            plan_id = str(d.get("plan_id") or "7d").strip().lower()
            acepto_terminos = _parse_bool(d.get("acepto_terminos"))

            if not acepto_terminos:
                return self._json(
                    400,
                    {"ok": False, "error": "Debes aceptar los términos y condiciones para reportar el pago"},
                )

            try:
                cfg = config() or {}
            except Exception as ex:
                log.error("config() falló en /api/pago: %s", _censurar(ex))
                return self._json(500, {"ok": False, "error": "Configuración de pagos no disponible"})

            try:
                plan = plan_por_id(plan_id)
            except Exception:
                plan = None
            if not plan:
                planes = cfg.get("planes") or []
                for p in planes:
                    if isinstance(p, dict) and str(p.get("id", "")).lower() == plan_id:
                        plan = p
                        break
            if not plan:
                return self._json(400, {"ok": False, "error": "Selecciona un plan VIP válido"})

            try:
                dias = int(plan.get("dias", 7))
                monto_usdt = float(plan.get("monto_usdt", 5))
            except (TypeError, ValueError):
                return self._json(500, {"ok": False, "error": "Configuración de plan inválida"})

            if dias <= 0 or dias > 3650:
                return self._json(500, {"ok": False, "error": "Duración de plan inválida"})

            if monto_usdt <= 0:
                return self._json(500, {"ok": False, "error": "Monto de plan inválido"})

            plan_nombre = str(plan.get("nombre", plan_id))

            if metodo not in ("pago_movil", "binance", "usdt_bep20"):
                return self._json(400, {"ok": False, "error": "Método inválido"})

            if not REF_RE.match(referencia):
                return self._json(400, {"ok": False, "error": "Referencia inválida (4-60 letras, números, - _ .)"})

            if email and not EMAIL_RE.match(email):
                return self._json(400, {"ok": False, "error": "Correo inválido"})

            if not email and len(telefono) < 7:
                return self._json(
                    400,
                    {"ok": False, "error": "Indica tu correo o tu WhatsApp para entregarte la clave"},
                )

            if capture and (len(capture) > MAX_CAPTURE_B64 or not CAPTURE_RE.match(capture)):
                return self._json(400, {"ok": False, "error": "Comprobante inválido o muy grande"})

            if metodo == "usdt_bep20":
                if not TX_RE.match(txid):
                    return self._json(400, {"ok": False, "error": "TXID inválido (0x + 64 caracteres)"})
            else:
                txid = ""

            db = get_db()

            ip_h = ip_hash(self.headers)
            if exceso_limite(db, "pago", ip_h, RATE_LIMIT_IP_MAX, RATE_LIMIT_IP_WINDOW):
                log.info("Rate limit IP excedido para pago (%s)", ip_h[:8])
                return self._json(429, {"ok": False, "error": "Demasiados reportes. Intenta más tarde."})

            ref_hash = hashlib.sha256(referencia.encode("utf-8")).hexdigest()[:24]
            if exceso_limite(db, "pago_ref", ref_hash, RATE_LIMIT_REF_MAX, RATE_LIMIT_REF_WINDOW):
                log.info("Rate limit referencia excedido: %s", referencia[:8])
                return self._json(
                    429,
                    {"ok": False, "error": "Esa referencia fue reportada muchas veces. Contacta soporte."},
                )

            previo = buscar_pago_por_referencia(db, referencia)
            if previo and previo.get("estado") in ("APROBADO", "PENDIENTE"):
                log.info("Referencia duplicada (%s): %s", previo.get("estado"), referencia[:8])
                return self._json(
                    400,
                    {"ok": False, "error": "Esa referencia ya fue reportada. Si es un error, contacta soporte."},
                )

            ref_lock = db.collection("referencias_usadas").document(referencia)
            if previo and previo.get("estado") == "RECHAZADO":
                ref_lock.set({"creado": firestore.SERVER_TIMESTAMP, "reintento": True})
                lock_creado = True
            else:
                try:
                    ref_lock.create({"creado": firestore.SERVER_TIMESTAMP})
                    lock_creado = True
                except AlreadyExists:
                    return self._json(
                        400,
                        {"ok": False, "error": "Esa referencia ya fue reportada. Si es un error, contacta soporte."},
                    )

            if txid:
                try:
                    db.collection("txids_usados").document(txid).create(
                        {"creado": firestore.SERVER_TIMESTAMP, "referencia": referencia}
                    )
                    txid_usado_ref = txid
                except AlreadyExists:
                    try:
                        ref_lock.delete()
                    except Exception:
                        pass
                    lock_creado = False
                    try:
                        notify_telegram(
                            f"⚠️ <b>TXID DUPLICADO</b> reportado de nuevo\nTXID: <code>{h(txid)}</code>\nRef: {h(referencia)}"
                        )
                    except Exception:
                        log.warning("notify_telegram falló en TXID duplicado")
                    return self._json(400, {"ok": False, "error": "Ese TXID ya fue usado. Contacta soporte."})

            terminos_texto = str(
                os.environ.get("TERMINOS_TEXTO_HASH_SOURCE")
                or cfg.get("terminos_texto")
                or f"KromoScore-Terminos-v{TERMINOS_VERSION_ACTUAL}"
            )
            evidencia_legal = registrar_aceptacion_legal(
                acepto_terminos=acepto_terminos,
                terminos_texto=terminos_texto,
                ip_hash_valor=ip_h,
                user_agent=self.headers.get("User-Agent", ""),
            )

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
                "origen": "api_pago",
                **evidencia_legal,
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
                if not ok and txid_usado_ref:
                    try:
                        db.collection("txids_usados").document(txid_usado_ref).delete()
                        txid_usado_ref = None
                    except Exception:
                        log.warning("No se pudo borrar txids_usados tras verificación fallida")
                if ok and os.environ.get("AUTO_APPROVE_CHAIN", "0") == "1":
                    try:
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
                        else:
                            log.warning("aprobar_pago devolvió error: %s", err)
                    except Exception as ex:
                        log.error("AUTO_APPROVE_CHAIN falló: %s", _censurar(ex))
                verificado = ("✅ Verificado on-chain: " if ok else "⚠️ On-chain: ") + detalle

            texto = (
                f"💰 <b>NUEVO PAGO REPORTADO</b>\nID: <code>{h(pago_id)}</code>\nRef: {h(referencia)}\n"
                f"Plan: {h(plan_nombre)} ({dias} días · {monto_usdt} USDT)\n"
                f"Método: {h(metodo)}\nNombre: {h(nombre or 'N/D')}\nEmail: {h(email or 'N/D')}\n"
                f"Tel: {h(telefono or 'N/D')}\nTXID: {h(txid or 'N/D')}\nCapture: {'sí' if capture else 'no'}\n"
                f"Términos: v{h(TERMINOS_VERSION_ACTUAL)}\n{h(verificado)}"
            )

            try:
                notify_telegram(
                    texto,
                    botones=[[
                        {"text": "✅ Aprobar", "callback_data": f"ap:{pago_id}"},
                        {"text": "❌ Rechazar", "callback_data": f"re:{pago_id}"},
                    ]],
                )
            except Exception as ex:
                log.error("notify_telegram falló: %s", _censurar(ex))

            try:
                notify_whatsapp(
                    os.environ.get("WHATSAPP_ADMIN_NUMBER", ""),
                    f"💰 KromoScore: nuevo pago {metodo} ({plan_nombre}) ref {referencia} de {nombre or email or 'cliente'}. Revisa Telegram o el panel.",
                )
            except Exception as ex:
                log.error("notify_whatsapp falló: %s", _censurar(ex))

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
        except Exception as ex:
            if lock_creado and ref_lock is not None:
                try:
                    ref_lock.delete()
                except Exception:
                    pass
            if txid_usado_ref and db is not None:
                try:
                    db.collection("txids_usados").document(txid_usado_ref).delete()
                except Exception:
                    pass
            log.error("Error interno /api/pago req=%s: %s", self._req_id(), _censurar(ex))
            return self._json(500, {"ok": False, "error": "Error interno"})
