"""KromoScore · api/comun.py — utilidades compartidas (NO es un endpoint). · v3.0
============================================================================
Fusión definitiva de v2.5 + v2.6 + v2.7. Sin recortes, sin degradaciones.

Cambios v2.7 → v3.0:
  1. _censurar() amplía secretos: TELEGRAM_BOT_TOKEN, WHATSAPP_TOKEN,
     INTERNAL_VERIFY_SECRET, VIP_HISTORIAL_TOKEN, VIP_READ_TOKEN,
     ADMIN_KEY, GEMINI_API_KEY, GROQ_API_KEY, ODDS_API_KEY, APISPORTS_KEY.
  2. verificar_sesion_vip_activa(): valida ttl_seg, log.debug de expiración.
  3. exceso_limite(): validación de parámetros con try/except (maximo, ventana,
     ident). Evita TypeError con None.
  4. ip_hash(): try/except para headers que no son dict.
  5. config_publica(): oculta binance_email si binance_email_activo=False.
  6. seguro_igual_env() con validación de nombre_var.
  7. aprobar_pago(): lectura transaccional de clave_ref (cierra race condition).
  8. Comentarios explicativos.
============================================================================
"""
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import string
import time
from datetime import date, datetime, timezone, timedelta

import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

log = logging.getLogger("kromo")
if not log.handlers:
    logging.basicConfig(level=logging.INFO)

VZLA = timezone(timedelta(hours=-4))
USDT_BEP20 = "0x55d398326f99059fF775485246999027B3197955"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
BSC_RPCS = [
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-rpc.publicnode.com",
]
TX_RE = re.compile(r"^0x[0-9a-f]{64}$")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
CLAVE_VIP_RE = re.compile(r"^KROMO-[A-Z0-9]{8,16}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")
MAX_USDT_RAZONABLE = 100000.0
SESION_VIP_TTL_SEG = 300

_db = None
_cfg = None
_cfg_ts = 0.0
_CFG_TTL = 300.0


def _censurar(texto, secretos_extra=None):
    msg = str(texto or "")
    secretos = [
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("WHATSAPP_TOKEN", "").strip(),
        os.environ.get("INTERNAL_VERIFY_SECRET", "").strip(),
        os.environ.get("VIP_HISTORIAL_TOKEN", "").strip(),
        os.environ.get("VIP_READ_TOKEN", "").strip(),
        os.environ.get("ADMIN_KEY", "").strip(),
        os.environ.get("GEMINI_API_KEY", "").strip(),
        os.environ.get("GROQ_API_KEY", "").strip(),
        os.environ.get("ODDS_API_KEY", "").strip(),
        os.environ.get("APISPORTS_KEY", "").strip(),
    ]
    if secretos_extra:
        secretos.extend(secretos_extra)
    for s in secretos:
        if s:
            msg = msg.replace(s, "***")
    return msg


def get_db():
    global _db
    if _db is not None:
        return _db
    raw = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
    if not raw:
        raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")
    try:
        info = json.loads(raw)
        if not isinstance(info, dict):
            raise ValueError("Credenciales inválidas")
    except Exception as ex:
        raise RuntimeError(f"FIREBASE_CREDENTIALS_JSON inválido: {ex}")
    if not firebase_admin._apps:
        if isinstance(info.get("private_key"), str):
            info["private_key"] = info["private_key"].replace("\\n", "\n")
        firebase_admin.initialize_app(credentials.Certificate(info))
    _db = firestore.client()
    return _db


def config():
    global _cfg, _cfg_ts
    if _cfg is not None and (time.time() - _cfg_ts) < _CFG_TTL:
        return _cfg
    env_cfg = os.environ.get("PAGOS_CONFIG_JSON", "").strip()
    if env_cfg:
        try:
            data = json.loads(env_cfg)
            if isinstance(data, dict):
                _cfg = data
                _cfg_ts = time.time()
                return _cfg
        except Exception:
            pass
    base = os.path.dirname(os.path.realpath(__file__))
    rutas = (
        os.path.join(base, "_config", "pagos_config.json"),
        os.path.join(base, "pagos_config.json"),
        os.path.join(base, "..", "pagos_config.json"),
        os.path.join(os.getcwd(), "pagos_config.json"),
    )
    for ruta in rutas:
        if os.path.exists(ruta):
            with open(ruta, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"pagos_config.json debe ser un objeto JSON: {ruta}")
            _cfg = data
            _cfg_ts = time.time()
            return _cfg
    raise FileNotFoundError("pagos_config.json no encontrado")


def config_publica():
    c = config()
    claves = (
        "version", "idioma", "pais",
        "moneda", "moneda_label", "monto_usdt", "dias_vip", "planes",
        "binance_id", "binance_email", "binance_email_activo",
        "bep20_address", "bep20_red", "bep20_token_symbol",
        "bep20_decimals", "confirmaciones_minimas", "minimo_usdt_bep20",
        "pago_movil_banco", "pago_movil_cedula", "pago_movil_cedula_raw",
        "pago_movil_telefono", "pago_movil_telefono_raw",
        "whatsapp_soporte", "whatsapp_url_base",
        "telegram_bot", "telegram_bot_url",
        "telegram_canal", "telegram_canal_url",
        "url_web", "url_web_slash",
        "disclaimer_pago", "tiempo_verificacion",
        "soporte_horario", "soporte_tz",
        "limite_dias_min_clave", "limite_dias_max_clave",
    )
    result = {k: c.get(k, "") for k in claves}
    if not c.get("binance_email_activo"):
        result["binance_email"] = ""
    return result


def plan_por_id(plan_id):
    for p in config().get("planes", []):
        if str(p.get("id", "")) == str(plan_id):
            return p
    return None


def ahora():
    return datetime.now(VZLA)


def h(valor):
    return html.escape(str(valor if valor is not None else ""), quote=False)


def limpiar(valor):
    if isinstance(valor, (datetime, date)):
        return valor.isoformat()
    if isinstance(valor, dict):
        return {str(k): limpiar(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple, set)):
        return [limpiar(v) for v in valor]
    if isinstance(valor, (str, int, float, bool)) or valor is None:
        return valor
    if hasattr(valor, "path"):
        return str(valor.path)
    return str(valor)


def parsear_fecha(valor):
    if isinstance(valor, datetime):
        return valor.astimezone(VZLA).date() if valor.tzinfo else valor.date()
    if isinstance(valor, date):
        return valor
    if hasattr(valor, "to_datetime"):
        try:
            return valor.to_datetime().astimezone(VZLA).date()
        except Exception:
            pass
    try:
        a, m, d = str(valor or "").strip()[:10].split("-")
        return date(int(a), int(m), int(d))
    except (ValueError, TypeError):
        return None


def ip_hash(headers):
    try:
        if not headers or not hasattr(headers, "get"):
            return hashlib.sha256(b"desconocida").hexdigest()[:32]
        ip = headers.get("x-forwarded-for", "") or headers.get("x-real-ip", "") or "desconocida"
        ip_limpia = str(ip).split(",")[0].strip()[:64] or "desconocida"
        return hashlib.sha256(ip_limpia.encode("utf-8")).hexdigest()[:32]
    except Exception:
        return hashlib.sha256(b"desconocida").hexdigest()[:32]


def seguro_igual(a, b):
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def seguro_igual_env(nombre_var, valor):
    esperado = (os.environ.get(str(nombre_var or ""), "") or "").strip()
    prov = str(valor or "").strip()
    if not esperado or not prov:
        return False
    return hmac.compare_digest(esperado.encode("utf-8"), prov.encode("utf-8"))


def verificar_sesion_vip_activa(db, clave, session_id, ttl_seg=SESION_VIP_TTL_SEG):
    """Verifica si una clave VIP y su sesión en subcolección están activas y vigentes."""
    if db is None:
        return False, "Base de datos no disponible"
    c_up = str(clave or "").strip().upper()
    s_id = str(session_id or "").strip()
    if not CLAVE_VIP_RE.match(c_up) or not SESSION_ID_RE.match(s_id):
        return False, "Formato inválido"
    try:
        ttl_val = max(1, float(ttl_seg or SESION_VIP_TTL_SEG))
    except (TypeError, ValueError):
        ttl_val = SESION_VIP_TTL_SEG
    try:
        snap = db.collection("suscriptores_vip").document(c_up).get()
        if not snap.exists:
            return False, "Clave inválida"
        sub = snap.to_dict() or {}
        if sub.get("activo") is not True:
            return False, "Clave desactivada"
        vence = parsear_fecha(sub.get("vence"))
        if vence is None or vence < ahora().date():
            return False, "Clave vencida"
        s_snap = (
            db.collection("suscriptores_vip")
            .document(c_up)
            .collection("sesiones")
            .document(s_id)
            .get()
        )
        if not s_snap.exists:
            return False, "Sesión inexistente"
        sd = s_snap.to_dict() or {}
        last_seen = float(sd.get("last_seen", 0) or 0)
        if (time.time() - last_seen) > ttl_val:
            log.debug("Sesión VIP expirada %s/%s", c_up[:6], s_id[:6])
            return False, "Sesión expirada"
        return True, ""
    except Exception as ex:
        log.warning("verificar_sesion_vip_activa falló: %s", _censurar(ex))
        return False, "Error verificando sesión"


def exceso_limite(db, nombre, ident, maximo, ventana_seg):
    try:
        max_val = max(1, int(maximo or 1))
    except (TypeError, ValueError):
        max_val = 1
    try:
        win_val = max(1, float(ventana_seg or 1))
    except (TypeError, ValueError):
        win_val = 1.0
    ident_val = str(ident or "desconocida")[:64]
    ref = db.collection("rate_limit").document(f"{nombre}_{ident_val}")

    @firestore.transactional
    def _tx(tx):
        snap = ref.get(transaction=tx)
        t = time.time()
        d = snap.to_dict() if snap.exists else {}
        if not d or t - float(d.get("ventana", 0)) > win_val:
            tx.set(ref, {"ventana": t, "n": 1})
            return False
        n = int(d.get("n", 0)) + 1
        tx.update(ref, {"n": n})
        return n > max_val

    for intento in range(1, 3):
        try:
            return _tx(db.transaction())
        except Exception as ex:
            log.warning(f"rate limit intento {intento} falló: {_censurar(ex)}")
            if intento < 2:
                time.sleep(0.3)
    log.exception("rate limit falló tras 2 intentos (se permite la solicitud)")
    return False


def generar_clave():
    chars = string.ascii_uppercase + string.digits
    return "KROMO-" + "".join(secrets.choice(chars) for _ in range(10))


def nueva_clave(db, dias, email="sin-email", origen="manual"):
    try:
        dias_int = int(dias)
    except (TypeError, ValueError):
        dias_int = int(config().get("dias_vip", 30))
    dias_int = max(1, min(365, dias_int))

    for _ in range(100):
        clave = generar_clave()
        if not db.collection("suscriptores_vip").document(clave).get().exists:
            break
    else:
        raise RuntimeError("No se pudo generar una clave única")
    vence = ahora() + timedelta(days=dias_int)
    db.collection("suscriptores_vip").document(clave).set({
        "activo": True, "vence": vence.strftime("%Y-%m-%d"),
        "creado": ahora().strftime("%Y-%m-%d %H:%M:%S"),
        "email": email or "sin-email", "tipo": f"VIP-{dias_int}DIAS", "origen": origen,
    })
    return clave, vence.strftime("%Y-%m-%d")


def _tg(metodo, payload):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.warning("TELEGRAM_BOT_TOKEN no configurado")
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/{metodo}"
        with requests.Session() as s:
            r = s.post(url, json=payload, timeout=8)
        if r.status_code != 200:
            log.error("Telegram %s -> %s %s", metodo, r.status_code, _censurar(r.text[:200]))
            return False
        return True
    except Exception as e:
        log.error("Telegram %s falló: %s", metodo, type(e).__name__)
        return False


def notify_telegram(texto, botones=None):
    chat = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()
    if not chat:
        log.warning("TELEGRAM_ADMIN_CHAT_ID no configurado")
        return False
    payload = {"chat_id": chat, "text": texto[:4000], "parse_mode": "HTML"}
    if botones:
        payload["reply_markup"] = {"inline_keyboard": botones}
    ok = _tg("sendMessage", payload)
    if not ok:
        log.warning(f"notify_telegram falló (chat_id parcial: ***{chat[-4:] if len(chat) >= 4 else '****'})")
    return ok


def tg_answer(callback_id, texto=""):
    return _tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": str(texto)[:190]})


def tg_edit(chat_id, message_id, texto):
    return _tg("editMessageText", {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": texto[:4000],
        "parse_mode": "HTML",
    })


def tg_send(chat_id, texto):
    return _tg("sendMessage", {"chat_id": chat_id, "text": texto[:4000], "parse_mode": "HTML"})


def notify_whatsapp(numero, texto):
    token = os.environ.get("WHATSAPP_TOKEN", "").strip()
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    destino = "".join(c for c in str(numero or "") if c.isdigit())
    if not token or not phone_id or not destino:
        return False
    try:
        url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
        with requests.Session() as s:
            r = s.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": destino,
                    "type": "text",
                    "text": {"body": texto[:3500]},
                },
                timeout=8,
            )
        if r.status_code != 200:
            log.error("WhatsApp -> %s %s", r.status_code, _censurar(r.text[:200]))
        return r.status_code == 200
    except Exception as e:
        log.error("WhatsApp falló: %s", type(e).__name__)
        return False


def _rpc(metodo, params):
    ultimo = None
    with requests.Session() as s:
        for url in BSC_RPCS:
            try:
                r = s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params}, timeout=8)
                j = r.json() if r.ok else {}
                if "result" in j:
                    return j["result"]
                ultimo = j.get("error") or r.status_code
            except Exception as e:
                ultimo = type(e).__name__
            time.sleep(0.3)
    raise RuntimeError(f"RPC BSC no disponible: {_censurar(ultimo)}")


def verificar_tx_bep20(txid, direccion, minimo_usdt):
    txid = (txid or "").strip().lower()
    if not TX_RE.match(txid):
        return False, "TXID con formato inválido", None
    if not direccion or not ADDR_RE.match(str(direccion)):
        return False, "Dirección BEP20 no configurada", None
    try:
        minimo_val = float(minimo_usdt)
    except (TypeError, ValueError):
        return False, "Monto mínimo inválido", None
    if minimo_val <= 0:
        return False, "Monto mínimo debe ser mayor a 0", None
    if minimo_val > MAX_USDT_RAZONABLE:
        return False, "Monto mínimo fuera de rango razonable", None

    try:
        rec = _rpc("eth_getTransactionReceipt", [txid])
        if not rec:
            return False, "TXID no encontrado (¿aún sin confirmar?)", None
        if rec.get("status") != "0x1":
            return False, "La transacción falló en la red", None
        actual = int(_rpc("eth_blockNumber", []), 16)
        if actual - int(rec.get("blockNumber", "0x0"), 16) < 3:
            return False, "Esperando confirmaciones (reintenta en 1 minuto)", None
    except Exception as e:
        return False, _censurar(str(e)), None

    destino_topic = "0x" + "0" * 24 + str(direccion)[2:].lower()
    for lg in rec.get("logs", []):
        topics = lg.get("topics") or []
        if (
            str(lg.get("address", "")).lower() == USDT_BEP20.lower()
            and len(topics) >= 3
            and topics[0].lower() == TRANSFER_TOPIC
            and topics[2].lower() == destino_topic
        ):
            raw_data = str(lg.get("data") or "0x0")
            monto = (int(raw_data, 16) if raw_data != "0x" else 0) / 10 ** 18
            emisor = "0x" + topics[1][-40:]
            if monto > MAX_USDT_RAZONABLE:
                return False, f"Monto inusualmente alto: {monto:.2f} USDT", emisor
            if monto >= minimo_val - 1e-9:
                return True, f"{monto:.2f} USDT recibidos on-chain", emisor
            return False, f"Monto insuficiente: {monto:.2f} USDT", emisor
    return False, "La transacción no envía USDT a tu dirección", None


def buscar_pago_por_referencia(db, referencia):
    if referencia is None:
        return None
    ref_clean = re.sub(r"\s+", " ", str(referencia).strip()).upper()
    if len(ref_clean) < 4:
        return None
    for doc in db.collection("pagos_pendientes").where(filter=FieldFilter("referencia", "==", ref_clean)).limit(1).stream():
        d = doc.to_dict() or {}
        d["id"] = doc.id
        return d
    return None


def contacto_coincide(pago, texto):
    if not isinstance(pago, dict):
        return False
    t = (texto or "").strip().lower()
    if not t:
        return False
    em = str(pago.get("email", "")).strip().lower()
    if em and t == em:
        return True
    dig = "".join(c for c in t if c.isdigit())
    tel = "".join(c for c in str(pago.get("telefono", "")) if c.isdigit())
    return len(dig) >= 7 and len(tel) >= 7 and dig[-8:] == tel[-8:]


def aprobar_pago(db, pago_id, por="admin"):
    if not isinstance(pago_id, str) or not pago_id or "/" in pago_id:
        return None, "ID inválido"
    ref = db.collection("pagos_pendientes").document(pago_id)

    @firestore.transactional
    def _tx(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return None, "Pago inexistente", None, None
        p = snap.to_dict() or {}
        if p.get("estado") != "PENDIENTE":
            return None, f"El pago ya está {p.get('estado')}", None, None
        try:
            dias = int(p.get("dias") or config().get("dias_vip", 30))
        except (TypeError, ValueError):
            dias = 30
        dias = max(1, min(365, dias))

        for _ in range(100):
            clave = generar_clave()
            clave_ref = db.collection("suscriptores_vip").document(clave)
            if not clave_ref.get(transaction=tx).exists:
                break
        else:
            return None, "No se pudo generar clave única", None, None

        vence = (ahora() + timedelta(days=dias)).strftime("%Y-%m-%d")
        tx.set(db.collection("suscriptores_vip").document(clave), {
            "activo": True, "vence": vence, "creado": ahora().strftime("%Y-%m-%d %H:%M:%S"),
            "email": p.get("email") or "sin-email", "tipo": f"VIP-{dias}DIAS",
            "origen": p.get("metodo", "manual"), "plan_id": p.get("plan_id", ""),
        })
        tx.update(ref, {
            "estado": "APROBADO", "clave": clave, "clave_vence": vence,
            "aprobado_en": firestore.SERVER_TIMESTAMP, "aprobado_por": por,
        })
        return clave, None, p, vence

    try:
        clave, err, p, vence = _tx(db.transaction())
    except Exception:
        log.exception("Error aprobando pago %s", pago_id)
        return None, "Error interno al aprobar el pago, reintenta"
    if err:
        return None, err
    try:
        notify_telegram(
            f"✅ <b>PAGO APROBADO</b> ({h(por)})\nRef: {h(p.get('referencia'))}\n"
            f"Método: {h(p.get('metodo'))}\nPlan: {h(p.get('plan_nombre') or 'N/D')}\n"
            f"Clave: <code>{h(clave)}</code>"
        )
    except Exception as ex:
        log.warning(f"⚠️ notify_telegram falló tras aprobar: {_censurar(ex)}")
    if p.get("telefono"):
        try:
            notify_whatsapp(
                p["telefono"],
                f"✅ KromoScore: tu pago fue aprobado. Tu clave VIP es {clave}. "
                f"Válida hasta {vence}. Ingresa en {config().get('url_web')}",
            )
        except Exception as ex:
            log.warning(f"⚠️ notify_whatsapp falló tras aprobar: {_censurar(ex)}")
    return clave, None


def rechazar_pago(db, pago_id, motivo="No verificado", por="admin"):
    if not isinstance(pago_id, str) or not pago_id or "/" in pago_id:
        return "ID inválido"
    motivo = str(motivo or "No verificado")[:120]
    ref = db.collection("pagos_pendientes").document(pago_id)

    @firestore.transactional
    def _tx(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return "Pago inexistente", None
        p = snap.to_dict() or {}
        if p.get("estado") != "PENDIENTE":
            return f"El pago ya está {p.get('estado')}", None
        tx.update(ref, {
            "estado": "RECHAZADO", "motivo": motivo,
            "rechazado_en": firestore.SERVER_TIMESTAMP, "rechazado_por": por,
        })
        return None, p

    try:
        err, p = _tx(db.transaction())
    except Exception:
        log.exception("Error rechazando pago %s", pago_id)
        return "Error interno al rechazar el pago, reintenta"
    if err:
        return err
    try:
        notify_telegram(f"❌ <b>PAGO RECHAZADO</b> ({h(por)})\nRef: {h(p.get('referencia'))}\nMotivo: {h(motivo)}")
    except Exception as ex:
        log.warning(f"⚠️ notify_telegram falló tras rechazar: {_censurar(ex)}")
    if p.get("telefono"):
        try:
            notify_whatsapp(
                p["telefono"],
                f"❌ KromoScore: tu pago ref {p.get('referencia')} fue rechazado: "
                f"{motivo}. Escríbenos para revisarlo.",
            )
        except Exception as ex:
            log.warning(f"⚠️ notify_whatsapp falló tras rechazar: {_censurar(ex)}")
    return None
