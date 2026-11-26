import random
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError

from core.cover import get_cover
from core.tagger import tag_mp3
from core.lyrics import get_lyrics


def _has_lyrics(mp3: Path) -> bool:
    """
    ¿El mp3 ya tiene letra incrustada (un frame USLT con texto)? Se usa para
    decidir si una pista ya descargada está realmente completa o le falta la
    letra y conviene rellenarla sin volver a bajar el audio.
    """
    try:
        tags = ID3(mp3)
    except (ID3NoHeaderError, OSError, Exception):
        return False

    return any(f.text and f.text.strip() for f in tags.getall("USLT"))


# Cuántos resultados de YouTube pedir para elegir el mejor por duración.
SEARCH_RESULTS = 5

# Si el mejor candidato se aleja más de esto (segundos) de la duración
# esperada, avisamos: probablemente sea una versión en vivo, un remix,
# un edit acelerado o directamente la canción equivocada.
DURATION_TOLERANCE = 20

# --- Robustez frente a 403/429 de YouTube ---
#
# YouTube devuelve 403 (Forbidden), 429 (Too Many Requests) o pide
# "confirmar que no eres un bot" de forma intermitente. yt-dlp reintenta a
# nivel HTTP con --retries, pero eso repite SIEMPRE el mismo player_client,
# así que no sortea un bloqueo por cliente/firma. La estrategia robusta es:
#   1) reintentar con backoff exponencial (para 429/ratelimit), y
#   2) rotar el player_client de yt-dlp (para 403/bloqueos de firma/bot).
# Un error no transitorio (vídeo privado, borrado, etc.) falla rápido sin
# malgastar rotaciones.

# Intentos por cada cliente antes de rotar al siguiente.
MAX_ATTEMPTS_PER_CLIENT = 3

# Clientes a rotar en la DESCARGA. None = sin override: yt-dlp elige el
# cliente web (audio puro opus/m4a); ver nota en el comando de descarga.
# tv/ios/mweb/web_safari suelen esquivar bloqueos que afectan al web.
DOWNLOAD_CLIENTS = [None, "tv", "ios", "mweb", "web_safari"]

# Clientes a rotar en la BÚSQUEDA (más ligera; android suele bastar).
SEARCH_CLIENTS = ["android", "web", "ios", "tv"]

# yt-dlp may select tv_downgraded for authenticated YouTube sessions, which can
# fail with "The page needs to be reloaded". Keep its defaults and add the
# embedded client as a fallback for cookie-authenticated requests.
AUTHENTICATED_CLIENTS = ["default,web_embedded"]

# Enfriamiento antes de la segunda pasada sobre las pistas fallidas: si
# fallaron por rate-limit, esperar da margen a que YouTube nos vuelva a servir.
RETRY_PASS_COOLDOWN = 15

# Backoff máximo (segundos) entre reintentos del mismo cliente.
MAX_BACKOFF = 30

# Señales, en la salida de yt-dlp, de un error TRANSITORIO que merece
# reintentar/rotar cliente (en minúsculas).
_TRANSIENT_SIGNS = (
    "http error 403",
    "forbidden",
    "http error 429",
    "too many requests",
    "sign in to confirm",
    "confirm you're not a bot",
    "unable to download",
    "read timed out",
    "connection reset",
    "connection aborted",
    "temporary failure",
    "timed out",
    "the read operation timed out",
    "unable to extract",
)


def _is_transient(text: str) -> bool:
    """¿La salida de yt-dlp indica un fallo transitorio (403/429/bot/red)?"""
    low = text.lower()
    return any(sign in low for sign in _TRANSIENT_SIGNS)


def _run_ytdlp(base_cmd, clients, describe="", attempts_per_client=None):
    """
    Ejecuta yt-dlp rotando `clients` y reintentando con backoff exponencial.

    - base_cmd: comando yt-dlp SIN el `--extractor-args player_client=...`
      (lo añade este helper por cada cliente).
    - clients:  lista de player_client a probar en orden. None = sin override.
    - describe: etiqueta corta para los mensajes ("search"/"download").

    Para en el primer éxito (returncode 0). Ante un error NO transitorio no
    insiste: devuelve enseguida. Devuelve (returncode, salida_combinada).
    """
    attempts = attempts_per_client or MAX_ATTEMPTS_PER_CLIENT
    last_rc, last_out = 1, ""
    label = f" [{describe}]" if describe else ""

    for client in clients:
        cmd = list(base_cmd)
        if client:
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        tag = client or "default"

        for attempt in range(1, attempts + 1):
            result = subprocess.run(cmd, capture_output=True, text=True)
            out = (result.stdout or "") + (result.stderr or "")
            last_rc, last_out = result.returncode, out

            if result.returncode == 0:
                return 0, out

            # Fallo no transitorio (privado, borrado, sin resultados...): no
            # vale la pena rotar clientes ni reintentar, falla rápido.
            if not _is_transient(out):
                return result.returncode, out

            if attempt < attempts:
                # Backoff exponencial con jitter (2^n s), acotado.
                delay = min(2 ** attempt + random.uniform(0, 1.5), MAX_BACKOFF)
                print(
                    f"   retry{label}: bloqueo transitorio (client={tag}), "
                    f"intento {attempt}/{attempts}, espera {delay:.0f}s"
                )
                time.sleep(delay)
            else:
                print(f"   retry{label}: client={tag} agotado, rotando cliente")

    return last_rc, last_out


def _search_candidates(query: str, n: int, cookie_args=None):
    """
    Pide los primeros `n` resultados de YouTube para `query` y devuelve
    una lista de (duración | None, video_id, título), sin descargar.
    """
    base = [
        sys.executable,
        "-m",
        "yt_dlp",
        f"ytsearch{n}:{query}",
        "--flat-playlist",
        "--print", "%(duration)s\t%(id)s\t%(title)s",
        "--no-warnings",
        "--user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    ]

    # Sin sesión, rota clientes/reintenta si YouTube bloquea la búsqueda.
    base.extend(cookie_args or [])
    # Con sesión, yt-dlp elige los clientes compatibles con autenticación.
    clients = AUTHENTICATED_CLIENTS if cookie_args else SEARCH_CLIENTS
    _rc, out = _run_ytdlp(base, clients, describe="search")

    candidates = []
    for line in out.splitlines():
        line = line.strip()
        if "\t" not in line:
            continue

        fields = line.split("\t", 2)
        if len(fields) < 2:
            continue
        dur_str, vid = fields[:2]
        title = fields[2] if len(fields) > 2 else ""
        try:
            dur = float(dur_str)
        except ValueError:
            dur = None

        if vid:
            candidates.append((dur, vid, title))

    return candidates


_VERSION_PENALTIES = {
    "karaoke": 100, "instrumental": 100, "tribute": 100,
    "cover": 80, "8d": 80, "sped up": 80, "slowed": 80,
    "nightcore": 100, "remix": 70, "live": 70, "acoustic": 60,
    "among us": 100,# "lyrics": 12, "lyric video": 12,
}


def _normalized_text(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _pick_best(candidates, target, artist="", title=""):
    """
    Elige el video_id cuya duración más se acerca a `target` (segundos).

    Devuelve (video_id, diff) donde diff es la diferencia en segundos con
    la duración esperada, o None si no se pudo comparar. Sin candidatos,
    devuelve (None, None).
    """
    if not candidates:
        return None, None

    # Sin duración esperada no podemos verificar: primer resultado.
    wanted_title = _normalized_text(title)
    wanted_artist = _normalized_text(artist)
    wanted_words = set(wanted_title.split())
    ranked = []
    for index, candidate in enumerate(candidates):
        dur, vid = candidate[:2]
        candidate_title = candidate[2] if len(candidate) > 2 else ""
        normalized = _normalized_text(candidate_title)
        words = set(normalized.split())
        title_overlap = len(wanted_words & words) / max(1, len(wanted_words))
        artist_match = bool(wanted_artist and wanted_artist in normalized)
        penalty = sum(value for phrase, value in _VERSION_PENALTIES.items()
                      if phrase in normalized and phrase not in wanted_title)
        diff = abs(dur - target) if dur is not None and target is not None else 0
        # Duration is a useful signal; title/version identity dominates it.
        score = (title_overlap * 100) + (25 if artist_match else 0) - penalty
        score -= min(diff, 180) / 6
        ranked.append((-score, diff, index, vid))

    ranked.sort()
    _score, diff, _index, vid = ranked[0]
    return vid, diff if target is not None and any(c[0] is not None for c in candidates) else None


# El buscador de YouTube devuelve CERO resultados para algunas queries
# cortas (p.ej. un título de una sola palabra malsonante como "Puta"): no es
# un 403/429 ni un problema de cliente —rotar player_client o reintentar no
# cambia nada—, la query en sí no da resultados. Añadir un término descriptivo
# la rescata. Probamos varias formulaciones en orden y usamos la primera que
# devuelva candidatos.
"""
Confirma tu edad
Estos resultados pueden no ser apropiados para algunos usuarios.
"""
def _search_queries(artist: str, title: str):
    return [
        f"{artist} - {title} audio",
        f"{artist} {title} official audio",
        f"{artist} {title} letra",
    ]


# Caracteres reservados en FAT32/Windows (el iPod usa FAT). Sin sanear,
# un título con "/" partiría la ruta y crearía subcarpetas fantasma.
_RESERVED = {
    "/": "-",
    "\\": "-",
    ":": " -",
    "*": "",
    "?": "",
    '"': "'",
    "<": "(",
    ">": ")",
    "|": "-",
}


def _safe_filename(name: str) -> str:
    """
    Convierte un título en un nombre de archivo válido y seguro:
    reemplaza caracteres reservados, quita caracteres de control y
    recorta espacios/puntos finales (no permitidos en FAT/Windows).
    """
    name = "".join(_RESERVED.get(c, c) for c in name)
    name = "".join(c for c in name if ord(c) >= 32)
    name = name.strip().rstrip(". ")

    return name or "untitled"


def install_album(data: dict, outdir_base="ipod", force=False,
                  dry_run=False, bitrate=None, lyrics=True,
                  cookies_from_browser=None, cookies_file=None):
    """
    Descarga y etiqueta un álbum. Devuelve un resumen:
        {"ok": [...], "skipped": [...], "failed": [...]}

    - outdir_base: carpeta raíz de salida (se crea outdir_base/<álbum>).
    - force:       vuelve a descargar aunque el mp3 ya exista.
    - dry_run:     no descarga; solo muestra qué se buscaría/elegiría.
    - bitrate:     bitrate de audio (p.ej. "192K"). None = mejor VBR.
    - lyrics:      incrusta letra (USLT) desde LRCLIB y guarda .lrc.
    - cookies_from_browser/cookies_file: autenticación opcional para yt-dlp.
    """

    artist = data["artist"]
    album = data["album"]
    album_artist = data.get("album_artist", artist)
    year = str(data["year"])
    genre = data["genre"]
    tracks = data["tracks"]

    cookie_args = []
    if cookies_from_browser:
        cookie_args = ["--cookies-from-browser", cookies_from_browser]
    elif cookies_file:
        cookie_args = ["--cookies", cookies_file]

    outdir = Path(outdir_base) / _safe_filename(album)

    cover = None
    if not dry_run:
        cover = get_cover(data)
        outdir.mkdir(parents=True, exist_ok=True)

    # Con varios discos, prefijamos el nombre con el disco para ordenar
    # y evitar colisiones (disco 1 pista 1 vs disco 2 pista 1).
    multi_disc = any(t.get("disc_total", 1) > 1 for t in tracks)

    mode = " (dry-run)" if dry_run else ""
    print(f"\n=== Installing {artist} - {album}{mode} ===\n")

    ok, skipped = [], []
    # Pistas que fallaron la descarga, guardadas con su índice para una
    # segunda pasada al final del álbum.
    failed_tracks = []

    def process(i, track, is_retry=False):
        """
        Busca, descarga y etiqueta una pista. Devuelve (status, label) con
        status en {"ok", "skipped", "failed"}. `is_retry` solo cambia los
        mensajes (segunda pasada sobre fallidas).
        """
        title = track["title"]
        track_artists = track.get("artists", [artist])
        artist_str = ", ".join(track_artists)

        # Numeración por disco (con fallback al índice global para cachés
        # viejas o metadatos sin estos campos).
        disc = track.get("disc", 1)
        disc_total = track.get("disc_total", 1)
        track_no = track.get("track_no", i)
        track_total = track.get("track_total", len(tracks))

        # #4: nombre de archivo saneado (evita romper rutas con "/", etc.).
        prefix = f"{disc}-{track_no:02d}" if multi_disc else f"{track_no:02d}"
        label = f"{prefix} - {_safe_filename(title)}"
        mp3 = outdir / f"{label}.mp3"

        head = "retry " if is_retry else ""
        print(f"[{head}{i}/{len(tracks)}] {title}")

        def fetch_lyrics():
            """Busca la letra en LRCLIB (si está activada). (plain, synced)."""
            if not lyrics:
                return None, None
            lyrics_artist = track_artists[0] if track_artists else artist
            # El resto de artistas acreditados (feats) ayudan a la búsqueda
            # libre de LRCLIB para títulos que indexa como "(feat. X)".
            extra_artists = track_artists[1:] if track_artists else []
            plain, synced = get_lyrics(
                lyrics_artist, title, album, track.get("duration_s"),
                extra_artists=extra_artists,
            )
            if synced:
                # Sidecar .lrc sincronizado para reproductores que lo usen.
                (outdir / f"{label}.lrc").write_text(synced, encoding="utf8")
            return plain, synced

        def retag(plain):
            """(Re)escribe los tags del mp3 con la metadata completa + letra."""
            tag_mp3(
                mp3=mp3,
                title=title,
                artist=artist_str,
                album=album,
                album_artist=album_artist,
                year=year,
                genre=genre,
                track=track_no,
                total=track_total,
                cover=cover,
                disc=disc,
                disc_total=disc_total,
                lyrics=plain,
            )

        # #3: reanudar. Una pista solo está "completa" si tiene el audio Y,
        # cuando pedimos letra, también la letra. Si el mp3 ya existe pero le
        # falta la letra, la buscamos y la incrustamos SIN volver a descargar
        # el audio (rellena bibliotecas bajadas antes de tener letras).
        if not force and not dry_run and mp3.exists() and mp3.stat().st_size > 0:
            if not lyrics or _has_lyrics(mp3):
                print("   SKIP (ya descargado)")
                return "skipped", label

            plain, _synced = fetch_lyrics()
            if not plain:
                print("   SKIP (ya descargado; sin letra disponible)")
                return "skipped", label

            retag(plain)
            print("   + lyrics (sin re-descargar audio)")
            return "ok", label

        target = track.get("duration_s")

        # Verificación por duración: en vez de descargar a ciegas el primer
        # resultado, pedimos varios y elegimos el más cercano a la duración
        # que MusicBrainz reporta para esta pista. Si una formulación no
        # devuelve nada (búsqueda de YouTube que ignora ciertos títulos
        # cortos), probamos la siguiente antes de rendirnos.
        queries = _search_queries(artist, title)
        query = queries[0]
        candidates = []
        for q in queries:
            candidates = _search_candidates(q, SEARCH_RESULTS, cookie_args)
            if candidates:
                query = q
                break

        video_id, diff = _pick_best(candidates, target, artist, title)

        if video_id:
            source = f"https://www.youtube.com/watch?v={video_id}"
            if diff is not None and diff > DURATION_TOLERANCE:
                print(
                    f"   WARN: mejor resultado desviado {diff:.0f}s "
                    f"(esperado {target}s) — posible versión incorrecta"
                )
        else:
            print("   WARN: sin metadatos de búsqueda, usando primer resultado")
            source = f"ytsearch1:{query}"

        # #5: dry-run — mostrar el candidato elegido sin descargar ni etiquetar.
        if dry_run:
            if video_id:
                d = f"{diff:.0f}s" if diff is not None else "n/a"
                print(f"   would fetch {source}  (Δdur {d})")
            else:
                print(f"   would fetch first result of: ytsearch1:{query}")
            return "skipped", label

        output = outdir / f"{label}.%(ext)s"

        base_cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            source,
            "-f", "ba/b",
            "-x",
            "--audio-format", "mp3",
            # Sin bitrate: mejor VBR ("0"). Con bitrate: CBR fijo (p.ej.
            # "192K") para controlar el tamaño en el iPod.
            "--audio-quality", bitrate if bitrate else "0",
            "--no-playlist",
            "--retries", "10",
            "--fragment-retries", "10",
            # Espaciado suave entre peticiones para no disparar el rate-limit
            # (429) de YouTube en álbumes largos.
            "--sleep-requests", "1",
            # Nota: el primer cliente es None (sin override). Ese cliente web
            # sí expone formatos "audio only" (opus/m4a); android ya no, por el
            # experimento SABR de YouTube. El runtime de JS (node) resuelve el
            # nsig del cliente web. _run_ytdlp rota a tv/ios/... si hay 403.
            "--user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "--js-runtimes", "node",
            "-o", str(output),
        ]

        # Con --force reescribimos el archivo existente.
        if force:
            base_cmd.append("--force-overwrites")

        # Con sesión, deja que yt-dlp escoja clientes autenticados; sin ella,
        # mantiene la rotación de clientes y reintentos ante bloqueos.
        base_cmd.extend(cookie_args)
        clients = AUTHENTICATED_CLIENTS if cookie_args else DOWNLOAD_CLIENTS
        rc, out = _run_ytdlp(base_cmd, clients, describe="download")

        if rc != 0 or not mp3.exists():
            print("   FAILED DOWNLOAD")
            # Última línea de error de yt-dlp, útil para diagnosticar.
            err = [ln for ln in out.splitlines() if ln.strip().lower().startswith("error")]
            if err:
                print(f"   {err[-1].strip()}")
            return "failed", label

        # Letra (opcional). Nunca hace fallar la pista: si no hay, seguimos.
        plain, _synced = fetch_lyrics()
        if plain:
            print("   + lyrics")

        retag(plain)

        print("   OK")
        return "ok", label

    for i, track in enumerate(tracks, start=1):
        status, label = process(i, track)
        if status == "ok":
            ok.append(label)
        elif status == "skipped":
            skipped.append(label)
        else:
            failed_tracks.append((i, track, label))

    # Segunda pasada sobre las pistas que fallaron la descarga. Un fallo suele
    # deberse a un 403/429 puntual; tras un enfriamiento y volviendo a rotar
    # clientes, muchas se recuperan. Solo se hace una vez, en modo real.
    if failed_tracks and not dry_run:
        print(
            f"\n--- Retrying {len(failed_tracks)} failed track(s) "
            f"after {RETRY_PASS_COOLDOWN}s cooldown ---\n"
        )
        time.sleep(RETRY_PASS_COOLDOWN)

        still_failed = []
        for i, track, _label in failed_tracks:
            status, label = process(i, track, is_retry=True)
            if status == "ok":
                ok.append(label)
            else:
                still_failed.append(label)
        failed = still_failed
    else:
        failed = [label for _i, _t, label in failed_tracks]

    # #4: resumen final — nunca terminar en silencio con pistas faltantes.
    if dry_run:
        print(f"\nDry-run for '{album}': {len(tracks)} tracks previewed.")
    else:
        print(
            f"\nSummary for '{album}': "
            f"{len(ok)} ok, {len(skipped)} skipped, {len(failed)} failed."
        )
        if failed:
            print("Failed tracks:")
            for t in failed:
                print(f"   - {t}")

    return {"ok": ok, "skipped": skipped, "failed": failed}
