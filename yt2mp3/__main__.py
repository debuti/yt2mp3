import logging
import sys

from . import settings as settings_mod
from .bot import YtBot
from .store import Store


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    s = settings_mod.load()
    if not s.telegram_token:
        sys.exit("Falta TELEGRAM_TOKEN (en .env)")
    if not s.admin_ids:
        logging.warning("ADMIN_IDS vacío: nadie podrá usar el bot; escríbele y te dirá tu ID")
    if not s.ffmpeg:
        logging.warning("ffmpeg no encontrado: sin tags/portada y vídeo en baja calidad")
    YtBot(s, Store(s.data_dir)).run()


if __name__ == "__main__":
    main()
