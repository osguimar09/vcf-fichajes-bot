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
    for u in os.environ.get("TWITTER_ACCOUNTS", "Generaldepie_,TribunaVCF").split(",")
    if u.strip()
]

RSS_FEEDS = {
    "Tribuna Deportiva (Web)": "https://tribunadeportivavalencia.com/feed/",
}

INCLUDE_REPLIES = os.environ.get("INCLUDE_REPLIES", "false").lower() == "true"
INCLUDE_RETWEETS = os.environ.get("INCLUDE_RETWEETS", "true").lower() == "true"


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


def build_email_html(items: list[dict]) -> str:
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
        for img_url in item.get("images", [])[:4]:
            safe_img = html.escape(img_url)
            media_html += (
                f'<div style="margin-top:10px;">'
                f'<img src="{safe_img}" alt="imagen" '
                f'style="max-width:100%;border-radius:8px;border:1px solid #e5e7eb;" />'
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

    html_body = build_email_html(items)
    plain_lines = []
    for item in items:
        plain_lines.append(f"{item['source']} ({item['when']})")
        if item.get("title"):
            plain_lines.append(item["title"])
        plain_lines.append(item["text"])
        plain_lines.append(item["url"])
        plain_lines.append("-" * 40)
    plain_body = "\n".join(plain_lines)

    if dry_run:
        print(f"[DRY-RUN] Asunto: {subject}")
        print(plain_body)
        return

    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    email_to = (os.environ.get("EMAIL_TO") or "").strip() or gmail_user

    if not gmail_user or not gmail_pass:
        raise RuntimeError(
            "Faltan GMAIL_USER o GMAIL_APP_PASSWORD en las variables de entorno / Secrets."
        )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Alerta VCF <{gmail_user}>"
    msg["To"] = email_to
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(gmail_user, gmail_pass)
        smtp.sendmail(gmail_user, [email_to], msg.as_string())

    print(f"[OK] Correo enviado a {email_to}: {subject}")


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
                    "images": [],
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

            images = []
            for media in getattr(tweet, "media", None) or []:
                media_url = getattr(media, "media_url", None) or getattr(
                    media, "url", None
                )
                if media_url and media_url.startswith("http"):
                    images.append(media_url)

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
