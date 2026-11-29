from __future__ import annotations

from typing import Dict, List
import re
import musicbrainzngs
import unicodedata
import re

musicbrainzngs.set_useragent(
    "musicdl",
    "1.0",
    "https://github.com/yourname/musicdl",
)


_EDITION_MARKERS = (
    "deluxe", "expanded", "anniversary", "bonus tracks", "bonus track",
    "special edition", "collector's edition", "collector edition",
)


def _normalize_name(name: str) -> str:
    """
    Normaliza nombres de artistas y álbumes para comparaciones.

    - Ignora mayúsculas y minúsculas.
    - Elimina acentos.
    - Normaliza diferencias de puntuación.
    - Sustituye espacios repetidos por uno solo.
    """
    if not name:
        return ""
    
    # Minus
    name = name.casefold()

    # Eliminar acentos
    name = unicodedata.normalize("NFKD", name)
    name = "".join(
        char for char in name
        if not unicodedata.combining(char)
    )

    # Sustituir puntuacion y simbolos por espacios
    name = re.sub(r"[^\w\s]", " ", name)

    # Normalizar espacios
    name = re.sub(r"\s+", " ", name).strip()

    return name



def _release_score(
    release: dict,
    wanted_artist: str,
    wanted_album: str,
) -> int:
    """
    Evalúa cuánto se ajusta un release a la búsqueda.

    Prioriza:
    - Artista correcto.
    - Título exacto.
    - Álbum frente a single o EP.
    - Publicación oficial.
    - Edición estándar frente a reediciones especiales.
    """

    score = 0

    # Artista
    artist_credit = release.get("artist-credit", [])

    release_artists = _parse_artist_credit(artist_credit)

    normalized_wanted_artist = _normalize_name(wanted_artist)
    normalized_artists = [
        _normalize_name(name) for name in release_artists
    ]

    if normalized_wanted_artist in normalized_artists:
        score += 1000
    elif any(
        normalized_wanted_artist in artist
        for artist in normalized_artists
    ):
        score += 300
    else:
        score -= 2000

    # Título
    title = _normalize_name(release.get("title", ""))
    wanted_title = _normalize_name(wanted_album)

    if title == wanted_title:
        score += 1000
    elif wanted_title and wanted_title in title:
        score += 300
    else:
        score -= 1000

    # Tipo de publicación
    release_group = release.get("release-group", {})
    primary_type = release_group.get("primary-type")

    if primary_type == "Album":
        score += 500
    elif primary_type == "EP":
        score -= 200
    elif primary_type == "Single":
        score -= 1000

    # Tipos secundarios
    secondary_types = {
        value.casefold()
        for value in release_group.get("secondary-type-list", [])
        if isinstance(value, str)
    }

    if "compilation" in secondary_types:
        score -= 150

    if "live" in secondary_types:
        score -= 150

    # Estado
    if release.get("status") == "Official":
        score += 200
    elif release.get("status") == "Bootleg":
        score -= 1000

    # Ediciones especiales
    edition_markers = (
        "deluxe",
        "expanded",
        "anniversary",
        "bonus tracks",
        "bonus track",
        "special edition",
        "collector's edition",
        "collector edition",
        "remastered",
    )

    normalized_markers = {
        _normalize_name(marker)
        for marker in edition_markers
    }

    if any(
        marker in title
        for marker in normalized_markers
        if marker not in wanted_title
    ):
        score -= 300

    return score


def _sort_releases(
    releases: List[dict],
    wanted_artist: str,
    wanted_album: str,
) -> List[dict]:

    def sort_key(release):
        score = _release_score(
            release,
            wanted_artist,
            wanted_album,
        )

        # Preferimos fechas antiguas cuando la puntuación es igual.
        date = release.get("date") or ""
        date_match = re.fullmatch(
            r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?",
            date,
        )

        if date_match:
            year = int(date_match.group(1))
            month = int(date_match.group(2) or 1)
            day = int(date_match.group(3) or 1)
            date_key = (year, month, day)
        else:
            date_key = (9999, 12, 31)

        title = _normalize_name(release.get("title", ""))
        wanted_title = _normalize_name(wanted_album)

        edition_markers = (
            "deluxe",
            "expanded",
            "anniversary",
            "bonus tracks",
            "bonus track",
            "special edition",
            "collector's edition",
            "collector edition",
        )

        special_edition = any(
            _normalize_name(marker) in title
            and _normalize_name(marker) not in wanted_title
            for marker in edition_markers
        )

        return (
            -score,                  # Mayor puntuación primero
            special_edition,         # Edición estándar primero
            date_key,                # Fecha más antigua primero
            release.get("id", ""),   # Desempate determinista
        )

    return sorted(releases, key=sort_key)


def _choose_release(
    releases: List[dict],
    wanted_artist: str,
    wanted_album: str,
) -> dict:

    if not releases:
        raise RuntimeError(
            "MusicBrainz returned no releases for this album."
        )

    normalized_artist = _normalize_name(wanted_artist)
    normalized_album = _normalize_name(wanted_album)

    valid_releases = []

    for release in releases:
        # Comprobar el título del álbum.
        release_title = _normalize_name(
            release.get("title", "")
        )

        if release_title != normalized_album:
            continue

        # Comprobar el artista acreditado.
        artist_credit = release.get("artist-credit", [])
        release_artists = _parse_artist_credit(artist_credit)

        normalized_artists = [
            _normalize_name(artist)
            for artist in release_artists
        ]

        if normalized_artist not in normalized_artists:
            continue

        # No seleccionar sencillos como si fueran álbumes.
        release_group = release.get("release-group", {})
        primary_type = release_group.get("primary-type")

        if primary_type == "Single":
            continue

        valid_releases.append(release)

    if not valid_releases:
        raise RuntimeError(
            f"No reliable MusicBrainz release found for "
            f"'{wanted_artist} - {wanted_album}'. "
            "Try specifying a release ID."
        )

    sorted_releases = _sort_releases(
        valid_releases,
        wanted_artist,
        wanted_album,
    )

    return sorted_releases[0]


def _parse_artist_credit(artist_credit) -> List[str]:
    """
    Convierte MusicBrainz artist-credit en una lista limpia de artistas.

    Soporta:
    - Artistas individuales.
    - Colaboraciones.
    - Créditos compuestos.
    - Elementos de texto entre artistas.
    """
    if not isinstance(artist_credit, list):
        return []

    artists = []

    for part in artist_credit:
        if not isinstance(part, dict):
            continue

        artist = part.get("artist", {})
        if not isinstance(artist, dict):
            continue

        name = artist.get("name", "").strip()

        if name and name not in artists:
            artists.append(name)

    return artists


def _medium_track_count(release: dict) -> int:
    """Suma de pistas de todos los discos de un release de búsqueda."""
    total = 0
    for m in release.get("medium-list", []):
        try:
            total += int(m.get("track-count", 0) or 0)
        except (TypeError, ValueError):
            pass
    return total


def list_releases(artist: str, album: str, limit: int = 25) -> List[Dict]:
    """
    Devuelve los releases candidatos (ediciones) de un álbum, ya ordenados
    igual que los elegiría `fetch_album`: el primero es el que se usaría por
    defecto. Cada entrada trae lo justo para distinguir una edición de otra
    (fecha, nº de pistas, formato, país) y su release-id de MusicBrainz, que
    se puede pasar a `--release-id` para fijar esa edición concreta.
    """
    search = musicbrainzngs.search_releases(
        artist=artist,
        release=album,
        limit=limit,
    )

    releases = search.get("release-list", [])

    ordered = _sort_releases(releases, artist, album)

    out = []
    for r in ordered:
        formats = "/".join(
            sorted({m.get("format") or "?" for m in r.get("medium-list", [])})
        ) or "?"
        ac = (
            r.get("artist-credit", [{}])[0]
            .get("artist", {})
            .get("name", "")
        )
        out.append({
            "id": r["id"],
            "date": r.get("date", "") or "",
            "tracks": _medium_track_count(r),
            "format": formats,
            "country": r.get("country") or "??",
            "status": r.get("status") or "",
            "artist": ac,
            "title": r.get("title", ""),
        })

    return out


def fetch_album(artist: str, album: str, release_id: str = None) -> Dict:
    # Con release_id fijamos la edición exacta y saltamos la búsqueda/scoring.
    # Útil cuando el "mejor" release por defecto no es el que quieres (p.ej.
    # una reedición con bonus tracks en vez del álbum original).
    if release_id:
        mbid = release_id
    else:
        search = musicbrainzngs.search_releases(
            artist=artist,
            release=album,
            limit=25,
        )

        releases = search.get("release-list", [])

        if not releases:
            raise RuntimeError(f"No se encontró '{album}' de '{artist}'.")

        release = _choose_release(releases, artist, album)
        mbid = release["id"]

    details = musicbrainzngs.get_release_by_id(
        mbid,
        includes=[
            "artists",
            "artist-credits",
            "recordings",
            "release-groups",
        ],
    )["release"]

    artist_credit = details.get("artist-credit", [])

    # ✅ FIX CRÍTICO: album artist correcto (NO concatenado)
    album_artist = (
        artist_credit[0]["artist"]["name"]
        if artist_credit and isinstance(artist_credit[0], dict)
        else artist
    )

    release_date = details.get("date", "")
    year = int(release_date[:4]) if release_date else None

    # Genre
    genre = "Unknown"

    rg_id = details.get("release-group", {}).get("id")
    if rg_id:
        rg = musicbrainzngs.get_release_group_by_id(
            rg_id,
            includes=["tags"]
        )["release-group"]

        tags = rg.get("tag-list", [])

        valid = [
            t for t in tags
            if t.get("name")
            and int(t.get("count", 0)) > 0
            and t["name"].lower() not in {"seen live", "favorites", "all"}
        ]

        if valid:
            genre = max(valid, key=lambda t: int(t["count"]))["name"].title()

    tracks = []

    mediums = details.get("medium-list", [])
    disc_total = len(mediums)

    for m_index, medium in enumerate(mediums, start=1):

        # Número de disco (1-indexado). Usamos "position" si viene.
        try:
            disc_no = int(medium.get("position", m_index))
        except (TypeError, ValueError):
            disc_no = m_index

        track_list = medium.get("track-list", [])
        track_total = len(track_list)

        for t_index, track in enumerate(track_list, start=1):

            recording = track.get("recording", {})

            credits = recording.get(
                "artist-credit",
                artist_credit
            )

            artists = _parse_artist_credit(credits)

            # Duración esperada (para verificar el resultado de YouTube).
            # MusicBrainz devuelve la longitud en milisegundos.
            length_ms = recording.get("length") or track.get("length")
            try:
                duration_s = round(int(length_ms) / 1000) if length_ms else None
            except (TypeError, ValueError):
                duration_s = None

            # Número de pista dentro del disco.
            try:
                track_no = int(track.get("position", t_index))
            except (TypeError, ValueError):
                track_no = t_index

            tracks.append({
                "title": recording.get("title", ""),
                "artists": artists,
                "duration_s": duration_s,
                "disc": disc_no,
                "disc_total": disc_total,
                "track_no": track_no,
                "track_total": track_total,
            })

    return {
        "artist": artist,
        "album": details.get("title", album),
        "album_artist": album_artist,
        "year": year,
        "genre": genre,
        "musicbrainz_release_id": mbid,
        "musicbrainz_release_group_id": rg_id,
        "tracks": tracks,
    }
