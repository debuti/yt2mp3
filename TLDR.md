**yt2mp3** — bot de Telegram que baja audio o vídeo de YouTube en calidad original (sin recomprimir).

- **Entrada**: le mandas enlaces (vídeos o playlists) y/o vigila una playlist tuya de «entrada»; lo bajado pasa a la de «historial».
- **Destino** (se elige en /start): el propio chat, Dropbox, Google Drive o una carpeta local (solo admin).
- **Opciones**: audio o vídeo, subcarpeta por año y nombre de archivo con plantilla.
- **Tags**: identifica cada canción con AcoustID/MusicBrainz (artista, álbum, año, pista, portada) y, si no la encuentra, usa los datos de YouTube.
- Corre en este contenedor (`.tg-service`), con yt-dlp, que se actualiza solo.
