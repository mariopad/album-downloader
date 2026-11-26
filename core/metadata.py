from __future__ import annotations

from typing import Dict, List
import re
import musicbrainzngs

musicbrainzngs.set_useragent(
    "musicdl",
    "1.0",
    "https://github.com/yourname/musicdl",
)


_EDITION_MARKERS = (
    "deluxe", "expanded", "anniversary", "bonus tracks", "bonus track",
    "special edition", "collector's edition", "collector edition",
)


def _release_score(release: dict, wanted_artist: str, wanted_album: str) -> int:
    score = 0

    #
    # Artista (lo más importante)
    #

    artist_credit = (
        release.get("artist-credit", [{}])[0]
        .get("artist", {})
        .get("name", "")
    ).casefold()

    wanted = wanted_artist.casefold()

    if artist_credit == wanted:
        score += 1000
    elif wanted in artist_credit:
        score += 300
    else:
        score -= 1000

    #
    # Album
    #

    title = re.sub(r"[^\w]+", " ", release.get("title", "").casefold()).strip()
    wanted_title = re.sub(r"[^\w]+", " ", wanted_album.casefold()).strip()

    if title == wanted_title:
        score += 500
    elif wanted_title in title:
        score += 100

    #
    # Tipo de release
    #

    primary = (
        release.get("release-group", {})
        .get("primary-type")
    )

    match primary:
        case "Album":
            score += 500
        case "EP":
            score += 200
        case "Single":
            score -= 1000

    #
    # Estado
    #

    if release.get("status") == "Official":
        score += 300

    #
    # Número de discos
    #

    media = release.get("medium-list", [])

    # if len(media) == 1:
    #     score += 100
    # else:
    #     score -= 300

    #
    # Una edición explí­citamente deluxe/expandida pierde frente a la estándar.
    if any(marker in title and marker not in wanted_title
           for marker in _EDITION_MARKERS):
        score -= 350

    # Formato y paí­s no deciden por encima del orden cronológico;
    # EE. UU. se usa solo como desempate más abajo.

    formats = {
        m.get("format")
        for m in media
    }

    # El formato no es una señal fiable de que el contenido sea el original.

    #
    # País
    #

    country = release.get("country")

    # El paí­s se desempata en _release_sort_key.

    #
    # Fecha
    # Prefiere la edición más antigua.
    #

    # date = release.get("date")

    # if date:
    #     try:
    #         year = int(date[:4])
    #         score += (2026 - year) * 10
    #     except Exception:
    #         pass

    return score


def _sort_releases(releases: List[dict], wanted_artist: str,
                   wanted_album: str) -> List[dict]:
    """Prioriza la ediciÃ³n estÃ¡ndar mÃ¡s antigua; EE. UU. rompe empates."""
    counts = sorted(n for n in (_medium_track_count(r) for r in releases) if n)
    typical_count = counts[len(counts) // 2] if counts else None

    def key(release):
        count = _medium_track_count(release)
        group = release.get("release-group", {})
        date = release.get("date") or group.get("first-release-date") or "9999"
        # Invertimos la fecha alfabÃ©ticamente para que la mÃ¡s antigua gane
        # con reverse=True; YYYY-MM-DD ordena cronolÃ³gicamente.
        old_date_first = tuple(-ord(c) for c in date)
        track_fit = -abs(count - typical_count) if count and typical_count else 0
        us_tiebreak = 1 if release.get("country") == "US" else 0
        return (
            _release_score(release, wanted_artist, wanted_album),
            old_date_first,
            track_fit,
            us_tiebreak,
        )

    return sorted(releases, key=key, reverse=True)


def _choose_release(releases: List[dict], wanted_artist: str, wanted_album: str) -> dict:
    if not releases:
        raise RuntimeError("No releases reaturned by MusicBrainz.")

    releases = _sort_releases(releases, wanted_artist, wanted_album)

    return releases[0]


def _parse_artist_credit(artist_credit) -> List[str]:
    """
    Convierte MusicBrainz artist-credit en lista limpia de artistas.
    """
    artists = []

    for part in artist_credit:
        if isinstance(part, dict) and "artist" in part:
            name = part["artist"]["name"]
            if name:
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
