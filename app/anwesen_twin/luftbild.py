"""Luftbild (Satellitenbild der Umgebung) als realer Bodenteppich.

Quellen:
  esri   — Esri World Imagery Kacheln (kostenlos, kein Key, Attribution nötig)
  google — Google Static Maps (braucht bezahlten API-Key, in den Einstellungen)

Privacy: Der Abruf schickt die Koordinaten an den Karten-Dienst — passiert nur
auf ausdrückliche Nutzer-Aktion. Das Bild wird lokal unter media/ gespeichert;
in der Spec/dem Export gibt es KEINE Koordinaten, nur das Bild selbst.

Geometrie: Kacheln sind slippy-map-konform (Web-Mercator), Bild ist exakt
Nord-oben ausgerichtet → passt direkt zu +x = Ost, −z = Nord.
"""
from __future__ import annotations

import asyncio
import io
import math
import uuid

import httpx
from PIL import Image

KACHEL_GROESSE = 256
ZOOM = 18
RASTER = 3  # 3×3 Kacheln um die Zielkachel
GOOGLE_GROESSE = 640  # Free-Tier-Limit von Google Static Maps (768 wird abgelehnt!)

ESRI_KACHEL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
GOOGLE_STATIC = "https://maps.googleapis.com/maps/api/staticmap"


def _tile_float(lat: float, lon: float, zoom: int = ZOOM) -> tuple[float, float]:
    """lat/lon → gebrochene Slippy-Map-Koordinaten (Web-Mercator)."""
    n = 2 ** zoom
    x = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    return x, y


def tile_xy(lat: float, lon: float, zoom: int = ZOOM) -> tuple[int, int]:
    """lat/lon → Slippy-Map-Kachelkoordinaten (Web-Mercator)."""
    fx, fy = _tile_float(lat, lon, zoom)
    n = 2 ** zoom
    return int(fx % n), int(min(max(fy, 0), n - 1))


def meter_pro_pixel(lat: float, zoom: int = ZOOM) -> float:
    """Web-Mercator: Meter pro Pixel auf diesem Breitengrad."""
    return 156543.03392 * math.cos(math.radians(lat)) / (2 ** zoom)


def mosaik_mitte(lat: float, lon: float, zoom: int = ZOOM) -> tuple[tuple[float, float], tuple[float, float]]:
    """Pixelposition des Punkts im 3×3-Mosaik und Versatz der Mosaikmitte in Metern.

    Rückgabe: ((px, py), (dx_m, dz_m)) — Versatz = Bildmitte relativ zum GPS-Punkt
    in lokalen Metern (+x Ost, +z Süd). Bei exakt zentriertem Punkt = (0, 0).
    """
    fx, fy = _tile_float(lat, lon, zoom)
    n = 2 ** zoom
    tx, ty = int(fx) % n, int(min(max(fy, 0), n - 1))
    halbe = RASTER // 2
    px = (fx - (tx - halbe)) * KACHEL_GROESSE
    py = (fy - (ty - halbe)) * KACHEL_GROESSE
    zentrum_px = KACHEL_GROESSE * RASTER / 2
    mpp = meter_pro_pixel(lat, zoom)
    return (px, py), ((zentrum_px - px) * mpp, (zentrum_px - py) * mpp)


async def hole_luftbild(
    lat: float,
    lon: float,
    quelle: str = "esri",
    google_key: str = "",
) -> tuple[bytes, float, tuple[float, float]]:
    """Lädt das Satellitenbild um den Punkt.

    Rückgabe: (JPEG-Bytes, Bildbreite in Metern, Mittelpunkt-Versatz in Metern).
    Der Versatz gibt an, wo die Bildmittelachel relativ zum GPS-Punkt (vor der
    Zentrierung) in lokalen Metern liegt (+x Ost, +z Süd) — bei Google exakt 0,
    bei Esri die Kachel-Restzentrierung (sonst bis ~46 m Versatz möglich).
    """
    mpp = meter_pro_pixel(lat)
    mitte = (0.0, 0.0)
    if quelle == "google":
        if not google_key:
            raise ValueError("Google-Maps-Key fehlt (Einstellungen)")
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(GOOGLE_STATIC, params={
                "center": f"{lat},{lon}",
                "zoom": ZOOM,
                "size": f"{GOOGLE_GROESSE}x{GOOGLE_GROESSE}",
                "maptype": "satellite",
                "key": google_key,
            })
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content)).convert("RGB")
    elif quelle == "esri":
        fx, fy = _tile_float(lat, lon)
        tx, ty = int(fx) % (2 ** ZOOM), int(min(max(fy, 0), 2 ** ZOOM - 1))
        halbe = RASTER // 2
        _, mitte = mosaik_mitte(lat, lon)
        stich = Image.new("RGB", (KACHEL_GROESSE * RASTER, KACHEL_GROESSE * RASTER))
        n = 2 ** ZOOM

        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "AnwesenTwin/0.2"}) as client:
            async def _kachel(dx: int, dy: int):
                # x am Datum umbrechen (Datumsgrenze), y an den Polen klemmen
                kx = (tx + dx) % n
                ky = min(max(ty + dy, 0), n - 1)
                r = await client.get(ESRI_KACHEL.format(z=ZOOM, y=ky, x=kx))
                r.raise_for_status()
                return dx, dy, Image.open(io.BytesIO(r.content)).convert("RGB")

            for dx, dy, kachel in await asyncio.gather(*(
                _kachel(dx, dy) for dy in range(-halbe, halbe + 1) for dx in range(-halbe, halbe + 1)
            )):
                stich.paste(kachel, ((dx + halbe) * KACHEL_GROESSE, (dy + halbe) * KACHEL_GROESSE))
        img = stich
    else:
        raise ValueError(f"Unbekannte Luftbild-Quelle: {quelle}")

    laenge_m = img.width * mpp
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue(), laenge_m, mitte


def speichere_luftbild(media_dir, projekt_id: int, daten: bytes) -> str:
    """Bild lokal ablegen → Dateiname (mit Projekt-Präfix, damit Projekt-Löschung mit räumt)."""
    name = f"{projekt_id}_luftbild_{uuid.uuid4().hex[:8]}.jpg"
    (media_dir / name).write_bytes(daten)
    return name
