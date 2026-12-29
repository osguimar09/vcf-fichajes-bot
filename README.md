# Monitor Valencia CF (Héctor Gómez y Tribuna Deportiva)

Bot 100 % gratuito ejecutado en **GitHub Actions** y disparado puntualmente cada 20 minutos desde **Google Cloud Scheduler** (`vcf-fichajes-monitor` en `europe-west1`, dentro del nivel gratuito y sin gastar horas de Render) que revisa:
- **@Generaldepie_** (Héctor Gómez) en X
- **@TribunaVCF** (Tribuna Deportiva) en X
- **@sanchis14** (Nacho Sanchís) en X
- **Tribuna Deportiva Web** (`tribunadeportivavalencia.com/feed/`) por RSS

Cuando detecta algo nuevo, envía un correo HTML a tu Gmail y guarda el último ID visto en `state.json`.

## Configuración de Secrets en GitHub

En el repositorio de GitHub → **Settings → Secrets and variables → Actions → New repository secret**, añade:

1. **`GMAIL_USER`**: tu dirección de Gmail (ej. `tuemail@gmail.com`).
2. **`GMAIL_APP_PASSWORD`**: una [Contraseña de aplicación de Google](https://myaccount.google.com/apppasswords) (16 caracteres).
3. **`EMAIL_TO`** *(opcional)*: correo donde recibir las alertas (si lo omites, se envían a `GMAIL_USER`).
4. **`TWITTER_COOKIES`**: el JSON de cookies de una cuenta de X (recomendable una cuenta secundaria) para poder leer `@Generaldepie_` y `@TribunaVCF` gratis sin pagar la API oficial.

### Cómo obtener `TWITTER_COOKIES` (1 minuto)
1. Abre sesión en `x.com` con una cuenta secundaria en el navegador (p. ej. desde el móvil o temporalmente sin bloqueo).
2. Exporta las cookies de `x.com` en formato JSON (o copia solo `auth_token` y `ct0` en este formato):
   ```json
   {
     "auth_token": "TU_AUTH_TOKEN",
     "ct0": "TU_CT0"
   }
   ```
3. Pega ese JSON en el secret `TWITTER_COOKIES`.

> Si no configuras `TWITTER_COOKIES`, el bot seguirá funcionando automáticamente con el RSS de `tribunadeportivavalencia.com`.

## Probar manualmente
Ve a la pestaña **Actions → Monitor Valencia CF → Run workflow**.
- La **primera ejecución** guarda el estado actual sin enviarte correos antiguos.
- A partir de la segunda, cada tuit o noticia nueva te llegará al correo.
