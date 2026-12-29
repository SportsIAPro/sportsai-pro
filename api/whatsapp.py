# -*- coding: utf-8 -*-
"""
KromoScore · /api/whatsapp · v3.1-sync (Completo, en 1 sola parte)
Webhook de WhatsApp Cloud API (con firma de Meta verificada).
============================================================================
Cambios v2.0 → v3.0 (sin quitar nada, solo blindar y sincronizar):
  1. Validación isinstance(value, dict) en changes.
  2. _safe_wa() loguea origen enmascarado (últimos 4 dígitos).
  3. log.info de mensajes recibidos (origen enmascarado + tipo).
  4. log.warning cuando WHATSAPP_VERIFY_TOKEN vacío.
  5. Comentarios explicativos.

Cambios v3.0 → v3.1-sync (sincronizado con comun.py v4.2-sync, admin.py v3.5-sync,
pago.py v4.3-legal-sync y telegram.py v3.1-sync):
  6. Inserción segura de API_DIR en sys.path antes de importar comun.
  7. Censura de secretos (_censurar) en _safe_wa y en el except final.
  8. Clave de rate_limit hasheada con SHA-256 para evitar PII en Firestore.
  9. Fallback seguro para mid_doc si la sanitización deja cadena vacía.
============================================================================
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import traceback
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from google.api_core.exceptions import AlreadyExists
from firebase_admin import firestore

from comun import (
    get_db, config, notify_whatsapp, buscar_pago_por_referencia,
    contacto_coincide, exceso_limite, seguro_igual, _censurar
)

log = logging.getLogger("kromo.whatsapp")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

MAX_BODY = 200000

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]


def _texto_planes(cfg):
    planes = cfg.get("planes") or []
    web = cfg.get("url_web", "")
    if planes:
        lineas = ["👑 *Planes VIP KromoScore:*"]
        for p in planes:
            nombre = p.get("nombre") or p.get("id", "VIP")
            dias = p.get("dias", "")
            monto = p.get("monto_usdt", "")
            lineas.append(f"• *{nombre}* ({dias} días): *{monto} USDT*")
        lineas.append(f"\nPaga por USDT BEP20, Binance o Pago Móvil en {web}")
        return "\n".join(lineas)
    return (
        f"👑 KromoScore VIP: {cfg.get('monto_usdt', 5)} USDT por {cfg.get('dias_vip', 30)} días. "
        f"Paga en {web}"
    )


def _normalizar_ref(texto):
    limpio = re.sub(r"^(?:/clave|clave|referencia|ref)[:\s#-]*", "", texto.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", limpio).strip().upper()


def _mask_origen(origen):
    s = str(origen or "")
    return f"***{s[-4:]}" if len(s) >= 4 else "****"


def _origen_rl_key(origen):
    digits = "".join(c for c in str(origen or "") if c.isdigit())
    if not digits:
        return "desconocido"
    return hashlib.sha256(digits.encode("utf-8")).hexdigest()[:24]


def _safe_wa(numero, texto):
    try:
        return notify_whatsapp(numero, texto)
    except Exception as ex:
        log.warning("notify_whatsapp falló para %s: %s", _mask_origen(numero), _censurar(ex))
        return False


class handler(BaseHTTPRequestHandler):
    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = self.headers.get("X-Request-Id", "") or str(uuid.uuid4())
            self._rid = rid[:64]
        return self._rid

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _text(self, code, body):
        b = str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Kromo-Origin", "whatsapp")
        self.send_header("X-Request-Id", self._req_id())
        self._cors_headers()
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Hub-Signature-256, X-Request-Id")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_HEAD(self):
        self._text(200, "")

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
        if not token:
            log.warning("WHATSAPP_VERIFY_TOKEN vacío (req_id=%s)", self._req_id())
            return self._text(403, "forbidden")
        if (
            q.get("hub.mode", [""])[0] == "subscribe"
            and seguro_igual(q.get("hub.verify_token", [""])[0], token)
        ):
            return self._text(200, q.get("hub.challenge", [""])[0])
        log.warning("WhatsApp GET verify falló (req_id=%s)", self._req_id())
        return self._text(403, "forbidden")

    def do_POST(self):
        try:
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._text(200, "EVENT_RECEIVED")
            if n < 0 or n > MAX_BODY:
                return self._text(200, "EVENT_RECEIVED")
            raw = self.rfile.read(n) if n else b"{}"
            secreto = os.environ.get("WHATSAPP_APP_SECRET", "")
            firma = self.headers.get("X-Hub-Signature-256", "")
            esperado = (
                "sha256=" + hmac.new(secreto.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                if secreto else ""
            )
            if not secreto or not hmac.compare_digest(firma.encode("utf-8"), esperado.encode("utf-8")):
                log.warning("WhatsApp firma inválida (req_id=%s)", self._req_id())
                return self._text(403, "forbidden")

            try:
                data = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._text(200, "EVENT_RECEIVED")
            if not isinstance(data, dict):
                return self._text(200, "EVENT_RECEIVED")

            try:
                db = get_db()
            except Exception as ex:
                log.error("get_db falló en WhatsApp: %s", _censurar(ex))
                return self._text(200, "EVENT_RECEIVED")
            try:
                cfg = config() or {}
            except Exception as ex:
                log.warning("config() falló en WhatsApp: %s", _censurar(ex))
                cfg = {}

            entries = data.get("entry")
            if not isinstance(entries, list):
                return self._text(200, "EVENT_RECEIVED")

            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                changes = entry.get("changes") or []
                if not isinstance(changes, list):
                    continue
                for ch in changes:
                    if not isinstance(ch, dict):
                        continue
                    value = ch.get("value") or {}
                    if not isinstance(value, dict):
                        continue
                    messages = value.get("messages") or []
                    if not isinstance(messages, list):
                        continue
                    for msg in messages:
                        if not isinstance(msg, dict):
                            continue
                        mid = str(msg.get("id", ""))
                        origen = str(msg.get("from", ""))
                        if not mid or not origen:
                            continue
                        mid_doc = re.sub(r"[^A-Za-z0-9._\-]", "_", mid)[:120] or hashlib.sha256(mid.encode("utf-8")).hexdigest()[:32]
                        try:
                            db.collection("wa_procesados").document(mid_doc).create({"t": firestore.SERVER_TIMESTAMP})
                        except AlreadyExists:
                            continue
                        if exceso_limite(db, "wa", _origen_rl_key(origen), 15, 600):
                            log.info("WhatsApp rate limit %s", _mask_origen(origen))
                            continue
                        tipo = str(msg.get("type", "") or "")
                        log.info("WhatsApp msg recibido de %s tipo=%s", _mask_origen(origen), tipo)
                        if tipo != "text":
                            _safe_wa(origen, "🤖 KromoScore: por ahora solo leo texto. Escribe 'precio' o tu referencia de pago.")
                            continue
                        texto = ((msg.get("text") or {}).get("body") or "").strip()[:200]
                        bajo = texto.lower()
                        ref_candidata = _normalizar_ref(texto)
                        p = buscar_pago_por_referencia(db, ref_candidata) if len(ref_candidata) >= 4 else None
                        if p and contacto_coincide(p, origen):
                            if p.get("estado") == "APROBADO" and p.get("clave"):
                                _safe_wa(
                                    origen,
                                    f"👑 KromoScore: tu clave VIP es {p['clave']} (vence {p.get('clave_vence', 'ver web')}). Ingresa en {cfg.get('url_web')}",
                                )
                            elif p.get("estado") == "RECHAZADO":
                                _safe_wa(
                                    origen,
                                    f"❌ KromoScore: tu pago ref {ref_candidata} fue rechazado ({p.get('motivo') or 'No verificado'}). Escríbenos para revisarlo.",
                                )
                            else:
                                _safe_wa(origen, f"⏳ Tu pago está {p.get('estado')}. Te avisaremos al aprobarse.")
                        elif any(k in bajo for k in ("precio", "cuanto", "costo", "vip", "plan")):
                            _safe_wa(origen, _texto_planes(cfg))
                        elif any(k in bajo for k in ("clave", "referencia")):
                            _safe_wa(
                                origen,
                                "🔑 Escribe aquí solo tu número de referencia, desde el mismo WhatsApp con el que reportaste el pago.",
                            )
                        else:
                            _safe_wa(
                                origen,
                                "🤖 KromoScore: recibimos tu mensaje. Escribe 'precio' o tu referencia de pago. Un humano te atiende en horario laboral.",
                            )
            return self._text(200, "EVENT_RECEIVED")
        except Exception as ex:
            log.error("WhatsApp POST excepción (req_id=%s): %s", self._req_id(), _censurar(ex))
            return self._text(200, "EVENT_RECEIVED")
