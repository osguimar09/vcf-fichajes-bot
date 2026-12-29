"""Monitor gratuito de @Generaldepie_, @TribunaVCF y Tribuna Deportiva RSS.

Pensado para ejecutarse en GitHub Actions (0 € y sin gastar horas de Render).
Envía un correo HTML por Gmail cada vez que hay un tuit o artículo nuevo.
"""

from __future__ import annotations

import argparse
import asyncio
import email.utils
import html
import json
import os
import re
import smtplib
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID_TZ = ZoneInfo("Europe/Madrid")
STATE_PATH = Path(__file__).resolve().parent / "state.json"
# Cierre automático tras el fin del mercado de invierno 2027 (2 feb 23:59 CET)
END_DATETIME = datetime(2027, 2, 3, 0, 15, tzinfo=MADRID_TZ)

TWITTER_ACCOUNTS = [
    u.strip().lstrip("@")
    for u in os.environ.get("TWITTER_ACCOUNTS", "Generaldepie_,TribunaVCF,sanchis14").split(",")
    if u.strip()
]

RSS_FEEDS = {
    "Tribuna Deportiva (Web)": "https://tribunadeportivavalencia.com/feed/",
}

INCLUDE_REPLIES = os.environ.get("INCLUDE_REPLIES", "false").lower() == "true"
INCLUDE_RETWEETS = os.environ.get("INCLUDE_RETWEETS", "true").lower() == "true"

MAX_IMAGES_PER_ITEM = 4
MAX_INLINE_IMAGES_PER_EMAIL = 12
MAX_IMAGE_BYTES = 5 * 1024 * 1024

CARD_IMAGE_KEYS = (
    "photo_image_full_size_original",
    "summary_photo_image_original",
    "thumbnail_image_original",
    "player_image_original",
    "photo_image_full_size_large",
    "summary_photo_image_large",
    "thumbnail_image_large",
    "photo_image_full_size",
    "summary_photo_image",
    "thumbnail_image",
)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            data.setdefault("twitter", {})
            data.setdefault("rss", {})
            return data
        except Exception as exc:
            print(f"[WARN] No se pudo leer state.json ({exc}), reiniciando estado.")
    return {"twitter": {}, "rss": {}}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def format_madrid_time(dt: datetime | None) -> str:
    if dt is None:
        return datetime.now(MADRID_TZ).strftime("%d/%m/%Y %H:%M")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MADRID_TZ).strftime("%d/%m/%Y %H:%M")


def parse_twitter_date(created_at: str | None) -> datetime | None:
    if not created_at:
        return None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(created_at, fmt)
        except ValueError:
            continue
    return None


def _is_valid_image_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        return False
    # Evitar enlaces acortados t.co que devuelven HTML en vez de imagen
    if re.match(r"^https?://t\.co/", url, re.IGNORECASE):
        return False
    return True


def _extract_media_from_single_tweet(tweet: object) -> list[dict]:
    """Extrae fotos, miniaturas de vídeo/GIF, portada de artículo o imagen de card."""
    found: list[dict] = []
    seen: set[str] = set()

    def add(url: str | None, is_video: bool = False) -> None:
        if not _is_valid_image_url(url):
            return
        clean = url.strip()
        if clean not in seen:
            seen.add(clean)
            found.append({"url": clean, "is_video": is_video})

    for media in getattr(tweet, "media", None) or []:
        media_url = getattr(media, "media_url", None)
        if not media_url and isinstance(media, dict):
            media_url = media.get("media_url_https") or media.get("media_url")
        elif not media_url:
            raw_data = getattr(media, "_data", None)
            if isinstance(raw_data, dict):
                media_url = raw_data.get("media_url_https")
        media_type = (
            media.get("type")
            if isinstance(media, dict)
            else getattr(media, "type", None)
        )
        add(media_url, is_video=media_type in ("video", "animated_gif"))

    article = getattr(tweet, "article", None)
    if article is not None:
        add(getattr(article, "cover_image_url", None))

    # Solo usar imagen de tarjeta de enlace si el tuit no trae foto/vídeo propio
    if not found:
        add(getattr(tweet, "thumbnail_url", None))
        binding_values = getattr(tweet, "_binding_values", None)
        if isinstance(binding_values, dict):
            for key in CARD_IMAGE_KEYS:
                val = binding_values.get(key)
                if isinstance(val, dict):
                    img_val = val.get("image_value")
                    if isinstance(img_val, dict) and img_val.get("url"):
                        add(img_val["url"])
                        break

    return found


def extract_tweet_images(tweet: object) -> list[dict]:
    """Obtiene imágenes del tuit original (resolviendo RT y citas)."""
    results: list[dict] = []
    seen: set[str] = set()

    def extend(entries: list[dict]) -> None:
        for entry in entries:
            if entry["url"] not in seen:
                seen.add(entry["url"])
                results.append(entry)

    retweeted = getattr(tweet, "retweeted_tweet", None)
    primary = retweeted or tweet

    extend(_extract_media_from_single_tweet(primary))
    if retweeted is not None:
        extend(_extract_media_from_single_tweet(tweet))

    quoted = getattr(primary, "quote", None) or getattr(tweet, "quote", None)
    if quoted is not None and len(results) < MAX_IMAGES_PER_ITEM:
        extend(_extract_media_from_single_tweet(quoted))

    return results[:MAX_IMAGES_PER_ITEM]


def extract_rss_images(entry: ET.Element) -> list[dict]:
    """Extrae imágenes destacadas de una entrada RSS (enclosure, media:* o <img>)."""
    results: list[dict] = []
    seen: set[str] = set()

    def add(url: str | None) -> None:
        if not _is_valid_image_url(url):
            return
        clean = html.unescape(url.strip())
        if clean not in seen:
            seen.add(clean)
            results.append({"url": clean, "is_video": False})

    for elem in entry.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag == "enclosure":
            enc_type = (elem.attrib.get("type") or "").lower()
            if enc_type.startswith("image/"):
                add(elem.attrib.get("url"))
        elif tag in ("content", "thumbnail"):
            url = elem.attrib.get("url")
            medium = (elem.attrib.get("medium") or "").lower()
            mime = (elem.attrib.get("type") or "").lower()
            if url and (
                tag == "thumbnail"
                or medium == "image"
                or mime.startswith("image/")
                or re.search(r"\.(jpe?g|png|webp|gif)(\?|$)", url, re.IGNORECASE)
            ):
                add(url)

    if not results:
        for elem in entry.iter():
            tag = elem.tag.split("}")[-1].lower()
            if tag in ("encoded", "description") and elem.text:
                for match in re.findall(
                    r'<img[^>]+src=["\']([^"\']+)["\']', elem.text, re.IGNORECASE
                ):
                    add(match)
                    if len(results) >= 2:
                        break
            if results:
                break

    return results[:2]


def _detect_image_subtype(data: bytes, content_type: str | None) -> str | None:
    ct = (content_type or "").split(";")[0].strip().lower()
    ct_map = {
        "image/jpeg": "jpeg",
        "image/jpg": "jpeg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
    }
    if ct in ct_map:
        return ct_map[ct]
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def fetch_image_bytes(url: str) -> tuple[bytes, str] | None:
    """Descarga una imagen para incrustarla como CID en el correo."""
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept": "image/jpeg,image/png,image/webp,image/gif,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read(MAX_IMAGE_BYTES + 1)
            if not data or len(data) > MAX_IMAGE_BYTES:
                return None
            subtype = _detect_image_subtype(data, resp.headers.get("Content-Type"))
            if not subtype:
                return None
            return data, subtype
    except Exception as exc:
        print(f"[WARN] No se pudo descargar imagen {url}: {exc}")
        return None


def _normalize_image_entry(img: str | dict) -> dict:
    if isinstance(img, dict):
        return {"url": img.get("url", ""), "is_video": bool(img.get("is_video", False))}
    return {"url": str(img), "is_video": False}


def build_email_html(
    items: list[dict], cid_map: dict[str, str] | None = None
) -> str:
    cid_map = cid_map or {}
    cards = []
    for item in items:
        source = html.escape(item["source"])
        badge_color = "#ff6600" if item["kind"] == "twitter" else "#111827"
        badge_label = "X / Twitter" if item["kind"] == "twitter" else "Web RSS"
        when = html.escape(item["when"])
        title_html = (
            f'<div style="font-weight:700;font-size:16px;margin-bottom:8px;color:#111827;">'
            f'{html.escape(item["title"])}</div>'
            if item.get("title")
            else ""
        )
        body_html = html.escape(item["text"]).replace("\n", "<br>")
        link = html.escape(item["url"])

        media_html = ""
        for raw_img in item.get("images", [])[:MAX_IMAGES_PER_ITEM]:
            img = _normalize_image_entry(raw_img)
            img_url = img["url"]
            if not img_url:
                continue
            src = f"cid:{cid_map[img_url]}" if img_url in cid_map else html.escape(img_url)
            video_note = (
                '<div style="color:#6b7280;font-size:11px;margin-top:4px;">'
                "🎬 Miniatura de vídeo/GIF · pulsa para verlo en X</div>"
                if img["is_video"]
                else ""
            )
            media_html += (
                f'<div style="margin-top:10px;">'
                f'<a href="{link}" style="text-decoration:none;display:block;">'
                f'<img src="{src}" alt="imagen de la publicación" '
                f'style="display:block;max-width:100%;height:auto;border-radius:8px;border:1px solid #e5e7eb;" />'
                f"</a>"
                f"{video_note}"
                f"</div>"
            )

        cards.append(
            f"""
            <div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;padding:16px;margin-bottom:16px;">
              <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
                <span style="font-weight:700;color:#111827;font-size:15px;">{source}</span>
                <span style="background:{badge_color};color:#ffffff;font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;margin-left:8px;">{badge_label}</span>
              </div>
              <div style="color:#6b7280;font-size:12px;margin-bottom:10px;">{when}</div>
              {title_html}
              <div style="color:#1f2937;font-size:14px;line-height:1.55;">{body_html}</div>
              {media_html}
              <div style="margin-top:12px;">
                <a href="{link}" style="color:#ea580c;font-weight:600;text-decoration:none;font-size:13px;">Abrir publicación original →</a>
              </div>
            </div>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="es">
<body style="margin:0;padding:20px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">
  <div style="max-width:620px;margin:0 auto;">
    <div style="background:#111827;color:#ffffff;padding:16px 20px;border-radius:12px;margin-bottom:16px;">
      <div style="font-size:18px;font-weight:700;">🦇 Alerta Valencia CF</div>
      <div style="font-size:13px;color:#d1d5db;margin-top:4px;">{len(items)} novedad(es) detectada(s)</div>
    </div>
    {''.join(cards)}
  </div>
</body>
</html>"""


def build_email_message(
    items: list[dict],
    subject: str,
    gmail_user: str,
    email_to: str,
    inline_images: bool = True,
) -> MIMEMultipart:
    cid_map: dict[str, str] = {}
    attached_images: list[tuple[str, bytes, str]] = []

    if inline_images:
        idx = 0
        for item in items:
            for raw_img in item.get("images", [])[:MAX_IMAGES_PER_ITEM]:
                if len(attached_images) >= MAX_INLINE_IMAGES_PER_EMAIL:
                    break
                img_url = _normalize_image_entry(raw_img)["url"]
                if not img_url or img_url in cid_map:
                    continue
                fetched = fetch_image_bytes(img_url)
                if fetched is None:
                    continue
                raw_bytes, subtype = fetched
                cid = f"vcf_img_{idx}@monitor"
                idx += 1
                cid_map[img_url] = cid
                attached_images.append((cid, raw_bytes, subtype))

    html_body = build_email_html(items, cid_map=cid_map)
    plain_lines = []
    for item in items:
        plain_lines.append(f"{item['source']} ({item['when']})")
        if item.get("title"):
            plain_lines.append(item["title"])
        plain_lines.append(item["text"])
        for raw_img in item.get("images", [])[:MAX_IMAGES_PER_ITEM]:
            img_url = _normalize_image_entry(raw_img)["url"]
            if img_url:
                plain_lines.append(f"[Imagen] {img_url}")
        plain_lines.append(item["url"])
        plain_lines.append("-" * 40)
    plain_body = "\n".join(plain_lines)

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))

    if attached_images:
        msg = MIMEMultipart("related")
        msg.attach(alt)
        for cid, raw_bytes, subtype in attached_images:
            ext = "jpg" if subtype == "jpeg" else subtype
            part = MIMEImage(raw_bytes, _subtype=subtype)
            part.add_header("Content-ID", f"<{cid}>")
            part.add_header("Content-Disposition", "inline", filename=f"{cid.split('@')[0]}.{ext}")
            msg.attach(part)
    else:
        msg = alt

    msg["Subject"] = subject
    msg["From"] = f"Alerta VCF <{gmail_user}>"
    msg["To"] = email_to
    return msg


def send_email(items: list[dict], dry_run: bool = False) -> None:
    if not items:
        return

    if len(items) == 1:
        first = items[0]
        snippet = (first.get("title") or first["text"]).replace("\n", " ").strip()
        if len(snippet) > 75:
            snippet = snippet[:72] + "..."
        subject = f"🦇 {first['source']}: {snippet}"
    else:
        sources = ", ".join(dict.fromkeys(i["source"] for i in items))
        subject = f"🦇 {len(items)} novedades de {sources}"

    if dry_run:
        plain_lines = []
        for item in items:
            plain_lines.append(f"{item['source']} ({item['when']})")
            if item.get("title"):
                plain_lines.append(item["title"])
            plain_lines.append(item["text"])
            for raw_img in item.get("images", [])[:MAX_IMAGES_PER_ITEM]:
                img = _normalize_image_entry(raw_img)
                if img["url"]:
                    tag = "[Vídeo/GIF]" if img["is_video"] else "[Imagen]"
                    plain_lines.append(f"{tag} {img['url']}")
            plain_lines.append(item["url"])
            plain_lines.append("-" * 40)
        print(f"[DRY-RUN] Asunto: {subject}")
        print("\n".join(plain_lines))
        return

    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    email_to = (os.environ.get("EMAIL_TO") or "").strip() or gmail_user

    if not gmail_user or not gmail_pass:
        raise RuntimeError(
            "Faltan GMAIL_USER o GMAIL_APP_PASSWORD en las variables de entorno / Secrets."
        )

    msg = build_email_message(
        items=items,
        subject=subject,
        gmail_user=gmail_user,
        email_to=email_to,
        inline_images=True,
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(gmail_user, gmail_pass)
        smtp.sendmail(gmail_user, [email_to], msg.as_string())

    total_imgs = sum(len(i.get("images", [])) for i in items)
    print(f"[OK] Correo enviado a {email_to}: {subject} ({total_imgs} imagen(es))")


def check_rss(state: dict, init_only: bool = False) -> list[dict]:
    new_items: list[dict] = []
    rss_state: dict = state["rss"]

    for name, feed_url in RSS_FEEDS.items():
        try:
            req = urllib.request.Request(
                feed_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; VCFMonitor/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_xml = resp.read()
            root = ET.fromstring(raw_xml)
        except Exception as exc:
            print(f"[WARN] Error leyendo RSS {name}: {exc}")
            continue

        entries = root.findall(".//item")
        if not entries:
            print(f"[WARN] RSS {name} no devolvió entradas.")
            continue

        seen_ids: list[str] = rss_state.get(name, [])
        seen_set = set(seen_ids)
        current_ids: list[str] = []

        # Primera vez: guardar estado actual sin mandar spam histórico
        if not seen_ids:
            for entry in entries[:30]:
                entry_id = (
                    (entry.findtext("guid") or "").strip()
                    or (entry.findtext("link") or "").strip()
                    or (entry.findtext("title") or "").strip()
                )
                if entry_id:
                    current_ids.append(entry_id)
            rss_state[name] = current_ids
            print(f"[INIT] RSS '{name}' inicializado con {len(current_ids)} entradas.")
            if not init_only and entries:
                print(f"       Última entrada: {(entries[0].findtext('title') or '').strip()}")
            continue

        for entry in entries[:20]:
            entry_id = (
                (entry.findtext("guid") or "").strip()
                or (entry.findtext("link") or "").strip()
                or (entry.findtext("title") or "").strip()
            )
            if not entry_id:
                continue
            current_ids.append(entry_id)
            if entry_id in seen_set:
                continue

            dt = None
            pub_date = (entry.findtext("pubDate") or "").strip()
            if pub_date:
                try:
                    dt = email.utils.parsedate_to_datetime(pub_date)
                except Exception:
                    dt = None

            summary = entry.findtext("description") or ""
            clean_summary = html.unescape(re.sub(r"<[^>]+>", "", summary)).strip()
            if len(clean_summary) > 400:
                clean_summary = clean_summary[:397] + "..."

            new_items.append(
                {
                    "kind": "rss",
                    "source": name,
                    "title": html.unescape((entry.findtext("title") or "Nueva publicación").strip()),
                    "text": clean_summary or "Nueva noticia publicada en la web.",
                    "when": format_madrid_time(dt),
                    "url": (entry.findtext("link") or feed_url).strip(),
                    "images": extract_rss_images(entry),
                }
            )

        # Conservar los últimos 50 IDs vistos
        merged = list(dict.fromkeys(current_ids + seen_ids))[:50]
        rss_state[name] = merged

    return new_items


async def check_twitter(state: dict) -> list[dict]:
    cookies_raw = os.environ.get("TWITTER_COOKIES", "").strip()
    if not cookies_raw:
        print("[INFO] TWITTER_COOKIES no configurado; se omite la lectura de X.")
        return []

    from twikit import Client

    # Normalizar cookies: aceptar tanto dict {name: value} como lista de Cookie-Editor
    parsed_cookies = json.loads(cookies_raw)
    if isinstance(parsed_cookies, list):
        parsed_cookies = {
            c["name"]: c["value"]
            for c in parsed_cookies
            if isinstance(c, dict) and "name" in c and "value" in c
        }

    client = Client("es-ES")
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    ) as tmp:
        json.dump(parsed_cookies, tmp)
        tmp_path = tmp.name

    try:
        client.load_cookies(tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    new_items: list[dict] = []
    tw_state: dict = state["twitter"]

    for username in TWITTER_ACCOUNTS:
        try:
            user = await client.get_user_by_screen_name(username)
            tweets = await user.get_tweets("Tweets", count=15)
        except Exception as exc:
            print(f"[WARN] No se pudo leer @{username} en X: {exc}")
            continue

        if not tweets:
            print(f"[WARN] @{username} no devolvió tuits.")
            continue

        # Ordenar cronológicamente por ID (snowflake)
        ordered = sorted(tweets, key=lambda t: int(t.id))
        last_seen_id = tw_state.get(username)

        if not last_seen_id:
            newest_id = str(ordered[-1].id)
            tw_state[username] = newest_id
            print(f"[INIT] @{username} inicializado en tuit ID {newest_id}.")
            continue

        last_int = int(last_seen_id)
        max_id = last_int

        for tweet in ordered:
            tid = int(tweet.id)
            if tid <= last_int:
                continue
            if tid > max_id:
                max_id = tid

            is_reply = bool(getattr(tweet, "in_reply_to", None))
            is_retweet = bool(getattr(tweet, "retweeted_tweet", None)) or (
                getattr(tweet, "text", "").startswith("RT @")
            )

            if is_reply and not INCLUDE_REPLIES:
                continue
            if is_retweet and not INCLUDE_RETWEETS:
                continue

            images = extract_tweet_images(tweet)

            dt = parse_twitter_date(getattr(tweet, "created_at", None))
            prefix = "🔁 RT · " if is_retweet else ""
            new_items.append(
                {
                    "kind": "twitter",
                    "source": f"@{username}",
                    "title": "",
                    "text": f"{prefix}{getattr(tweet, 'full_text', None) or tweet.text}",
                    "when": format_madrid_time(dt),
                    "url": f"https://x.com/{username}/status/{tweet.id}",
                    "images": images,
                }
            )

        tw_state[username] = str(max_id)

    return new_items


async def run(dry_run: bool = False, skip_twitter: bool = False) -> int:
    if datetime.now(MADRID_TZ) >= END_DATETIME:
        print("[FIN] Mercado de fichajes cerrado (3 feb 2027). Monitor detenido.")
        return 0

    state = load_state()
    items: list[dict] = []

    if not skip_twitter:
        items.extend(await check_twitter(state))

    items.extend(check_rss(state))

    if items:
        send_email(items, dry_run=dry_run)
    else:
        print("[OK] Sin novedades por ahora.")

    if not dry_run:
        save_state(state)

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Monitor de Héctor Gómez y Tribuna Deportiva")
    parser.add_argument("--dry-run", action="store_true", help="No envía correo ni guarda state.json")
    parser.add_argument("--skip-twitter", action="store_true", help="Solo comprueba el RSS web")
    args = parser.parse_args()

    sys.exit(asyncio.run(run(dry_run=args.dry_run, skip_twitter=args.skip_twitter)))


if __name__ == "__main__":
    main()
