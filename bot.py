import os
import re
import json
import time
import zipfile
import asyncio
import logging
import tempfile
import shutil
import random
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import HTTPError

from telegram import Update, InputMediaPhoto
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

# Headers qui imitent un navigateur classique (pas l'app iPhone = moins de 429)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Referer": "https://www.instagram.com/",
    "X-IG-App-ID": "936619743392459",
    "X-Requested-With": "XMLHttpRequest",
}


# ─── Extraction du username ───────────────────────────────────────────────────

def extract_username(text: str) -> str | None:
    text = text.strip()
    match = re.search(
        r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9_.]+)/?",
        text,
    )
    if match:
        candidate = match.group(1)
        # Ignorer les segments non-profil
        if candidate in ("p", "reel", "stories", "explore", "tv"):
            return None
        return candidate
    match = re.match(r"^@?([A-Za-z0-9_.]{1,30})$", text)
    if match:
        return match.group(1)
    return None


# ─── Récupération des posts via l'API web publique ───────────────────────────

def ig_get(url: str, extra_headers: dict = None) -> dict:
    """Fait une requête GET vers Instagram et retourne le JSON."""
    req = Request(url, headers={**HEADERS, **(extra_headers or {})})
    with urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def fetch_profile_posts(username: str) -> list[dict]:
    """
    Récupère tous les posts d'un profil public via l'API web Instagram.
    Retourne une liste de dicts {type, url, display_url, shortcode}.
    type = "image" | "video" | "sidecar"
    """
    # Étape 1 : récupérer le user_id via web_profile_info
    info_url = (
        f"https://i.instagram.com/api/v1/users/web_profile_info/"
        f"?username={username}"
    )
    try:
        data = ig_get(info_url)
    except HTTPError as e:
        if e.code == 404:
            raise ValueError(f"Le profil @{username} n'existe pas.")
        if e.code == 401:
            raise ValueError(f"Le profil @{username} est privé.")
        if e.code == 429:
            raise ValueError(
                "Instagram limite temporairement les requêtes (429). "
                "Réessaie dans quelques minutes."
            )
        raise ValueError(f"Erreur Instagram HTTP {e.code}")

    user = data.get("data", {}).get("user")
    if not user:
        raise ValueError(f"Profil @{username} introuvable.")
    if user.get("is_private"):
        raise ValueError(f"Le profil @{username} est privé.")

    user_id = user["id"]
    full_name = user.get("full_name", username)
    posts = []

    # Étape 2 : paginer les posts via /api/v1/feed/user/{user_id}/?count=12
    next_max_id = None
    page = 0
    max_pages = 50  # sécurité anti-boucle infinie

    while page < max_pages:
        feed_url = (
            f"https://i.instagram.com/api/v1/feed/user/{user_id}/"
            f"?count=12&exclude_comment_info=1"
        )
        if next_max_id:
            feed_url += f"&max_id={next_max_id}"

        try:
            feed = ig_get(feed_url)
        except HTTPError as e:
            if e.code == 429:
                # Pause courte puis on arrête proprement avec ce qu'on a
                logger.warning("429 sur le feed, on s'arrête à la page actuelle.")
                break
            raise ValueError(f"Erreur feed Instagram HTTP {e.code}")

        items = feed.get("items", [])
        for item in items:
            media_type = item.get("media_type")  # 1=image, 2=video, 8=sidecar
            product_type = item.get("product_type", "")

            # Exclure les Reels (product_type == "clips")
            if product_type == "clips":
                continue

            shortcode = item.get("code", item.get("pk", "unknown"))

            if media_type == 2:  # Vidéo
                video_versions = item.get("video_versions", [])
                if video_versions:
                    posts.append({
                        "type": "video",
                        "url": video_versions[0]["url"],
                        "display_url": item.get("image_versions2", {})
                                           .get("candidates", [{}])[0]
                                           .get("url", ""),
                        "shortcode": shortcode,
                    })

            elif media_type == 1:  # Image
                candidates = (
                    item.get("image_versions2", {}).get("candidates", [])
                )
                if candidates:
                    posts.append({
                        "type": "image",
                        "url": candidates[0]["url"],
                        "display_url": candidates[0]["url"],
                        "shortcode": shortcode,
                    })

            elif media_type == 8:  # Carousel / sidecar
                carousel_media = item.get("carousel_media", [])
                for child in carousel_media:
                    child_type = child.get("media_type")
                    if child_type == 2:
                        vv = child.get("video_versions", [])
                        if vv:
                            posts.append({
                                "type": "video",
                                "url": vv[0]["url"],
                                "display_url": child.get("image_versions2", {})
                                                    .get("candidates", [{}])[0]
                                                    .get("url", ""),
                                "shortcode": shortcode,
                            })
                    elif child_type == 1:
                        candidates = (
                            child.get("image_versions2", {})
                                 .get("candidates", [])
                        )
                        if candidates:
                            posts.append({
                                "type": "image",
                                "url": candidates[0]["url"],
                                "display_url": candidates[0]["url"],
                                "shortcode": shortcode,
                            })

        page += 1
        next_max_id = feed.get("next_max_id")
        if not next_max_id:
            break  # Fin de la pagination

        # Petite pause aléatoire pour éviter le rate-limit
        time.sleep(random.uniform(0.8, 1.5))

    return posts, full_name


def download_media(url: str, dest_path: str) -> bool:
    """Télécharge un média depuis une URL Instagram vers dest_path."""
    try:
        req = Request(url, headers=HEADERS)
        with urlopen(req, timeout=30) as resp:
            with open(dest_path, "wb") as f:
                f.write(resp.read())
        return True
    except Exception as e:
        logger.warning(f"Échec téléchargement {url[:60]}…: {e}")
        return False


def create_video_zip(video_paths: list, zip_path: str) -> str:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for p in video_paths:
            zf.write(p, arcname=Path(p).name)
    return zip_path


# ─── Helpers Telegram ─────────────────────────────────────────────────────────

async def get_or_create_topic(bot, chat_id: int, username: str) -> int | None:
    try:
        topic = await bot.create_forum_topic(
            chat_id=chat_id,
            name=f"@{username}",
        )
        return topic.message_thread_id
    except TelegramError as e:
        err = str(e).lower()
        # Groupe non-forum → on continue sans topic
        if any(k in err for k in ("not a forum", "forum_disabled", "supergroup")):
            logger.info(f"Pas de forum dans ce chat ({chat_id}), envoi sans topic.")
        else:
            logger.warning(f"create_forum_topic a échoué : {e}")
        return None


async def send_status(bot, chat_id: int, thread_id: int | None, text: str):
    kwargs = {"chat_id": chat_id, "text": text, "parse_mode": ParseMode.HTML}
    if thread_id:
        kwargs["message_thread_id"] = thread_id
    await bot.send_message(**kwargs)


# ─── Handlers ────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Instagram Post Downloader</b>\n\n"
        "Envoie-moi un profil Instagram :\n"
        "• <code>https://www.instagram.com/username</code>\n"
        "• <code>@username</code> ou <code>username</code>\n\n"
        "Je récupère uniquement les <b>posts</b> (photos + vidéos).\n"
        "Stories, Highlights et Reels sont exclus."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or not message.text:
        return

    chat_id = message.chat_id
    username = extract_username(message.text)

    if not username:
        await message.reply_text(
            "❌ Profil Instagram non reconnu.\n"
            "Envoie un lien ou un <code>@username</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    # Créer le topic (ou None si pas un forum)
    thread_id = await get_or_create_topic(context.bot, chat_id, username)
    if thread_id is None:
        # Avertir une seule fois que les topics ne sont pas actifs
        logger.info("Topics non disponibles pour ce chat.")

    await send_status(
        context.bot, chat_id, thread_id,
        f"🔍 Récupération du profil <b>@{username}</b>…",
    )

    tmpdir = tempfile.mkdtemp(prefix="insta_")
    try:
        loop = asyncio.get_event_loop()

        # Récupérer la liste des posts (hors executor car pas bloquant longtemps)
        try:
            posts, full_name = await loop.run_in_executor(
                None, fetch_profile_posts, username
            )
        except ValueError as e:
            await send_status(context.bot, chat_id, thread_id, f"❌ {e}")
            return

        images_meta = [p for p in posts if p["type"] == "image"]
        videos_meta = [p for p in posts if p["type"] == "video"]

        await send_status(
            context.bot, chat_id, thread_id,
            f"✅ <b>{full_name}</b> (@{username})\n"
            f"📸 {len(images_meta)} image(s) · 🎬 {len(videos_meta)} vidéo(s)\n"
            f"⬇️ Téléchargement en cours…",
        )

        # ── Télécharger et envoyer les images par lots de 10 ──────────────
        if images_meta:
            img_dir = Path(tmpdir) / "images"
            img_dir.mkdir()
            img_paths = []

            for idx, meta in enumerate(images_meta):
                dest = str(img_dir / f"img_{idx:04d}.jpg")
                ok = await loop.run_in_executor(None, download_media, meta["url"], dest)
                if ok:
                    img_paths.append(dest)

            for i in range(0, len(img_paths), 10):
                batch = img_paths[i:i + 10]
                media_group = []
                opened = []
                try:
                    for j, p in enumerate(batch):
                        fh = open(p, "rb")
                        opened.append(fh)
                        caption = f"📸 @{username}" if i == 0 and j == 0 else None
                        media_group.append(InputMediaPhoto(media=fh, caption=caption))
                    kwargs = {"chat_id": chat_id, "media": media_group}
                    if thread_id:
                        kwargs["message_thread_id"] = thread_id
                    await context.bot.send_media_group(**kwargs)
                finally:
                    for fh in opened:
                        fh.close()

        # ── Télécharger les vidéos et créer le ZIP ─────────────────────────
        if videos_meta:
            vid_dir = Path(tmpdir) / "videos"
            vid_dir.mkdir()
            vid_paths = []

            for idx, meta in enumerate(videos_meta):
                dest = str(vid_dir / f"vid_{idx:04d}.mp4")
                ok = await loop.run_in_executor(None, download_media, meta["url"], dest)
                if ok:
                    vid_paths.append(dest)

            if vid_paths:
                zip_path = str(Path(tmpdir) / f"{username}_videos.zip")
                await loop.run_in_executor(
                    None, create_video_zip, vid_paths, zip_path
                )
                zip_mb = os.path.getsize(zip_path) / 1024 / 1024

                if zip_mb <= 50:
                    with open(zip_path, "rb") as zf:
                        kwargs = {
                            "chat_id": chat_id,
                            "document": zf,
                            "filename": f"{username}_videos.zip",
                            "caption": f"🎬 {len(vid_paths)} vidéo(s) · @{username}",
                        }
                        if thread_id:
                            kwargs["message_thread_id"] = thread_id
                        await context.bot.send_document(**kwargs)
                else:
                    await send_status(
                        context.bot, chat_id, thread_id,
                        f"⚠️ ZIP trop lourd ({zip_mb:.1f} MB), envoi vidéo par vidéo…",
                    )
                    for vidx, vp in enumerate(vid_paths, 1):
                        vmb = os.path.getsize(vp) / 1024 / 1024
                        if vmb > 50:
                            logger.warning(f"Vidéo {vp} ignorée ({vmb:.1f} MB > 50 MB)")
                            continue
                        with open(vp, "rb") as vf:
                            kwargs = {
                                "chat_id": chat_id,
                                "video": vf,
                                "caption": f"🎬 @{username} ({vidx}/{len(vid_paths)})",
                                "supports_streaming": True,
                            }
                            if thread_id:
                                kwargs["message_thread_id"] = thread_id
                            await context.bot.send_video(**kwargs)

        total = len(images_meta) + len(videos_meta)
        if total == 0:
            await send_status(
                context.bot, chat_id, thread_id,
                "😕 Aucun post trouvé (profil vide ou privé).",
            )
        else:
            await send_status(
                context.bot, chat_id, thread_id,
                f"✅ Terminé — {len(images_meta)} photo(s) et {len(videos_meta)} vidéo(s) envoyées.",
            )

    except Exception as e:
        logger.exception(f"Erreur pour @{username}")
        await send_status(
            context.bot, chat_id, thread_id,
            f"❌ Erreur inattendue : {e}",
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN manquant dans les variables d'environnement.")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot démarré.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
