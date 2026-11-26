from io import BytesIO

import requests
from PIL import Image, UnidentifiedImageError


def _download_cover(url):
    """Download and normalize a CAA image, returning None for unusable art."""
    try:
        response = requests.get(url, timeout=15)
        if response.status_code != 200:
            return None

        with Image.open(BytesIO(response.content)) as source:
            image = source.convert("RGB")

        output = BytesIO()
        image.save(output, format="JPEG", quality=90)
        return output.getvalue()
    except (requests.RequestException, UnidentifiedImageError, OSError, ValueError):
        return None


def get_cover(data):
    """Use the canonical release-group front, then the selected release front."""
    urls = []
    group_mbid = data.get("musicbrainz_release_group_id")
    release_mbid = data.get("musicbrainz_release_id")

    if group_mbid:
        urls.append(f"https://coverartarchive.org/release-group/{group_mbid}/front-500")
    if release_mbid:
        urls.append(f"https://coverartarchive.org/release/{release_mbid}/front-500")

    for url in urls:
        cover = _download_cover(url)
        if cover:
            return cover

    return None
