"""KromoScore · /api/telegram — webhook del bot (botones aprobar/rechazar + consulta de clave)."""
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler

from comun import (
    get_db, aprobar_pago, rechazar_pago, tg_answer, tg_edit, tg_send, config, h,
    buscar_pago_por_referencia, contacto_coincide, exceso_limite, seguro_igual
)

ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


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


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json(405, {"ok": False})

    def do_POST(self):
        secreto = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
        if not secreto or not seguro_igual(self.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), secreto):
            return self._json(403, {"ok": False})
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n <= 0 or n > 20000:
                return self._json(200, {"ok": True})
            upd = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(upd, dict):
                return self._json(200, {"ok": True})

            db = get_db()
            admin_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")

            cq = upd.get("callback_query")
            if cq:
                msg = cq.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                mid = msg.get("message_id")
                if not admin_id or str((cq.get("from") or {}).get("id", "")) != str(admin_id):
                    tg_answer(cq.get("id"), "No autorizado")
                    return self._json(200, {"ok": True})
                data = str(cq.get("data", "")).strip()
                base = h(msg.get("text") or "")
                if data.startswith("ap:"):
                    pago_id = data[3:]
                    if not ID_RE.match(pago_id):
                        tg_answer(cq["id"], "ID inválido")
                        return self._json(200, {"ok": True})
                    clave, err = aprobar_pago(db, pago_id, por="telegram")
                    tg_answer(cq["id"], "Aprobado" if clave else err)
                    tg_edit(chat_id, mid, base + (f"\n\n✅ APROBADO · Clave: <code>{h(clave)}</code>" if clave else f"\n\n⚠️ {h(err)}"))
                elif data.startswith("re:"):
                    pago_id = data[3:]
                    if not ID_RE.match(pago_id):
                        tg_answer(cq["id"], "ID inválido")
                        return self._json(200, {"ok": True})
                    err = rechazar_pago(db, pago_id, "Rechazado desde Telegram", por="telegram")
                    tg_answer(cq["id"], "Rechazado" if not err else err)
                    tg_edit(chat_id, mid, base + ("\n\n❌ RECHAZADO" if not err else f"\n\n⚠️ {h(err)}"))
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
                tg_send(
                    chat_id,
                    "👋 <b>KromoScore Bot</b>\nPara recibir tu clave VIP escribe:\n"
                    "<code>/clave TU_REFERENCIA TU_CORREO_O_WHATSAPP</code>\n\n"
                    "Escribe <b>precio</b> o <code>/planes</code> para ver los planes VIP.",
                )
            elif bajo.startswith("/clave"):
                partes = texto.split(None, 2)
                if len(partes) < 3:
                    tg_send(chat_id, "Escribe: <code>/clave REFERENCIA CORREO_O_WHATSAPP</code> (los mismos datos con los que reportaste el pago).")
                else:
                    ref = re.sub(r"\s+", " ", partes[1].strip()).upper()
                    contacto = partes[2].strip()
                    p = buscar_pago_por_referencia(db, ref)
                    if not p or not contacto_coincide(p, contacto):
                        tg_send(chat_id, "🔎 No encuentro un pago con esos datos. Revisa la referencia y el correo/WhatsApp.")
                    elif p.get("estado") == "APROBADO" and p.get("clave"):
                        tg_send(chat_id, f"👑 Tu clave VIP: <code>{h(p['clave'])}</code>\nVence: {h(p.get('clave_vence', 'ver web'))}\nIngresa en {h(web)}")
                    elif p.get("estado") == "RECHAZADO":
                        tg_send(chat_id, f"❌ Tu pago ref <code>{h(ref)}</code> fue rechazado: {h(p.get('motivo') or 'No verificado')}.")
                    else:
                        tg_send(chat_id, f"⏳ Tu pago está {h(p.get('estado'))}. Te avisaremos al aprobarse.")
            elif any(k in bajo for k in ("precio", "costo", "cuanto", "vip", "plan")):
                tg_send(chat_id, _texto_planes(config()))
            else:
                tg_send(chat_id, f"🤖 Comandos: <code>/clave REFERENCIA CORREO</code> · Escribe <b>precio</b> · Web: {h(web)}")
            return self._json(200, {"ok": True})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(200, {"ok": True})
