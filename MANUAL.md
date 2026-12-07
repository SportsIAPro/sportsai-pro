# KromoScore · Manual de despliegue (de cero a producción)

Web: https://kromoscore.vercel.app · Bot: @KromoScoreBot · Canal: @KromoScoreOficial · Repo: sportsai-pro

Este paquete es **completo**: cada archivo ya está listo. Solo copias, pegas y configuras los secretos.

## 1. Qué contiene el paquete
```
.github/workflows/   daily.yml  live.yml  autoaprendizaje.yml  canal.yml
api/                 comun.py vip.py pago.py admin.py telegram.py whatsapp.py partidos.py partido.py sitemap.py
backend/             main.py prompts.py generar_clave.py autoaprendizaje.py publicar_canal.py requirements.txt
index.html  admin.html  robots.txt  vercel.json  requirements.txt  pagos_config.json  firestore.rules
```
- `comun.py` es una ayuda interna (no es un endpoint).
- `firestore.rules` NO va al repo: se pega en Firebase (paso 4).

## 2. Qué NO se usa
Firebase Authentication, Cloud Functions y Storage **no se usan**. Solo **Firestore**. Las funciones corren en Vercel; el panel admin se protege con `ADMIN_KEY`.
Tu web ya **no lee Firestore desde el navegador** (lee `/api/partidos`), por eso no hace falta poner credenciales de Firebase dentro del HTML y las reglas quedan 100 % cerradas.

## 3. Subir los archivos
1. Descomprime `kromoscore-completo.zip`.
2. En tu repo `sportsai-pro` de GitHub: reemplaza todo por el contenido de la carpeta (respeta las carpetas). Opciones: GitHub Desktop (recomendado) o *Add file → Upload files* arrastrando todo, incluida la carpeta oculta `.github`.
3. Confirma que en GitHub existen `.github/workflows/daily.yml` y `api/comun.py`.
4. Vercel redespliega solo al recibir el cambio.
5. **Cambia tus datos si hace falta** en `pagos_config.json` (banco, cédula, teléfono, Binance, dirección BEP20, monto, días).

## 4. Firebase (Firestore)
1. Console → tu proyecto `sportsai-pro-82698` → **Firestore Database** (créala si no existe, modo producción).
2. Pestaña **Reglas** → pega el contenido de `firestore.rules` → **Publicar**.
3. **Cuenta de servicio**: Configuración del proyecto → Cuentas de servicio → *Generar nueva clave privada* → se descarga un `.json`. Su contenido COMPLETO es el secreto `FIREBASE_CREDENTIALS_JSON`. No lo subas al repo ni lo pegues en chats.
4. (Opcional) Firestore → TTL: colecciones `rate_limit` y `wa_procesados` para limpieza automática.

## 5. Secretos y variables
**GitHub** (repo → Settings → Secrets and variables → Actions → New repository secret):

| Nombre | Valor |
|---|---|
| FIREBASE_CREDENTIALS_JSON | contenido completo del .json de la cuenta de servicio |
| GEMINI_API_KEY | AI Studio → Get API key |
| TELEGRAM_BOT_TOKEN | @BotFather → /mybots → KromoScoreBot → API Token |
| TELEGRAM_CHANNEL_ID | `@KromoScoreOficial` |

**Vercel** (proyecto → Settings → Environment Variables, entorno Production; luego **Redeploy**):

| Nombre | Valor |
|---|---|
| FIREBASE_CREDENTIALS_JSON | el mismo JSON |
| ADMIN_KEY | genera una: `python3 -c "import secrets;print(secrets.token_urlsafe(32))"` |
| TELEGRAM_BOT_TOKEN | el mismo token |
| TELEGRAM_ADMIN_CHAT_ID | tu ID numérico (escribe a @userinfobot) |
| TELEGRAM_WEBHOOK_SECRET | texto aleatorio de 32+ caracteres (letras, números, _ o -) |
| ALLOWED_ORIGINS | `https://kromoscore.vercel.app` |
| WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID | Meta for Developers → WhatsApp → API Setup |
| WHATSAPP_ADMIN_NUMBER | tu número, formato `584241283942` |
| WHATSAPP_VERIFY_TOKEN | texto que tú inventas (lo repites en Meta) |
| WHATSAPP_APP_SECRET | Meta → tu app → Configuración → Básica → Clave secreta |
| AUTO_APPROVE_CHAIN | déjala sin crear (ver sección 9) |
| MODELO_IA (opcional) | si `gemini-3.5-flash-lite` no existe en tu cuenta, pon aquí un modelo válido |

WhatsApp es opcional: sin esas variables todo funciona, solo no hay avisos por WhatsApp.

## 6. Primer arranque
1. GitHub → Actions → **Analizador Deportivo Diario** → Run workflow. Espera a que termine (hasta 45 min) y revisa el log: debes ver "Conectado a Firebase", "IA OK" y "Snapshots escritos".
2. Abre https://kromoscore.vercel.app: deben verse los partidos.
3. Los demás workflows (`live`, `autoaprendizaje`, `canal`) corren solos por horario.

## 7. Webhooks
**Telegram** (cambia TOKEN y SECRETO por los tuyos; el SECRETO es TELEGRAM_WEBHOOK_SECRET):
```
curl "https://api.telegram.org/botTOKEN/setWebhook" -d "url=https://kromoscore.vercel.app/api/telegram" -d "secret_token=SECRETO"
```
Comprueba con `https://api.telegram.org/botTOKEN/getWebhookInfo` (sin `last_error_message`).
El bot debe ser administrador de @KromoScoreOficial con permiso **Publicar mensajes**.

**WhatsApp**: Meta for Developers → WhatsApp → Configuración → Webhook → URL `https://kromoscore.vercel.app/api/whatsapp`, token = WHATSAPP_VERIFY_TOKEN → Verificar y guardar → suscríbete al campo `messages`.

**Google**: Search Console → añade `https://kromoscore.vercel.app` → Sitemaps → `sitemap.xml`.

## 8. Pruebas, en este orden
1. `/api/pago` (GET) devuelve JSON con tus datos de pago.
2. `/api/partidos?fecha=AAAA-MM-DD` devuelve partidos; `/sitemap.xml` y `/robots.txt` cargan.
3. En la web, F12 → Network: solo llamadas a `/api/...`, ninguna a firestore.googleapis.com.
4. Reporta un pago de prueba → te llega a Telegram con botones; solo TÚ puedes aprobar.
5. Aprueba → clave KROMO-… → entra en la Zona VIP; en la web ves la Combinada del Día si existe.
6. `https://kromoscore.vercel.app/admin` → entras con ADMIN_KEY y ves los pagos.
7. Actions → "Resumen Canal Telegram" → Run workflow → el mensaje aparece en el canal (error 403 = el bot no es admin con "Publicar mensajes").
8. Si algo falla: Vercel → proyecto → **Logs** (errores de las APIs) y GitHub → **Actions** (errores del backend). Pégame ese texto sin claves.

## 9. Aprobación automática de USDT
Por defecto TODO pago queda PENDIENTE; si la red confirma monto y destino, te llega "✅ Verificado on-chain" y tú aprobas con un clic. Con `AUTO_APPROVE_CHAIN=1` se aprueba solo, pero un TXID es público: alguien podría reportar el de otra persona antes que ella. Mantenla apagada.

## 10. Qué hace cada pieza
- **Embudo**: porcentajes y semáforo públicos; mercados exactos, justificación y Combinada del Día solo con clave VIP; 2 picks gratis al día.
- **Historial**: cada partido terminado se archiva; el selector de fecha de la web permite revisar cualquier día (ayer, hoy y mañana van por snapshot; días antiguos por historial).
- **Cuota Firestore**: la web lee 1 documento por fecha vía caché (`/api/partidos`). Estimado ~20.000 lecturas/día con ~200 partidos (jobs ~15.000 + API ~5.000), más ~30 por cada ingreso VIP. Revisa Firestore → Uso la primera semana. Si se acerca al límite: `live.yml` a `*/30` o activa Blaze.
- **Auto-mejora**: cada madrugada Gemini analiza por qué falló cada pronóstico (ganador), guarda la lección por liga y se la inyecta al prompt de los siguientes partidos de esa liga.
- **Seguridad**: solo tu ID de Telegram aprueba pagos; webhooks con secreto/firma; límites de intentos; comprobantes solo como imagen válida; claves solo se entregan si coincide referencia + correo/WhatsApp.

## 11. Límites honestos
- El "acierto" mide SOLO el ganador (no hándicap ni totales); la web lo dice.
- GitHub Actions puede retrasarse minutos: no es tiempo real estricto. Los crons se pausan tras ~60 días sin actividad en el repo.
- Ligas extra (Liga MX, MLS, Brasileirão, etc.): solo marcador, sin IA. Algún código de liga de ESPN puede no devolver datos; se omite sin afectar lo demás.
- Nadie puede garantizar que la web "se viralice": el paquete incluye tarjetas para compartir, páginas SEO por partido y sitemap.
- No pude ejecutar esto contra tu Firebase, Telegram ni WhatsApp: verifiqué sintaxis, no funcionamiento real. Por eso las pruebas de la sección 8.

## 12. Fase siguiente (cuando confirmes que esto funciona)
Chatbot de IA dentro de la web, y PWA/TWA para Google Play.
