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
RASTER = 5  # 5×5 Kacheln laden, daraus das 768er-Fenster exakt um (lat, lon) schneiden
FENSTER = KACHEL_GROESSE * 3  # 768 px Ergebnisbild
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


def mosaik_fenster(lat: float, lon: float, zoom: int = ZOOM) -> tuple[tuple[int, int], tuple[int, int]]:
    """Ausschnitt-Fenster fürs 5×5-Mosaik: ((start_tx, start_ty), (crop_left, crop_top)).

    Das 768er-Ergebnisbild wird so geschnitten, dass (lat, lon) exakt in der
    Bildmitte liegt (Restfehler < 0.5 px) — die Abdeckung ist damit in alle
    Richtungen symmetrisch (±384 px), egal wo der Punkt in seiner Kachel sitzt.
    """
    fx, fy = _tile_float(lat, lon, zoom)
    n = 2 ** zoom
    tx, ty = int(fx) % n, int(min(max(fy, 0), n - 1))
    halbe = RASTER // 2
    start_x, start_y = tx - halbe, ty - halbe
    px = (fx - start_x) * KACHEL_GROESSE
    py = (fy - start_y) * KACHEL_GROESSE
    left = int(round(px - FENSTER / 2))
    top = int(round(py - FENSTER / 2))
    # Fenster muss komplett im 5×5-Mosaik liegen (px,py ∈ [512,768) → left/top ∈ [128,384])
    left = min(max(left, 0), KACHEL_GROESSE * RASTER - FENSTER)
    top = min(max(top, 0), KACHEL_GROESSE * RASTER - FENSTER)
    return (start_x, start_y), (left, top)


async def hole_luftbild(
    lat: float,
    lon: float,
    quelle: str = "esri",
    google_key: str = "",
) -> tuple[bytes, float, tuple[float, float]]:
    """Lädt das Satellitenbild um den Punkt.

    Rückgabe: (JPEG-Bytes, Bildbreite in Metern, Mittelpunkt-Versatz in Metern).
    Beide Quellen liefern ein exakt auf (lat, lon) zentriertes Bild → Versatz ~0
    (Google nativ, Esri per Fenster-Schnitt aus dem 5×5-Mosaik).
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
        (start_x, start_y), (left, top) = mosaik_fenster(lat, lon)
        stich = Image.new("RGB", (KACHEL_GROESSE * RASTER, KACHEL_GROESSE * RASTER))
        n = 2 ** ZOOM

        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "AnwesenTwin/0.2"}) as client:
            async def _kachel(kx: int, ky: int):
                # x am Datum umbrechen (Datumsgrenze), y an den Polen klemmen
                kx %= n
                ky = min(max(ky, 0), n - 1)
                r = await client.get(ESRI_KACHEL.format(z=ZOOM, y=ky, x=kx))
                r.raise_for_status()
                return Image.open(io.BytesIO(r.content)).convert("RGB")

            kacheln = await asyncio.gather(*(
                _kachel(start_x + dx, start_y + dy)
                for dy in range(RASTER) for dx in range(RASTER)
            ))
        for i, kachel in enumerate(kacheln):
            dx, dy = i % RASTER, i // RASTER
            stich.paste(kachel, (dx * KACHEL_GROESSE, dy * KACHEL_GROESSE))
        # Exakt um den GPS-Punkt geschnitten → Mittelpunkt-Versatz ist ~0
        img = stich.crop((left, top, left + FENSTER, top + FENSTER))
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
