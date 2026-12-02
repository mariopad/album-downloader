import re
import subprocess
import sys
import time
import random
import unicodedata
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError

from core.cover import get_cover
from core.lyrics import get_lyrics
from core.tagger import tag_mp3


###########################################################################
# Robustez frente a 403/429 de YouTube 
###########################################################################
# YouTube devuelve 403 (Forbidden), 429 (Too Many Requests) de forma
# intermitente. yt-dlp reintenta nivel HTTP con --retries, pero eso repite
# SIEMPRE el mismo player_client.
# La estrategia robusta es:
#   1) reintentar con backoff exponencial (para 429/ratelimit), y
#   2) rotar el player_client de yt-dlp (para 403/bloqueos de firma/bot).
# Error no transitorio (vídeo privado, borrado, etc.) falla rápido.


SEARCH_RESULTS = 5

# Intentos por cada cliente antes de rotar al siguiente
MAX_ATTEMPTS_PER_CLIENT = 3

# Clientes a rotar en la DESCARGA
DOWNLOAD_CLIENTS = [None, "tv", "ios", "mweb", "web_safari"]

# Clientes a rotar
SEARCH_CLIENTS = ["android", "web", "ios", "tv"]

# Enfriamiento antes de la segunda pasada sobre pistas fallidas
RETRY_PASS_COOLDOWN = 15

# Backoff máximo (segundos) entre reintentos del mismo cliente
MAX_BACKOFF = 30

# Señales de un error transitorio en la salida de yt-dlp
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


def _has_lyrics(mp3: Path) -> bool:
    """
    Comprueba si el mp3 tiene lyrics ya descargadas.

    Args:
        mp3: ruta del mp3

    Returns:
        True si existe al menos un frame ULT con atributo text no vacio.
        False si no existe frame valido o si ocurre error al leer los metadatos.

    Raises:
        OSError: si ocurre error al abrir el archivo mp3.
        ID3NoHeaderError: si el mp3 no tiene cabecera ID3.
    """
    try:
        tags = ID3(mp3)
    except (ID3NoHeaderError, OSError):
        return False

    return any(f.text and f.text.strip() for f in tags.getall("USLT"))


def _is_transient(text: str) -> bool:
    """
    Comprueba si el texto contiene alguna de las señales de error transitorio.

    Args:
        text: texto a comprobar
    
    Returns:
        True si contiene alguna señal de error transitorio.
        False en caso contrario.
    """
    low = text.lower()
    return any(sign in low for sign in _TRANSIENT_SIGNS)


def _run_ytdlp(
    base_cmd: list[str],
    clients: list[str | None],
    describe: str = "",
    attempts_per_client: int | None = None,
) -> tuple[int, str]:
    """Ejecuta yt-dlp rotando `clients` y reintentando con backoff exponencial.

    fail-fast si el error no es transitorio, e.g., video privado.

    Args:
        base_cmd: argumentos base de yt-dlp.
        clients: lista ordenada de player_client a probar.
            Un elemento None indica usar el cliente por defecto de yt-dlp.
        describe: etiqueta corta para los logs de consola ("search"/"download").
        attempts_per_client: número de intentos por cliente. Si es None, usa
            MAX_ATTEMPTS_PER_CLIENT.

    Returns:
        Tupla (returncode, salida_combinada) de la ejecución de yt-dlp.
    """
    attempts = (
        MAX_ATTEMPTS_PER_CLIENT
        if attempts_per_client is None
        else attempts_per_client
    )
    last_rc, last_out = 1, ""
    label = f" [{describe}]" if describe else ""

    for client in clients:
        cmd = list(base_cmd)
        if client:
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        tag = client or "default"

        for attempt in range(1, attempts + 1):
            result = subprocess.run(cmd, check=False, capture_output=True, text=True)
            out = (result.stdout or "") + (result.stderr or "")
            last_rc, last_out = result.returncode, out

            if result.returncode == 0:
                return 0, out

            # Fallo no transitorio (privado, borrado, sin resultados...)
            # No vale la pena rotar clientes ni reintentar, falla rápido.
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


def _search_candidates(query: str, n: int) -> list[tuple[float | None, str, str]]:
    """Busca metadatos de los primeros `n` vídeos en YouTube sin descargarlos.

    Args:
        query: términos de búsqueda.
        n: número máximo de resultados a devolver.

    Returns:
        Lista de tuplas (duración | None, video_id, título) de los primeros.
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

    clients = SEARCH_CLIENTS
    _rc, out = _run_ytdlp(base, clients, describe="search")

    candidates = []
    for line in out.splitlines():
        line = line.strip()
        if "\t" not in line:
            continue

        fields = line.split("\t", 2)
        dur_str, vid = fields[:2]
        title = fields[2] if len(fields) > 2 else ""
        try:
            dur = float(dur_str)
        except ValueError:
            dur = None

        if vid:
            candidates.append({
                "duration": dur,
                "id": vid,
                "title": title,
            })

    return candidates


def _normalized_text(value: str) -> str:
    """Normaliza cadenas de texto para comparación.

    ac/dc -> ac dc
    beyoncé -> beyonce

    Args:
        value: cadena a normalizar
    
    Returns:
        cadena normalizada
    """
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _pick_best(
        candidates: list,
        target: float | None,
        artist: str = "",
        title: str = ""
    ) -> tuple[dict | None, float | None]:
    """Elige el candidato mas adecuado segun artista, titulo y popularidad.

    Args:
        candidates: lista de diccionarios con metadatos de candidatos.
        target: duración esperada en segundos, o None si no se conoce.
        artist: nombre del artista.
        title: título de la pista.

    Returns:
        Tupla (candidato, diferencia_duracion, None) donde:
            candidato: diccionario del candidato elegido, o None si no hay ninguno válido.
            diferencia_duracion: diferencia absoluta entre la duración del candidato y la duración esperada, o None si no se conoce la duración esperada o del candidato.
    """

    def normalize(value):
        return set(_normalized_text(value).split())

    aliases = {
        "ye": ["kanye west", "kanye", "ye"],
    }

    artist_key = _normalized_text(artist)
    artist_names = aliases.get(artist_key, [artist])

    artist_variants = [normalize(name) for name in artist_names]
    title_words = normalize(title)

    valid = []

    for candidate in candidates:
        candidate_words = normalize(candidate.get("title", ""))

        # Artista obligatorio
        if not any(words.issubset(candidate_words) for words in artist_variants):
            continue

        # Título obligatorio
        if not title_words.issubset(candidate_words):
            continue

        # # Duración obligatoria si conocemos la duración esperada
        # duration = candidate.get("duration")
        # if target and duration:
        #     diff = abs(duration - target)
        #     if diff > max(15, target * 0.05):
        #         continue

        valid.append(candidate)

    if not valid:
        return None, None

    # YouTube ya ordena por relevancia; entre los válidos,
    # priorizamos visualizaciones.
    best = max(
        valid,
        key=lambda c: c.get("view_count") or 0
    )

    diff = (
        abs(best["duration"] - target)
        if best.get("duration") and target
        else None
    )

    return best, diff


def _search_queries(artist: str, title: str, album: str) -> list[str]:
    """Genera lista de queries a partir de metadatos.

    Args:
        artist: nombre del artista.
        title: título de la pista.
        album: nombre del álbum.

    Returns:
        Lista de queries a usar en la búsqueda de YouTube.
    """
    return [
        f"{artist} - {title} {album}",
    ]


def _safe_filename(name: str) -> str:
    """Convierte un nombre de archivo a una forma segura para FAT32/Windows.

    Args:
        name: nombre de archivo original
    
    Returns:
        nombre de archivo seguro, sin caracteres reservados ni espacios finales.
    """
    name = "".join(_RESERVED.get(c, c) for c in name)
    name = "".join(c for c in name if ord(c) >= 32)
    name = name.strip().rstrip(". ")

    return name or "untitled"


def install_album(data: dict, outdir_base="ipod", force=False,
                  dry_run=False, bitrate=None, lyrics=True,
                  cookies_from_browser=None, cookies_file=None):
    """Descarga y etiqueta un álbum. Devuelve un resumen:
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
        queries = _search_queries(artist, title, album)
        query = queries[0]
        candidates = []
        for q in queries:
            candidates = _search_candidates(q, SEARCH_RESULTS)
            if candidates:
                query = q
                break

        best, diff = _pick_best(candidates, target, artist, title)

        if best:
            video_id = best["id"]
            source = f"https://www.youtube.com/watch?v={video_id}"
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

        clients = DOWNLOAD_CLIENTS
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