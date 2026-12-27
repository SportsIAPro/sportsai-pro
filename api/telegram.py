# -*- coding: utf-8 -*-
"""
KromoScore · /api/telegram · v3.0 (Completo, en 1 sola parte)
Webhook del bot (botones aprobar/rechazar + consulta de clave).
============================================================================
Cambios v2.0 → v3.0 (sin quitar nada, solo blindar y sincronizar):
  1. _safe_tg loguea la excepción completa (no solo el nombre).
  2. X-Kromo-Origin: telegram en respuestas.
  3. X-Robots-Tag: noindex, nofollow en respuestas.
  4. log.warning de secret inválido incluye req_id.
  5. Comentarios explicativos.
============================================================================
"""
import json
import logging
import os
import re
import sys
import traceback
import uuid
from http.server import BaseHTTPRequestHandler

from comun import (
    get_db, aprobar_pago, rechazar_pago, tg_answer, tg_edit, tg_send, config, h,
    buscar_pago_por_referencia, contacto_coincide, exceso_limite, seguro_igual,
    ip_hash,
)

log = logging.getLogger("kromo.telegram")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]


def _texto_planes(cfg):
    planes = cfg.get("planes") or []
    web = h(cfg.get("url_web", ""))
    if planes:
        lineas = ["👑 <b>Planes VIP KromoScore:</b>"]
        for p in planes:
            nombre = h(p.get("nombre") or p.get("id", "VIP"))
            dias = h(p.get("dias", ""))
            monto = h(p.get("monto_usdt", ""))
            lineas.append(f"• <b>{nombre}</b> ({dias} días): <b>{monto} USDT</b>")
        lineas.append(f"\nPaga por USDT BEP20, Binance o Pago Móvil en {web}")
        return "\n".join(lineas)
    return (
        f"👑 VIP: {h(cfg.get('monto_usdt', 5))} USDT por {h(cfg.get('dias_vip', 30))} días. "
        f"Paga por USDT BEP20, Binance o Pago Móvil en {web}"
    )


def _safe_tg(fn, *args, **kwargs):
    """Envuelve llamadas a Telegram en try/except para no romper el webhook."""
    try:
        return fn(*args, **kwargs)
    except Exception as ex:
        log.warning("Telegram call %s falló: %s", fn.__name__, ex)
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

    def _json(self, code, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Kromo-Origin", "telegram")
        self.send_header("X-Request-Id", self._req_id())
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Telegram-Bot-Api-Secret-Token, X-Request-Id")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_HEAD(self):
        self._json(
            405,
            {"ok": False, "error": "Método no permitido"},
            extra_headers={"Allow": "POST, OPTIONS"},
        )

    def do_GET(self):
        self._json(
            405,
            {"ok": False, "error": "Método no permitido"},
            extra_headers={"Allow": "POST, OPTIONS"},
        )

    def do_POST(self):
        secreto = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
        if not secreto or not seguro_igual(
            self.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), secreto
        ):
            log.warning(
                "Webhook secret inválido desde IP hash %s (req_id=%s)",
                ip_hash(self.headers)[:12],
                self._req_id(),
            )
            return self._json(403, {"ok": False, "error": "No autorizado"})

        try:
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(200, {"ok": True})
            if n <= 0 or n > 20000:
                return self._json(200, {"ok": True})
            try:
                upd = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._json(200, {"ok": True})
            if not isinstance(upd, dict):
                return self._json(200, {"ok": True})

            db = get_db()
            admin_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()

            cq = upd.get("callback_query")
            if cq:
                cq_id = cq.get("id")
                msg = cq.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                mid = msg.get("message_id")
                from_id = str((cq.get("from") or {}).get("id", ""))
                if not admin_id or from_id != str(admin_id):
                    if isinstance(cq_id, str) and cq_id:
                        _safe_tg(tg_answer, cq_id, "No autorizado")
                    return self._json(200, {"ok": True})
                data = str(cq.get("data", "")).strip()
                base = h(msg.get("text") or "")
                if data.startswith("ap:"):
                    pago_id = data[3:]
                    if not ID_RE.match(pago_id):
                        if isinstance(cq_id, str) and cq_id:
                            _safe_tg(tg_answer, cq_id, "ID inválido")
                        return self._json(200, {"ok": True})
                    clave, err = aprobar_pago(db, pago_id, por="telegram")
                    if isinstance(cq_id, str) and cq_id:
                        _safe_tg(tg_answer, cq_id, "Aprobado" if clave else err)
                    if chat_id and mid:
                        _safe_tg(
                            tg_edit,
                            chat_id,
                            mid,
                            base + (
                                f"\n\n✅ APROBADO · Clave: <code>{h(clave)}</code>"
                                if clave else f"\n\n⚠️ {h(err)}"
                            ),
                        )
                    log.info(
                        "Telegram aprobó pago %s -> %s",
                        pago_id[:8],
                        "OK" if clave else f"ERR:{err}",
                    )
                elif data.startswith("re:"):
                    pago_id = data[3:]
                    if not ID_RE.match(pago_id):
                        if isinstance(cq_id, str) and cq_id:
                            _safe_tg(tg_answer, cq_id, "ID inválido")
                        return self._json(200, {"ok": True})
                    err = rechazar_pago(db, pago_id, "Rechazado desde Telegram", por="telegram")
                    if isinstance(cq_id, str) and cq_id:
                        _safe_tg(tg_answer, cq_id, "Rechazado" if not err else err)
                    if chat_id and mid:
                        _safe_tg(
                            tg_edit,
                            chat_id,
                            mid,
                            base + ("\n\n❌ RECHAZADO" if not err else f"\n\n⚠️ {h(err)}"),
                        )
                    log.info(
                        "Telegram rechazó pago %s -> %s",
                        pago_id[:8],
                        "OK" if not err else f"ERR:{err}",
                    )
                else:
                    if isinstance(cq_id, str) and cq_id:
                        _safe_tg(tg_answer, cq_id, "Acción no reconocida")
                return self._json(200, {"ok": True})

            m = upd.get("message") or {}
            chat_id = (m.get("chat") or {}).get("id")
            texto = (m.get("text") or "").strip()[:200]
            if not chat_id or not texto:
                return self._json(200, {"ok": True})
            if exceso_limite(db, "tg", str(chat_id), 15, 600):
                return self._json(200, {"ok": True})

            web = config().get("url_web", "")
            bajo = texto.lower()
            if bajo.startswith("/start") or bajo.startswith("/ayuda"):
                _safe_tg(
                    tg_send,
                    chat_id,
                    "👋 <b>KromoScore Bot</b>\nPara recibir tu clave VIP escribe:\n"
                    "<code>/clave TU_REFERENCIA TU_CORREO_O_WHATSAPP</code>\n\n"
                    "Escribe <b>precio</b> o <code>/planes</code> para ver los planes VIP.",
                )
            elif bajo.startswith("/clave"):
                partes = texto.split(None, 2)
                if len(partes) < 3:
                    _safe_tg(
                        tg_send,
                        chat_id,
                        "Escribe: <code>/clave REFERENCIA CORREO_O_WHATSAPP</code> (los mismos datos con los que reportaste el pago).",
                    )
                else:
                    ref = re.sub(r"\s+", " ", partes[1].strip()).upper()
                    contacto = partes[2].strip()
                    p = buscar_pago_por_referencia(db, ref)
                    if not p or not contacto_coincide(p, contacto):
                        _safe_tg(
                            tg_send,
                            chat_id,
                            "🔎 No encuentro un pago con esos datos. Revisa la referencia y el correo/WhatsApp.",
                        )
                    elif p.get("estado") == "APROBADO" and p.get("clave"):
                        _safe_tg(
                            tg_send,
                            chat_id,
                            f"👑 Tu clave VIP: <code>{h(p['clave'])}</code>\n"
                            f"Vence: {h(p.get('clave_vence', 'ver web'))}\nIngresa en {h(web)}",
                        )
                    elif p.get("estado") == "RECHAZADO":
                        _safe_tg(
                            tg_send,
                            chat_id,
                            f"❌ Tu pago ref <code>{h(ref)}</code> fue rechazado: "
                            f"{h(p.get('motivo') or 'No verificado')}.",
                        )
                    else:
                        _safe_tg(
                            tg_send,
                            chat_id,
                            f"⏳ Tu pago está {h(p.get('estado'))}. Te avisaremos al aprobarse.",
                        )
            elif any(k in bajo for k in ("precio", "costo", "cuanto", "vip", "plan")):
                _safe_tg(tg_send, chat_id, _texto_planes(config()))
            else:
                _safe_tg(
                    tg_send,
                    chat_id,
                    f"🤖 Comandos: <code>/clave REFERENCIA CORREO</code> · Escribe <b>precio</b> · Web: {h(web)}",
                )
            return self._json(200, {"ok": True})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(200, {"ok": True})
