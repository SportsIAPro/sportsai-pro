"""
KromoScore · Webhook de Telegram
- Recibe mensajes y callbacks del bot
- /start [pago_TOKEN]  → guarda chat_id del usuario para enviarle la clave después
- /clave REF CORREO    → recupera clave (fallback si el usuario no abrió el deep link)
- /precio              → muestra plan VIP
- Callbacks: aprobar / rechazar pago (solo ADMIN)
"""
import json, os, re, hmac, hashlib
from datetime import datetime, timezone
from comun import get_db, limpiar, ahora

# ---------- Constantes ----------
BOT_TOKEN      = os.environ.get("TELEGRAM_BOT_TOKEN", "")
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
ADMIN_CHAT_ID  = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
CANAL_ID       = os.environ.get("TELEGRAM_CHANNEL_ID", "@KromoScoreOficial")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ---------- Helpers HTTP ----------
def _json(body, status=200, headers=None):
    h = {"Content-Type": "application/json; charset=utf-8"}
    if headers: h.update(headers)
    return (json.dumps(body, ensure_ascii=False), status, h)

def _send(chat_id, text, reply_markup=None):
    """Envía mensaje a un chat. Retorna True si ok."""
    import urllib.request
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{API}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False

def _edit(chat_id, message_id, text):
    import urllib.request
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{API}/editMessageText", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False

# ---------- Validación de webhook (firma) ----------
def _validar_firma(request):
    if not WEBHOOK_SECRET:
        return True
    firma = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    return hmac.compare_digest(firma, WEBHOOK_SECRET)

# ---------- /start con deep link ----------
def _handle_start(chat_id, texto_completo):
    """
    texto_completo puede ser:
      "/start"
      "/start pago_Xk9mP2nQ"   ← deep link desde la web
    """
    partes = (texto_completo or "").split(maxsplit=1)
    token = partes[1] if len(partes) > 1 else None

    if token and token.startswith("pago_"):
        # Buscar el pago con ese token y guardar chat_id
        db = get_db()
        docs = db.collection("pagos").where("token", "==", token).where("estado", "==", "PENDIENTE").limit(1).get()
        if docs:
            doc = docs[0]
            doc.reference.update({"chat_id": str(chat_id), "chat_actualizado_en": ahora()})
            _send(chat_id,
                  "✅ <b>¡Te registramos!</b>\n\n"
                  f"Referencia: <code>{limpiar(doc.to_dict().get('referencia',''))}</code>\n"
                  f"Método: {limpiar(doc.to_dict().get('metodo',''))}\n\n"
                  "En cuanto el administrador apruebe tu pago, "
                  "te enviaremos tu <b>clave VIP</b> directamente por aquí. 🎟️")
            return
        else:
            _send(chat_id, "⚠️ No encontramos un pago pendiente con ese enlace. "
                           "Si ya reportaste el pago, usa /clave para recuperarlo.")
            return

    # /start normal (sin token)
    _send(chat_id,
          "👋 <b>KromoScore Bot</b>\n\n"
          "Para recibir tu clave VIP escribe:\n"
          "<code>/clave TU_REFERENCIA TU_CORREO_O_WHATSAPP</code>\n\n"
          "Escribe <b>precio</b> para ver el plan VIP.")

# ---------- /clave (fallback) ----------
def _handle_clave(chat_id, args):
    """
    args = "008300901388 correo@… 58424…"
    Busca por referencia + (email o teléfono)
    """
    if len(args) < 2:
        _send(chat_id, "⚠️ Uso: /clave REFERENCIA CORREO_O_WHATSAPP")
        return

    ref = limpiar(args[0])
    contacto = " ".join(args[1:]).lower()

    db = get_db()
    docs = db.collection("pagos").where("referencia", "==", ref).where("estado", "==", "APROBADO").limit(5).get()

    for doc in docs:
        d = doc.to_dict()
        email_ok  = (d.get("email") or "").lower() in contacto
        tel_ok    = (d.get("telefono") or "").replace(" ", "") in contacto.replace(" ", "")
        if email_ok or tel_ok:
            clave = d.get("clave") or "— sin clave —"
            vence = d.get("vence") or "—"
            _send(chat_id,
                  f"✅ <b>Clave encontrada</b>\n\n"
                  f"Referencia: <code>{ref}</code>\n"
                  f"Clave VIP: <code>{clave}</code>\n"
                  f"Válida hasta: {vence}\n\n"
                  "Úsala en la web: Zona VIP → Desbloquear.")
            return

    _send(chat_id, "🔍 No encuentro un pago aprobado con esos datos. "
                   "Revisa la referencia y el correo/WhatsApp.")

# ---------- /precio ----------
def _handle_precio(chat_id):
    try:
        with open("pagos_config.json", "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    monto = cfg.get("monto_usdt", "5")
    dias  = cfg.get("dias_vip", "30")
    _send(chat_id,
          f"👑 <b>Plan VIP KromoScore</b>\n\n"
          f"💰 Precio: <b>{monto} USDT</b>\n"
          f"⏳ Duración: <b>{dias} días</b>\n\n"
          "Beneficios:\n"
          "• Mercados exactos (ganador, hándicap, totales)\n"
          "• Justificación completa de la IA\n"
          "• Combinada del Día\n"
          "• 2 picks gratis al día para todos\n\n"
          "Para adquirirlo: reporta tu pago en la web "
          "https://kromoscore.vercel.app y abre el enlace de Telegram que te daremos.")

# ---------- Notificar al ADMIN sobre nuevo pago ----------
def _notificar_admin_pago(doc_id, d):
    if not ADMIN_CHAT_ID:
        return
    texto = (
        f"💰 <b>NUEVO PAGO REPORTADO</b>\n"
        f"ID: <code>{doc_id}</code>\n"
        f"Ref: {limpiar(d.get('referencia',''))}\n"
        f"Método: {limpiar(d.get('metodo',''))}\n"
        f"Nombre: {limpiar(d.get('nombre',''))}\n"
        f"Email: {limpiar(d.get('email',''))}\n"
        f"Tel: {limpiar(d.get('telefono',''))}\n"
        f"TXID: {limpiar(d.get('txid','') or 'N/D')}\n"
        f"Capture: {'sí' if d.get('capture') else 'no'}\n"
        f"Chat usuario: {limpiar(d.get('chat_id','') or 'no registrado aún')}"
    )
    reply_markup = {
        "inline_keyboard": [[
            {"text": "✅ APROBAR", "callback_data": f"apr:{doc_id}"},
            {"text": "❌ RECHAZAR", "callback_data": f"rec:{doc_id}"}
        ]]
    }
    _send(ADMIN_CHAT_ID, texto, reply_markup)

# ---------- Aprobar / Rechazar (callbacks) ----------
def _handle_callback(chat_id, message_id, data, from_user_id):
    if str(from_user_id) != str(ADMIN_CHAT_ID):
        _send(chat_id, "🚫 No autorizado. Solo el administrador puede aprobar pagos.")
        return

    accion, doc_id = data.split(":", 1)
    db = get_db()
    doc_ref = db.collection("pagos").document(doc_id)
    doc = doc_ref.get()
    if not doc.exists:
        _edit(chat_id, message_id, "⚠️ Pago no encontrado.")
        return

    d = doc.to_dict()

    if accion == "apr":
        # Generar clave
        import secrets as _sec
        clave = "KROMO-" + sec.token_urlsafe(8).replace("-", "").replace("", "").upper()
        # Fecha de vencimiento
        from datetime import timedelta
        dias = int(d.get("dias_vip") or 30) if "dias_vip" in d else 30
        vence_dt = datetime.now(timezone.utc) + timedelta(days=dias)
        vence = vence_dt.strftime("%Y-%m-%d")

        doc_ref.update({
            "estado": "APROBADO",
            "clave": clave,
            "vence": vence,
            "aprobado_en": ahora(),
            "aprobado_por": str(from_user_id),
        })

        # 1) Avisar al ADMIN
        _edit(chat_id, message_id,
              f"✅ <b>APROBADO</b> · Clave: <code>{clave}</code>\n"
              f"Ref: {limpiar(d.get('referencia',''))} · {limpiar(d.get('metodo',''))}\n"
              f"Válida hasta: {vence}")

        # 2) Enviar clave al USUARIO si registró chat_id
        chat_usuario = d.get("chat_id")
        if chat_usuario:
            ok = _send(chat_usuario,
                       f"✅ <b>¡Pago aprobado!</b>\n\n"
                       f"Referencia: <code>{limpiar(d.get('referencia',''))}</code>\n"
                       f"Clave VIP: <code>{clave}</code>\n"
                       f"Válida hasta: <b>{vence}</b>\n\n"
                       "Úsala en la web: Zona VIP → Desbloquear.\n"
                       "¡Gracias por confiar en KromoScore! 🎟️")
            if ok:
                _send(ADMIN_CHAT_ID, f"📤 Clave enviada al usuario (chat {chat_usuario}).")
            else:
                _send(ADMIN_CHAT_ID, f"⚠️ No se pudo enviar la clave al chat {chat_usuario}. "
                                      f"El usuario puede recuperarla con /clave.")
        else:
            _send(ADMIN_CHAT_ID,
                  "ℹ️ El usuario aún no abrió el enlace de Telegram. "
                  "La clave quedará disponible cuando use /clave o abra el deep link.")

    elif accion == "rec":
        doc_ref.update({"estado": "RECHAZADO", "rechazado_en": ahora()})
        _edit(chat_id, message_id,
              f"❌ <b>RECHAZADO</b>\nRef: {limpiar(d.get('referencia',''))}")
        chat_usuario = d.get("chat_id")
        if chat_usuario:
            _send(chat_usuario,
                  "❌ Tu pago fue rechazado. Revisa los datos e intenta de nuevo. "
                  "Si crees que es un error, escribe a soporte.")

# ---------- Router principal ----------
def handler(request):
    # 1) Validar firma del webhook
    if not _validar_firma(request):
        return _json({"ok": False, "error": "firma inválida"}, 403)

    # 2) Parsear update
    try:
        update = request.get_json(force=True)
    except Exception:
        return _json({"ok": False, "error": "JSON inválido"}, 400)

    if not update:
        return _json({"ok": True})

    # 3) Mensaje de texto
    msg = update.get("message")
    if msg:
        chat_id = msg.get("chat", {}).get("id")
        texto   = (msg.get("text") or "").strip()
        from_id = msg.get("from", {}).get("id")

        if texto == "/start" or texto.startswith("/start "):
            _handle_start(chat_id, texto)
        elif texto.startswith("/clave"):
            partes = texto.split()[1:]
            _handle_clave(chat_id, partes)
        elif texto.lower() in ("precio", "/precio"):
            _handle_precio(chat_id)
        # Ignorar otros mensajes (no respondemos para no spammear)

    # 4) Callback query (botones inline)
    cq = update.get("callback_query")
    if cq:
        cq_id     = cq.get("id")
        from_id   = cq.get("from", {}).get("id")
        chat_id   = cq.get("message", {}).get("chat", {}).get("id")
        msg_id    = cq.get("message", {}).get("message_id")
        data      = cq.get("data", "")
        # Responder al callback (quita el "reloj" del botón)
        import urllib.request
        urllib.request.urlopen(
            urllib.request.Request(f"{API}/answerCallbackQuery",
                                   data=json.dumps({"callback_query_id": cq_id}).encode(),
                                   headers={"Content-Type": "application/json"}),
            timeout=5)
        if data.startswith("apr:") or data.startswith("rec:"):
            _handle_callback(chat_id, msg_id, data, from_id)

    return _json({"ok": True})
