"""KromoScore · api/comun.py — utilidades compartidas (NO es un endpoint). · v4.1
============================================================================
Fusión definitiva de v2.5 + v2.6 + v2.7 + v3.0 + v4.0 + v4.1 estricto.
Sin recortes, sin degradaciones.

Cambios v3.0 → v4.0:
  1.  FIX seguro_igual(): si alguno es None, retorna False.
  2.  FIX exceso_limite(): valida db=None y sanitiza `nombre` (evita `/` en doc_id).
  3.  FIX verificar_tx_bep20(): valida raw_data no-None; rechaza si falta blockNumber.
  4.  FIX parsear_fecha(): datetime naive → UTC → VZLA; soporta YYYY/MM/DD.
  5.  FIX nueva_clave(): usa transacción Firestore (evita race condition).
  6.  ADD h_atributo(): escapa valores de atributos HTML.
  7.  ADD config_o_default(): config() con fallback a dict vacío.
  8.  ADD limpiar_sesiones_vip_viejas(): purga sesiones con last_seen > 7 días.
  9.  ADD __all__ y __version__.
 10.  config_publica() usa config_o_default() (no crashea si falta config).
 11.  MAX_USDT_RAZONABLE configurable vía pagos_config.json.
 12.  _rpc() reduce sleep entre RPCs a 0.15s.
 13.  Documentación explícita de ip_hash, h() vs h_atributo, _raw en config_publica.

Cambios v4.0 → v4.1 (MODO ESTRICTO LEGAL):
 14.  ADD TERMINOS_VERSION_ACTUAL, TERMINOS_VERSIONES_VALIDAS, TERMINOS_ESTRICTO.
 15.  ADD _hash_terminos(), registrar_aceptacion_legal(), _validar_evidencia_legal().
 16.  aprobar_pago() en MODO ESTRICTO: rechaza si terminos_version != actual.
       Exige evidencia legal (acepto_terminos=True, hash válido, acepto_en).
       Copia evidencia legal a suscriptores_vip (trazabilidad permanente).
       Sella versión/hash en pagos_pendientes al aprobar.
 17.  ADD aprobar_pago_manual_override(): para casos excepcionales con motivo
       obligatorio (mín 10 chars). Registra override en Firestore + Telegram.
============================================================================
"""
import hashlib
import hmac
import html
import json
import logging
import math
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

__version__ = "4.1"
__all__ = [
    "VZLA", "USDT_BEP20", "TRANSFER_TOPIC", "BSC_RPCS",
    "TX_RE", "ADDR_RE", "CLAVE_VIP_RE", "SESSION_ID_RE",
    "MAX_USDT_RAZONABLE", "SESION_VIP_TTL_SEG",
    "TERMINOS_VERSION_ACTUAL", "TERMINOS_VERSIONES_VALIDAS", "TERMINOS_ESTRICTO",
    "get_db", "config", "config_o_default", "config_publica",
    "plan_por_id", "ahora", "h", "h_atributo", "limpiar",
    "parsear_fecha", "ip_hash", "seguro_igual", "seguro_igual_env",
    "verificar_sesion_vip_activa", "limpiar_sesiones_vip_viejas",
    "exceso_limite", "generar_clave", "nueva_clave",
    "notify_telegram", "notify_whatsapp",
    "tg_answer", "tg_edit", "tg_send",
    "verificar_tx_bep20", "buscar_pago_por_referencia",
    "contacto_coincide", "aprobar_pago", "aprobar_pago_manual_override",
    "rechazar_pago",
    "registrar_aceptacion_legal",
]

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
# Nota: si los 3 RPCs públicos fallan simultáneamente, añadir un RPC propio
# (ej. QuickNode, Alchemy) a esta lista para garantizar uptime.

TX_RE = re.compile(r"^0x[0-9a-f]{64}$")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
CLAVE_VIP_RE = re.compile(r"^KROMO-[A-Z0-9]{8,16}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")
MAX_USDT_RAZONABLE = 100000.0  # Overridable vía pagos_config.json
SESION_VIP_TTL_SEG = 300

# ============================================================================
# TÉRMINOS LEGALES (para trazabilidad de aceptación)
# ============================================================================
# IMPORTANTE: cambiar TERMINOS_VERSION_ACTUAL cuando actualices el texto
# legal en el frontend (modales de Términos, Privacidad, Cookies, Juego
# Responsable, Aviso Legal). El hash se calcula del texto completo.
TERMINOS_VERSION_ACTUAL = "1.0"

# Lista de versiones aceptadas como válidas (para modo flexible, no usado
# en modo estricto). Se preserva por compatibilidad y trazabilidad histórica.
TERMINOS_VERSIONES_VALIDAS = {"1.0"}

# MODO ESTRICTO (Opción A):
#   True  -> aprobar_pago() RECHAZA pagos cuya terminos_version no coincida
#            exactamente con TERMINOS_VERSION_ACTUAL.
#   False -> aprobar_pago() ACEPTA cualquier versión válida, loguea warning
#            si es antigua (modo flexible).
TERMINOS_ESTRICTO = True

_db = None
_cfg = None
_cfg_ts = 0.0
_CFG_TTL = 300.0


# ============================================================================
# CENSURA DE SECRETOS
# ============================================================================
def _censurar(texto, secretos_extra=None):
    """Reemplaza secretos conocidos en texto por '***' antes de loguear."""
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


# ============================================================================
# FIRESTORE
# ============================================================================
def get_db():
    """Inicializa Firestore una sola vez desde FIREBASE_CREDENTIALS_JSON."""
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


# ============================================================================
# CONFIGURACIÓN
# ============================================================================
def config():
    """Carga pagos_config.json (env → 4 rutas), con TTL 300s."""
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


def config_o_default():
    """
    config() con fallback a dict vacío. Útil para endpoints que degradan
    gracefully si falta config (evita crash 500).
    """
    try:
        return config()
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as ex:
        log.warning("config() falló, usando dict vacío: %s", _censurar(ex))
        return {}


def config_publica():
    """
    Subconjunto de config segura para exponer al frontend.

    Notas de seguridad:
      - `pago_movil_cedula_raw` y `pago_movil_telefono_raw` son públicos
        POR DISEÑO (datos de contacto de la empresa para recibir pagos).
      - `binance_email` solo se expone si `binance_email_activo=True`.
      - `binance_id` se expone siempre (es público para pagos Binance Pay).
    """
    c = config_o_default()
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
    """Busca un plan por id en config(). Retorna dict o None."""
    for p in config_o_default().get("planes", []):
        if str(p.get("id", "")) == str(plan_id):
            return p
    return None


# ============================================================================
# TIEMPO Y FECHAS
# ============================================================================
def ahora():
    """Fecha/hora actual en VZLA (UTC-4). Se llama frecuentemente; no cachear."""
    return datetime.now(VZLA)


def parsear_fecha(valor):
    """
    Convierte varios formatos a `date`:
      - datetime con tz → astimezone VZLA → date
      - datetime naive → se asume UTC → VZLA → date
      - date → tal cual
      - Firestore Timestamp → to_datetime → VZLA → date
      - str 'YYYY-MM-DD' o 'YYYY/MM/DD' → date
    Retorna None si no se puede parsear.
    """
    if isinstance(valor, datetime):
        if valor.tzinfo:
            return valor.astimezone(VZLA).date()
        return valor.replace(tzinfo=timezone.utc).astimezone(VZLA).date()
    if isinstance(valor, date):
        return valor
    if hasattr(valor, "to_datetime"):
        try:
            return valor.to_datetime().astimezone(VZLA).date()
        except Exception:
            pass
    s = str(valor or "").strip()
    if not s:
        return None
    head = s[:10].replace("/", "-")
    try:
        a, m, d = head.split("-")
        return date(int(a), int(m), int(d))
    except (ValueError, TypeError):
        return None


# ============================================================================
# HTML ESCAPE
# ============================================================================
def h(valor):
    """
    Escapa para CONTENIDO HTML (texto visible). NO usar para atributos HTML
    (href="...", value="...", etc.) — para eso usar h_atributo().
    """
    return html.escape(str(valor if valor is not None else ""), quote=False)


def h_atributo(valor):
    """Escapa para ATRIBUTOS HTML (quote=True, escapa comillas)."""
    return html.escape(str(valor if valor is not None else ""), quote=True)


# ============================================================================
# LIMPIEZA DE DATOS
# ============================================================================
def limpiar(valor):
    """Convierte recursivamente a tipos JSON-serializables."""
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


# ============================================================================
# HASH DE IP
# ============================================================================
def ip_hash(headers):
    """
    Hash SHA-256 truncado de la IP del cliente.

    ADVERTENCIA: usa `x-forwarded-for` y `x-real-ip` sin verificar la IP del
    proxy. En Vercel/Cloudflare estos headers son confiables (el proxy los
    sobrescribe). Si despliegas en infraestructura propia sin proxy confiable,
    un atacante puede spoofear estos headers y evadir rate limits.
    """
    try:
        if not headers or not hasattr(headers, "get"):
            return hashlib.sha256(b"desconocida").hexdigest()[:32]
        ip = headers.get("x-forwarded-for", "") or headers.get("x-real-ip", "") or "desconocida"
        ip_limpia = str(ip).split(",")[0].strip()[:64] or "desconocida"
        return hashlib.sha256(ip_limpia.encode("utf-8")).hexdigest()[:32]
    except Exception:
        return hashlib.sha256(b"desconocida").hexdigest()[:32]


# ============================================================================
# COMPARACIÓN SEGURA
# ============================================================================
def seguro_igual(a, b):
    """
    Comparación timing-safe. FIX v4.0: si alguno es None, retorna False
    (antes str(None)="None" podía coincidir con "None").
    """
    if a is None or b is None:
        return False
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def seguro_igual_env(nombre_var, valor):
    """Compara `valor` contra la variable de entorno `nombre_var` (timing-safe)."""
    if not nombre_var:
        return False
    esperado = (os.environ.get(str(nombre_var), "") or "").strip()
    prov = str(valor or "").strip()
    if not esperado or not prov:
        return False
    return hmac.compare_digest(esperado.encode("utf-8"), prov.encode("utf-8"))


# ============================================================================
# TÉRMINOS LEGALES — helpers
# ============================================================================
def _hash_terminos(texto):
    """SHA-256 del texto legal completo (hex lowercase, 64 chars)."""
    if texto is None:
        texto = ""
    return hashlib.sha256(str(texto).encode("utf-8")).hexdigest()


def registrar_aceptacion_legal(
    acepto_terminos,
    terminos_texto,
    ip_hash_valor="",
    user_agent="",
):
    """
    Construye el bloque de evidencia legal para incluir en un pago pendiente.

    Uso típico en POST /api/pago (al CREAR el pago, no al aprobarlo):
        evidencia = registrar_aceptacion_legal(
            acepto_terminos=body.get("acepto_terminos"),
            terminos_texto=TEXTO_TERMINOS_COMPLETO,
            ip_hash_valor=ip_hash(headers),
            user_agent=headers.get("user-agent", ""),
        )
        pago_doc = {..., **evidencia}

    IMPORTANTE: `acepto_terminos` debe ser bool real (True/False). Si viene
    como string "true"/"false", convertirlo ANTES de llamar (ej.
    `str(v).strip().lower() == "true"`), porque `bool("false")` es True en Python.

    Retorna dict con:
      - acepto_terminos: bool
      - terminos_version: str
      - terminos_hash: str (64 hex)
      - acepto_en: str ISO 8601 (VZLA)
      - acepto_ip_hash: str (32 hex, SHA-256 truncado)
      - acepto_user_agent: str (máx 200 chars)
    """
    acepto = bool(acepto_terminos)
    hash_val = _hash_terminos(terminos_texto)
    return {
        "acepto_terminos": acepto,
        "terminos_version": TERMINOS_VERSION_ACTUAL,
        "terminos_hash": hash_val,
        "acepto_en": ahora().isoformat(timespec="seconds"),
        "acepto_ip_hash": str(ip_hash_valor or "")[:32],
        "acepto_user_agent": str(user_agent or "")[:200],
    }


def _validar_evidencia_legal(pago):
    """
    Valida que un pago tenga evidencia legal completa y coherente.
    Retorna (ok: bool, motivo: str).

    Reglas:
      - acepto_terminos debe ser True (bool real, no string)
      - terminos_version no vacío
      - terminos_hash: 64 hex chars (SHA-256)
      - acepto_en: string no vacío
    """
    if not isinstance(pago, dict):
        return False, "Pago inválido"
    if pago.get("acepto_terminos") is not True:
        return False, "Pago sin aceptación de términos legales"
    version = str(pago.get("terminos_version") or "").strip()
    if not version:
        return False, "Pago sin versión de términos"
    hash_val = str(pago.get("terminos_hash") or "").strip()
    if not re.match(r"^[0-9a-f]{64}$", hash_val):
        return False, "Pago con hash de términos inválido"
    if not str(pago.get("acepto_en") or "").strip():
        return False, "Pago sin timestamp de aceptación"
    return True, ""


# ============================================================================
# SESIÓN VIP
# ============================================================================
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
        # Nota: si last_seen está en el futuro (manipulado), (time.time() - last_seen)
        # sería negativo < ttl_val → se acepta. Es aceptable porque requeriría
        # acceso a Firestore (ya comprometido). Documentado por transparencia.
        if (time.time() - last_seen) > ttl_val:
            log.debug("Sesión VIP expirada %s/%s", c_up[:6], s_id[:6])
            return False, "Sesión expirada"
        return True, ""
    except Exception as ex:
        log.warning("verificar_sesion_vip_activa falló: %s", _censurar(ex))
        return False, "Error verificando sesión"


def limpiar_sesiones_vip_viejas(db, dias_antiguedad=7):
    """
    Elimina sesiones VIP con last_seen > `dias_antiguedad` días.
    Llamar desde un cron endpoint (ej. /api/cron/cleanup) periódicamente.
    Retorna número de sesiones eliminadas.
    """
    if db is None:
        return 0
    try:
        dias = max(1, int(dias_antiguedad))
    except (TypeError, ValueError):
        dias = 7
    corte = time.time() - (dias * 86400)
    eliminadas = 0
    try:
        for sub_doc in db.collection("suscriptores_vip").stream():
            clave = sub_doc.id
            for ses_doc in (
                db.collection("suscriptores_vip")
                .document(clave)
                .collection("sesiones")
                .stream()
            ):
                sd = ses_doc.to_dict() or {}
                last_seen = float(sd.get("last_seen", 0) or 0)
                if last_seen < corte:
                    ses_doc.reference.delete()
                    eliminadas += 1
    except Exception as ex:
        log.warning("limpiar_sesiones_vip_viejas falló: %s", _censurar(ex))
    if eliminadas:
        log.info("Sesiones VIP viejas eliminadas: %d", eliminadas)
    return eliminadas


# ============================================================================
# RATE LIMIT
# ============================================================================
def exceso_limite(db, nombre, ident, maximo, ventana_seg):
    """
    Retorna True si `ident` excedió `maximo` solicitudes en `ventana_seg`.
    Fail-open: si Firestore falla, se permite la solicitud (prioriza disponibilidad).
    """
    if db is None:
        return False
    try:
        max_val = max(1, int(maximo or 1))
    except (TypeError, ValueError):
        max_val = 1
    try:
        win_val = max(1, float(ventana_seg or 1))
    except (TypeError, ValueError):
        win_val = 1.0

    nombre_clean = re.sub(r"[^a-zA-Z0-9_\-]", "", str(nombre or "rl"))[:32] or "rl"
    ident_val = str(ident or "desconocida")[:64]
    ref = db.collection("rate_limit").document(f"{nombre_clean}_{ident_val}")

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


# ============================================================================
# GENERACIÓN DE CLAVES VIP
# ============================================================================
def generar_clave():
    """Genera 'KROMO-' + 10 chars [A-Z0-9]. Entropía: 36^10 ≈ 3.6e15 combinaciones."""
    chars = string.ascii_uppercase + string.digits
    return "KROMO-" + "".join(secrets.choice(chars) for _ in range(10))


def nueva_clave(db, dias, email="sin-email", origen="manual"):
    """
    Genera y persiste una clave VIP nueva. FIX v4.0: usa transacción para
    evitar race condition si dos procesos generan la misma clave simultáneamente.
    """
    try:
        dias_int = int(dias)
    except (TypeError, ValueError):
        dias_int = int(config_o_default().get("dias_vip", 30))
    dias_int = max(1, min(365, dias_int))

    @firestore.transactional
    def _tx(tx):
        for _ in range(100):
            clave = generar_clave()
            clave_ref = db.collection("suscriptores_vip").document(clave)
            if not clave_ref.get(transaction=tx).exists:
                vence = ahora() + timedelta(days=dias_int)
                tx.set(clave_ref, {
                    "activo": True,
                    "vence": vence.strftime("%Y-%m-%d"),
                    "creado": ahora().strftime("%Y-%m-%d %H:%M:%S"),
                    "email": email or "sin-email",
                    "tipo": f"VIP-{dias_int}DIAS",
                    "origen": origen,
                })
                return clave, vence.strftime("%Y-%m-%d")
        raise RuntimeError("No se pudo generar una clave única tras 100 intentos")

    return _tx(db.transaction())


# ============================================================================
# TELEGRAM
# ============================================================================
def _tg(metodo, payload):
    """Llama a la API de Telegram. Retorna True si 200 OK."""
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
    """Envía notificación HTML al admin. Limita a 4000 chars (límite TG: 4096)."""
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


# ============================================================================
# WHATSAPP
# ============================================================================
def notify_whatsapp(numero, texto):
    """Envía mensaje de texto por WhatsApp Cloud API. Sanitiza `numero` a dígitos."""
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


# ============================================================================
# RPC BSC (lectura on-chain)
# ============================================================================
def _rpc(metodo, params):
    """Llama a BSC RPC con fallback a 3 endpoints."""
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
            # FIX v4.0: sleep reducido 0.3 -> 0.15s
            time.sleep(0.15)
    raise RuntimeError(f"RPC BSC no disponible: {_censurar(ultimo)}")


# ============================================================================
# VERIFICACIÓN TX BEP20 (USDT)
# ============================================================================
def _max_usdt_razonable():
    """Lee MAX_USDT_RAZONABLE de config si existe, si no el hardcoded."""
    try:
        v = float(config_o_default().get("max_usdt_razonable", MAX_USDT_RAZONABLE))
        return v if math.isfinite(v) and v > 0 else MAX_USDT_RAZONABLE
    except (TypeError, ValueError):
        return MAX_USDT_RAZONABLE


def verificar_tx_bep20(txid, direccion, minimo_usdt):
    """
    Verifica una transacción BEP20 USDT on-chain.
    Retorna (ok, mensaje, emisor_addr).
    """
    txid = (txid or "").strip().lower()
    if not TX_RE.match(txid):
        return False, "TXID con formato inválido", None
    if not direccion or not ADDR_RE.match(str(direccion)):
        return False, "Dirección BEP20 no configurada", None
    try:
        minimo_val = float(minimo_usdt)
    except (TypeError, ValueError):
        return False, "Monto mínimo inválido", None
    if not math.isfinite(minimo_val) or minimo_val <= 0:
        return False, "Monto mínimo debe ser mayor a 0", None
    max_razonable = _max_usdt_razonable()
    if minimo_val > max_razonable:
        return False, "Monto mínimo fuera de rango razonable", None

    try:
        rec = _rpc("eth_getTransactionReceipt", [txid])
        if not rec:
            return False, "TXID no encontrado (¿aún sin confirmar?)", None
        if rec.get("status") != "0x1":
            return False, "La transacción falló en la red", None
        # FIX v4.0: si falta blockNumber, rechazar (antes asumía válido)
        block_hex = rec.get("blockNumber")
        if not block_hex:
            return False, "Recibo sin blockNumber (tx aún minando?)", None
        actual = int(_rpc("eth_blockNumber", []), 16)
        if actual - int(block_hex, 16) < 3:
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
            # FIX v4.0: validar raw_data no-None
            raw_data = lg.get("data")
            if not isinstance(raw_data, str):
                continue
            if raw_data == "0x" or raw_data == "":
                monto = 0.0
            else:
                try:
                    monto = int(raw_data, 16) / 10 ** 18
                except (ValueError, TypeError):
                    continue
            emisor = "0x" + topics[1][-40:]
            if monto > max_razonable:
                return False, f"Monto inusualmente alto: {monto:.2f} USDT", emisor
            if monto >= minimo_val - 1e-9:
                return True, f"{monto:.2f} USDT recibidos on-chain", emisor
            return False, f"Monto insuficiente: {monto:.2f} USDT", emisor
    return False, "La transacción no envía USDT a tu dirección", None


# ============================================================================
# BÚSQUEDA DE PAGOS
# ============================================================================
def buscar_pago_por_referencia(db, referencia):
    """Busca un pago por referencia normalizada. Retorna dict con `id` o None."""
    if referencia is None or db is None:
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
    """
    Verifica si `texto` (email o teléfono) coincide con el contacto del pago.
    - Match exacto por email (case-insensitive)
    - Match por últimos 8 dígitos del teléfono (si ambos tienen ≥7 dígitos)
    """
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


# ============================================================================
# APROBACIÓN / RECHAZO DE PAGOS
# ============================================================================
def aprobar_pago(db, pago_id, por="admin"):
    """
    Aprueba un pago PENDIENTE en MODO ESTRICTO:
      1. Valida evidencia legal completa (acepto_terminos=True, hash válido, etc.)
      2. Valida que terminos_version == TERMINOS_VERSION_ACTUAL
         (si no coincide, RECHAZA)
      3. Genera clave VIP única (transaccional)
      4. Copia evidencia legal a suscriptores_vip (trazabilidad permanente)
      5. Actualiza pago + sella versión/hash usados
      6. Notifica Telegram + WhatsApp

    Para aprobar pagos con versión antigua, usar aprobar_pago_manual_override().

    Retorna (clave, error). Si error, clave=None.
    """
    if not isinstance(pago_id, str) or not pago_id or "/" in pago_id:
        return None, "ID inválido"
    ref = db.collection("pagos_pendientes").document(pago_id)

    @firestore.transactional
    def _tx(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return None, "Pago inexistente", None, None, ""
        p = snap.to_dict() or {}
        if p.get("estado") != "PENDIENTE":
            return None, f"El pago ya está {p.get('estado')}", None, None, ""

        # 1. Validación de evidencia legal (estructura)
        ok_legal, motivo_legal = _validar_evidencia_legal(p)
        if not ok_legal:
            return None, motivo_legal, None, None, ""

        # 2. MODO ESTRICTO: versión de términos debe coincidir con la actual
        version_pago = str(p.get("terminos_version") or "").strip()
        if TERMINOS_ESTRICTO and version_pago != TERMINOS_VERSION_ACTUAL:
            log.warning(
                "RECHAZO por versión de términos: pago='%s' actual='%s' (pago_id=%s)",
                version_pago, TERMINOS_VERSION_ACTUAL, pago_id,
            )
            return (
                None,
                f"Términos versión '{version_pago}' != actual "
                f"'{TERMINOS_VERSION_ACTUAL}'. Usa aprobar_pago_manual_override() "
                f"si decides aprobarlo tras revisión.",
                None, None, "",
            )

        try:
            dias = int(p.get("dias") or config_o_default().get("dias_vip", 30))
        except (TypeError, ValueError):
            dias = 30
        dias = max(1, min(365, dias))

        for _ in range(100):
            clave = generar_clave()
            clave_ref = db.collection("suscriptores_vip").document(clave)
            if not clave_ref.get(transaction=tx).exists:
                break
        else:
            return None, "No se pudo generar clave única", None, None, ""

        vence = (ahora() + timedelta(days=dias)).strftime("%Y-%m-%d")

        # 3. Copiar evidencia legal a suscriptores_vip (trazabilidad permanente)
        tx.set(db.collection("suscriptores_vip").document(clave), {
            "activo": True,
            "vence": vence,
            "creado": ahora().strftime("%Y-%m-%d %H:%M:%S"),
            "email": p.get("email") or "sin-email",
            "tipo": f"VIP-{dias}DIAS",
            "origen": p.get("metodo", "manual"),
            "plan_id": p.get("plan_id", ""),
            "acepto_terminos": p.get("acepto_terminos", False),
            "terminos_version": p.get("terminos_version", ""),
            "terminos_hash": p.get("terminos_hash", ""),
            "acepto_en": p.get("acepto_en", ""),
            "acepto_ip_hash": p.get("acepto_ip_hash", ""),
        })
        tx.update(ref, {
            "estado": "APROBADO",
            "clave": clave,
            "clave_vence": vence,
            "aprobado_en": firestore.SERVER_TIMESTAMP,
            "aprobado_por": por,
            "aprobado_con_terminos_version": version_pago,
            "aprobado_con_terminos_hash": p.get("terminos_hash", ""),
        })
        return clave, None, p, vence, version_pago

    try:
        clave, err, p, vence, version_usada = _tx(db.transaction())
    except Exception:
        log.exception("Error aprobando pago %s", pago_id)
        return None, "Error interno al aprobar el pago, reintenta"
    if err:
        return None, err
    try:
        notify_telegram(
            f"✅ <b>PAGO APROBADO</b> ({h(por)})\n"
            f"Ref: {h(p.get('referencia'))}\n"
            f"Método: {h(p.get('metodo'))}\n"
            f"Plan: {h(p.get('plan_nombre') or 'N/D')}\n"
            f"Clave: <code>{h(clave)}</code>\n"
            f"Términos: v{h(version_usada)}"
        )
    except Exception as ex:
        log.warning(f"⚠️ notify_telegram falló tras aprobar: {_censurar(ex)}")
    if p.get("telefono"):
        try:
            notify_whatsapp(
                p["telefono"],
                f"✅ KromoScore: tu pago fue aprobado. Tu clave VIP es {clave}. "
                f"Válida hasta {vence}. Ingresa en "
                f"{config_o_default().get('url_web') or 'kromoscore.vercel.app'}",
            )
        except Exception as ex:
            log.warning(f"⚠️ notify_whatsapp falló tras aprobar: {_censurar(ex)}")
    return clave, None


def aprobar_pago_manual_override(db, pago_id, por="admin", override_motivo=""):
    """
    Aprobación MANUAL con override de términos legales.

    Uso: cuando un pago tiene terminos_version distinta a TERMINOS_VERSION_ACTUAL
    y el admin decide aprobarlo tras revisión manual (ej. usuario aceptó v1.0
    y estamos en v2.0, pero el cambio de términos no es material).

    REQUIERE:
      - override_motivo: string NO VACÍO (mínimo 10 chars). Se registra en
        Firestore para trazabilidad legal.
      - El pago debe tener evidencia legal completa (acepto_terminos=True,
        hash válido, acepto_en).

    DIFERENCIAS con aprobar_pago():
      - NO rechaza por versión de términos distinta
      - Registra `override_motivo` + `override_por` + `override_en` en el pago
      - Registra `aprobado_con_override` en suscriptores_vip
      - Notifica a Telegram con etiqueta [OVERRIDE] para visibilidad

    Retorna (clave, error). Si error, clave=None.
    """
    if not isinstance(pago_id, str) or not pago_id or "/" in pago_id:
        return None, "ID inválido"
    motivo = str(override_motivo or "").strip()
    if len(motivo) < 10:
        return None, "override_motivo requerido (mín 10 caracteres)"
    ref = db.collection("pagos_pendientes").document(pago_id)

    @firestore.transactional
    def _tx(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return None, "Pago inexistente", None, None, ""
        p = snap.to_dict() or {}
        if p.get("estado") != "PENDIENTE":
            return None, f"El pago ya está {p.get('estado')}", None, None, ""

        # Evidencia legal SÍ obligatoria (no se puede overridar)
        ok_legal, motivo_legal = _validar_evidencia_legal(p)
        if not ok_legal:
            return None, motivo_legal, None, None, ""

        version_pago = str(p.get("terminos_version") or "").strip()

        try:
            dias = int(p.get("dias") or config_o_default().get("dias_vip", 30))
        except (TypeError, ValueError):
            dias = 30
        dias = max(1, min(365, dias))

        for _ in range(100):
            clave = generar_clave()
            clave_ref = db.collection("suscriptores_vip").document(clave)
            if not clave_ref.get(transaction=tx).exists:
                break
        else:
            return None, "No se pudo generar clave única", None, None, ""

        vence = (ahora() + timedelta(days=dias)).strftime("%Y-%m-%d")

        tx.set(db.collection("suscriptores_vip").document(clave), {
            "activo": True,
            "vence": vence,
            "creado": ahora().strftime("%Y-%m-%d %H:%M:%S"),
            "email": p.get("email") or "sin-email",
            "tipo": f"VIP-{dias}DIAS",
            "origen": p.get("metodo", "manual"),
            "plan_id": p.get("plan_id", ""),
            "acepto_terminos": p.get("acepto_terminos", False),
            "terminos_version": p.get("terminos_version", ""),
            "terminos_hash": p.get("terminos_hash", ""),
            "acepto_en": p.get("acepto_en", ""),
            "acepto_ip_hash": p.get("acepto_ip_hash", ""),
            "aprobado_con_override": True,
            "override_motivo": motivo,
        })
        tx.update(ref, {
            "estado": "APROBADO",
            "clave": clave,
            "clave_vence": vence,
            "aprobado_en": firestore.SERVER_TIMESTAMP,
            "aprobado_por": por,
            "aprobado_con_terminos_version": version_pago,
            "aprobado_con_terminos_hash": p.get("terminos_hash", ""),
            "override_terminos": True,
            "override_motivo": motivo,
        })
        return clave, None, p, vence, version_pago

    try:
        clave, err, p, vence, version_usada = _tx(db.transaction())
    except Exception:
        log.exception("Error en override aprobando pago %s", pago_id)
        return None, "Error interno al aprobar el pago, reintenta"
    if err:
        return None, err
    try:
        notify_telegram(
            f"⚠️ <b>PAGO APROBADO [OVERRIDE]</b> ({h(por)})\n"
            f"Ref: {h(p.get('referencia'))}\n"
            f"Método: {h(p.get('metodo'))}\n"
            f"Plan: {h(p.get('plan_nombre') or 'N/D')}\n"
            f"Clave: <code>{h(clave)}</code>\n"
            f"Términos aceptados: v{h(version_usada)} "
            f"(actual v{h(TERMINOS_VERSION_ACTUAL)})\n"
            f"Motivo override: <i>{h(motivo)}</i>"
        )
    except Exception as ex:
        log.warning(f"⚠️ notify_telegram falló tras override: {_censurar(ex)}")
    if p.get("telefono"):
        try:
            notify_whatsapp(
                p["telefono"],
                f"✅ KromoScore: tu pago fue aprobado. Tu clave VIP es {clave}. "
                f"Válida hasta {vence}. Ingresa en "
                f"{config_o_default().get('url_web') or 'kromoscore.vercel.app'}",
            )
        except Exception as ex:
            log.warning(f"⚠️ notify_whatsapp falló tras override: {_censurar(ex)}")
    return clave, None


def rechazar_pago(db, pago_id, motivo="No verificado", por="admin"):
    """
    Rechaza un pago PENDIENTE, notifica por Telegram y WhatsApp.
    Retorna None si OK, o string con error.
    """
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
