"""REST-API. Stil wie die Signage-App: /api/* liefert {status:"ok"/"error", ...},
401 als JSON für fetch-Aufrufe (Redirect macht hier das Frontend).
Auth: HMAC-signiertes Session-Cookie, Passwort aus der Env (LAN-Tool, ein Nutzer).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import math
import time
import uuid

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from typing import Literal

from . import osm, runtime
from . import luftbild as _luftbild
from .config import get_settings
from .db import connect, row_to_dict, utc_now
from .export import baue_html
from .twin.analyze import analysiere_bilder, provider_erlaubt
from .twin.fusion import fusioniere
from .twin.schema import SceneSpec, SpecFragment

router = APIRouter(prefix="/api")

ERLAUBTE_ENDUNGEN = {"jpg", "jpeg", "png", "webp"}
COOKIE = "anwesentwin_session"
SESSION_STUNDEN = 12


# --------------------------------------------------------------------------
# Auth-Helfer
# --------------------------------------------------------------------------

def _sign(wert: str) -> str:
    return hmac.new(get_settings().session_secret.encode(), wert.encode(), hashlib.sha256).hexdigest()


def _mache_token() -> str:
    lauft_ab = str(int(time.time()) + SESSION_STUNDEN * 3600)
    return f"{lauft_ab}.{_sign(lauft_ab)}"


def _token_ok(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    lauft_ab, sig = token.split(".", 1)
    if not hmac.compare_digest(sig, _sign(lauft_ab)):
        return False
    try:
        return int(lauft_ab) > time.time()
    except ValueError:
        return False


def ist_angemeldet(request: Request) -> bool:
    return _token_ok(request.cookies.get(COOKIE))


def _401(detail: str = "Nicht angemeldet"):
    return HTTPException(status_code=401, detail=detail)


async def brauche_admin(request: Request) -> None:
    if not ist_angemeldet(request):
        raise _401()


class LoginIn(BaseModel):
    password: str


class ProjektIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class ProjektUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    privacy_lokal: bool | None = None


class AnalyseIn(BaseModel):
    provider: Literal["ollama", "openrouter"] = "ollama"
    model: str = ""


class LuftbildQuelleIn(BaseModel):
    quelle: Literal["esri", "google"] | None = None
    google_maps_key: str | None = Field(default=None, max_length=200)  # None=unverändert, ""=löschen


class SpecIn(BaseModel):
    spec: dict


class RefusionIn(BaseModel):
    haus_breite: float | None = Field(default=None, gt=3, le=100)


# --------------------------------------------------------------------------
# Auth-Routen
# --------------------------------------------------------------------------

@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/whoami")
async def whoami(request: Request):
    return {"status": "ok", "angemeldet": ist_angemeldet(request)}


# Login-Schutz: nach 5 Fehlversuchen einer IP für 5 Minuten sperren (LAN-Tool, 1 Passwort).
_login_fehler: dict[str, list[float]] = {}
LOGIN_MAX_FEHLER = 5
LOGIN_SPERRE_SEK = 300


def _login_gesperrt(ip: str) -> bool:
    jetzt = time.time()
    fehler = [t for t in _login_fehler.get(ip, []) if jetzt - t < LOGIN_SPERRE_SEK]
    _login_fehler[ip] = fehler
    return len(fehler) >= LOGIN_MAX_FEHLER


@router.post("/login")
async def login(inp: LoginIn, request: Request, response: Response):
    s = get_settings()
    ip = request.client.host if request.client else "?"
    if _login_gesperrt(ip):
        raise HTTPException(status_code=429, detail="Zu viele Fehlversuche — bitte 5 Minuten warten")
    if not hmac.compare_digest(inp.password, s.password):
        _login_fehler.setdefault(ip, []).append(time.time())
        raise _401("Falsches Passwort")
    _login_fehler.pop(ip, None)
    response.set_cookie(COOKIE, _mache_token(), httponly=True, samesite="lax", max_age=SESSION_STUNDEN * 3600)
    return {"status": "ok"}


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"status": "ok"}


@router.get("/settings")
async def settings_info(_: None = Depends(brauche_admin)):
    return _settings_payload()


def _settings_payload() -> dict:
    """Nur Nicht-Geheimnisse fürs Frontend; Keys kommen maskiert zurück."""
    key = runtime.hole("openrouter_key")
    gkey = runtime.hole("google_maps_key")
    return {
        "status": "ok",
        "ollama_url": runtime.hole("ollama_url"),
        "ollama_model": runtime.hole("ollama_model"),
        "openrouter_aktiv": bool(key),
        "openrouter_key_maskiert": runtime.maske(key),
        "openrouter_model": runtime.hole("openrouter_model"),
        "luftbild_quelle": runtime.hole("luftbild_quelle"),
        "google_aktiv": bool(gkey),
        "google_maps_key_maskiert": runtime.maske(gkey),
    }


class EinstellungenIn(BaseModel):
    ollama_url: str | None = Field(default=None, max_length=300)
    ollama_model: str | None = Field(default=None, max_length=120)
    openrouter_key: str | None = Field(default=None, max_length=200)  # None=unverändert, ""=löschen
    openrouter_model: str | None = Field(default=None, max_length=200)


@router.put("/settings")
async def setze_einstellungen(inp: EinstellungenIn, _: None = Depends(brauche_admin)):
    if inp.openrouter_key is not None:
        key = inp.openrouter_key.strip()
        if key == "":
            runtime.loeschen("openrouter_key")
        else:
            runtime.setze("openrouter_key", key)
    for feld in ("ollama_url", "ollama_model", "openrouter_model"):
        wert = getattr(inp, feld)
        if wert is not None:
            wert = wert.strip().rstrip("/")
            if feld == "ollama_url" and wert and not wert.startswith(("http://", "https://")):
                wert = "http://" + wert  # häufigster Tippfehler — einfach ergänzen
            runtime.setze(feld, wert)
    return _settings_payload()


@router.put("/settings/luftbild")
async def setze_luftbild_quelle(inp: LuftbildQuelleIn, _: None = Depends(brauche_admin)):
    if inp.google_maps_key is not None:
        key = inp.google_maps_key.strip()
        if key == "":
            runtime.loeschen("google_maps_key")
        else:
            runtime.setze("google_maps_key", key)
    if inp.quelle is not None:
        runtime.setze("luftbild_quelle", inp.quelle)
    return _settings_payload()


@router.post("/settings/test-ollama")
async def test_ollama(_: None = Depends(brauche_admin)):
    """Ping an Ollama (/api/tags) — liefert gleich die verfügbaren Modelle mit."""
    url = runtime.hole("ollama_url").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(f"{url}/api/tags")
            r.raise_for_status()
            modelle = [m.get("name", "") for m in r.json().get("models", [])]
        return {"status": "ok", "erreichbar": True, "modelle": modelle}
    except Exception as e:
        return {"status": "ok", "erreichbar": False, "fehler": str(e)[:200]}


@router.post("/settings/test-openrouter")
async def test_openrouter(_: None = Depends(brauche_admin)):
    """Key gegen OpenRouter prüfen (GET /api/v1/key) — inkl. Guthaben-Info."""
    key = runtime.hole("openrouter_key")
    if not key:
        return {"status": "ok", "gueltig": False, "fehler": "Kein API-Key gespeichert"}
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            r = await client.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"})
            if r.status_code == 401:
                return {"status": "ok", "gueltig": False, "fehler": "Key ungültig (401)"}
            r.raise_for_status()
            info = r.json().get("data", {})
            return {"status": "ok", "gueltig": True, "nutzung": info.get("usage"), "limit": info.get("limit")}
    except Exception as e:
        return {"status": "ok", "gueltig": False, "fehler": str(e)[:200]}


# --------------------------------------------------------------------------
# Projekte
# --------------------------------------------------------------------------

def _hole_projekt(projekt_id: int) -> dict:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM projekte WHERE id=?", (projekt_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Projekt nicht gefunden")
        return row_to_dict(row)
    finally:
        conn.close()


@router.get("/projekte")
async def liste_projekte(_: None = Depends(brauche_admin)):
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT p.id, p.name, p.lat, p.lon, p.privacy_lokal, p.updated_at,
                      (SELECT COUNT(*) FROM bilder b WHERE b.projekt_id=p.id) AS bild_anzahl,
                      (p.spec IS NOT NULL) AS hat_spec,
                      (EXISTS (SELECT 1 FROM bilder b WHERE b.projekt_id=p.id AND b.analyse IS NOT NULL)) AS hat_analyse,
                      (p.luftbild IS NOT NULL) AS hat_luftbild
               FROM projekte p ORDER BY p.updated_at DESC"""
        ).fetchall()
        return {"status": "ok", "projekte": [row_to_dict(r) for r in rows]}
    finally:
        conn.close()


@router.post("/projekte")
async def lege_projekt_an(inp: ProjektIn, _: None = Depends(brauche_admin)):
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO projekte (name, created_at, updated_at) VALUES (?,?,?)",
            (inp.name, utc_now(), utc_now()),
        )
        conn.commit()
        return {"status": "ok", "id": cur.lastrowid}
    finally:
        conn.close()


@router.get("/projekte/{projekt_id}")
async def hole_projekt(projekt_id: int, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    conn = connect()
    try:
        bilder = conn.execute(
            "SELECT id, notiz, analyse, created_at FROM bilder WHERE projekt_id=? ORDER BY id",
            (projekt_id,),
        ).fetchall()
    finally:
        conn.close()
    p["bilder"] = [row_to_dict(b) for b in bilder]
    p["spec"] = json.loads(p["spec"]) if p.get("spec") else None
    p["osm_roh"] = json.loads(p["osm_roh"]) if p.get("osm_roh") else None
    p["luftbild_meta"] = json.loads(p["luftbild_meta"]) if p.get("luftbild_meta") else None
    p["hat_luftbild"] = bool(p.get("luftbild"))
    p.pop("luftbild", None)  # Dateiname bleibt intern — Frontend braucht nur das Meta
    return {"status": "ok", "projekt": p}


@router.put("/projekte/{projekt_id}")
async def aktualisiere_projekt(projekt_id: int, inp: ProjektUpdate, _: None = Depends(brauche_admin)):
    _hole_projekt(projekt_id)
    felder, werte = [], []
    if inp.name is not None:
        felder.append("name=?")
        werte.append(inp.name)
    if inp.lat is not None:
        if not math.isfinite(inp.lat):
            raise HTTPException(status_code=400, detail="Breite muss eine gültige Zahl sein")
        felder.append("lat=?")
        werte.append(inp.lat)
    if inp.lon is not None:
        if not math.isfinite(inp.lon):
            raise HTTPException(status_code=400, detail="Länge muss eine gültige Zahl sein")
        felder.append("lon=?")
        werte.append(inp.lon)
    if inp.privacy_lokal is not None:
        felder.append("privacy_lokal=?")
        werte.append(1 if inp.privacy_lokal else 0)
    if felder:
        felder.append("updated_at=?")
        werte.append(utc_now())
        werte.append(projekt_id)
        conn = connect()
        try:
            conn.execute(f"UPDATE projekte SET {', '.join(felder)} WHERE id=?", werte)
            conn.commit()
        finally:
            conn.close()
    return {"status": "ok"}


@router.delete("/projekte/{projekt_id}")
async def loesche_projekt(projekt_id: int, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    conn = connect()
    try:
        conn.execute("DELETE FROM projekte WHERE id=?", (projekt_id,))
        conn.commit()
    finally:
        conn.close()
    # Bilddateien hinterher (Benennung: {projekt_id}_{zufall}.jpg)
    media = get_settings().media_dir
    for datei in media.glob(f"{projekt_id}_*"):
        datei.unlink(missing_ok=True)
    return {"status": "ok"}


@router.post("/projekte/{projekt_id}/osm-sync")
async def osm_abgleich(projekt_id: int, _: None = Depends(brauche_admin)):
    """Fragt Overpass ab und aktualisiert osm_roh + Spec (mit Privacy-Hinweis im Frontend)."""
    p = _hole_projekt(projekt_id)
    if p["lat"] is None or p["lon"] is None:
        raise HTTPException(status_code=400, detail="Erst GPS-Koordinaten speichern")
    try:
        roh = await osm.hole_umgebung(p["lat"], p["lon"])
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"OSM-Dienst nicht erreichbar ({e}). Internetverbindung prüfen und erneut versuchen.") from e
    conn = connect()
    try:
        conn.execute(
            "UPDATE projekte SET osm_roh=?, updated_at=? WHERE id=?",
            (json.dumps(roh), utc_now(), projekt_id),
        )
        conn.commit()
    finally:
        conn.close()
    spec = _fusion(projekt_id)
    return {"status": "ok", "osm": roh, "spec": spec}


def _gps_offset(p: dict) -> list[float]:
    """Position des GPS-Punkts im zentrierten Koordinatensystem.

    osm.py legt (0,0) auf den GPS-Punkt; fusion.zentrieren() verschiebt den
    Ursprung auf den Schwerpunkt des Hauptgebäudes. Der GPS-Punkt landet damit
    bei (−Schwerpunkt). Ohne OSM-Daten: [0, 0].
    """
    roh = p.get("osm_roh")
    gebaeude = (json.loads(roh) if roh else {}).get("gebaeude", [])
    if not gebaeude:
        return [0.0, 0.0]
    haupt = max(gebaeude, key=lambda g: osm._polygon_flaeche([(x, z) for x, z in g["footprint"]]))
    fp = [(x, z) for x, z in haupt["footprint"]]
    cx = sum(px for px, _ in fp) / len(fp)
    cz = sum(pz for _, pz in fp) / len(fp)
    return [round(-cx, 2), round(-cz, 2)]


@router.post("/projekte/{projekt_id}/luftbild")
async def luftbild_abgleich(projekt_id: int, _: None = Depends(brauche_admin)):
    """Satellitenbild der Umgebung laden (schickt die Koordinaten an den Karten-Dienst)."""
    p = _hole_projekt(projekt_id)
    if p["lat"] is None or p["lon"] is None:
        raise HTTPException(status_code=400, detail="Erst GPS-Koordinaten speichern")
    quelle = runtime.hole("luftbild_quelle")
    gkey = runtime.hole("google_maps_key") if quelle == "google" else ""
    try:
        daten, laenge_m, mitte = await _luftbild.hole_luftbild(p["lat"], p["lon"], quelle, gkey)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Luftbild-Dienst nicht erreichbar ({e}).") from e
    name = _luftbild.speichere_luftbild(get_settings().media_dir, projekt_id, daten)
    basis = _gps_offset(p)
    meta = {
        "offset": [round(basis[0] + mitte[0], 2), round(basis[1] + mitte[1], 2)],
        "laenge_m": round(laenge_m, 2),
        "quelle": quelle,
    }
    if p.get("luftbild"):
        (get_settings().media_dir / p["luftbild"]).unlink(missing_ok=True)
    conn = connect()
    try:
        conn.execute(
            "UPDATE projekte SET luftbild=?, luftbild_meta=?, updated_at=? WHERE id=?",
            (name, json.dumps(meta), utc_now(), projekt_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok", "meta": meta}


def _fusion(projekt_id: int, haus_breite: float | None = None) -> dict:
    p = _hole_projekt(projekt_id)
    osm_roh = json.loads(p["osm_roh"]) if p.get("osm_roh") else None
    fragmente = _hole_fragmente(projekt_id)
    spec = fusioniere(osm_roh, fragmente, haus_breite)
    conn = connect()
    try:
        conn.execute(
            "UPDATE projekte SET spec=?, updated_at=? WHERE id=?",
            (spec.model_dump_json(), utc_now(), projekt_id),
        )
        conn.commit()
    finally:
        conn.close()
    return spec.model_dump()


def _hole_fragmente(projekt_id: int) -> list[SpecFragment]:
    """Liest die KI-Fragmente der Bilder (Duplikate durch Mehrbild-Analyse rausfiltern)."""
    conn = connect()
    try:
        rows = conn.execute("SELECT analyse FROM bilder WHERE projekt_id=? AND analyse IS NOT NULL", (projekt_id,)).fetchall()
    finally:
        conn.close()
    gesehen: set[str] = set()
    fragmente: list[SpecFragment] = []
    for r in rows:
        if r["analyse"] in gesehen:
            continue
        gesehen.add(r["analyse"])
        try:
            fragmente.append(SpecFragment.model_validate_json(r["analyse"]))
        except Exception:
            continue  # korruptes Alt-Fragment überspringen statt die ganze Fusion zu sprengen
    return fragmente


@router.post("/projekte/{projekt_id}/refusion")
async def refusion(projekt_id: int, inp: RefusionIn, _: None = Depends(brauche_admin)):
    return {"status": "ok", "spec": _fusion(projekt_id, inp.haus_breite)}


# --------------------------------------------------------------------------
# Bilder
# --------------------------------------------------------------------------

@router.post("/projekte/{projekt_id}/bilder")
async def upload_bilder(projekt_id: int, files: list[UploadFile] = File(...), _: None = Depends(brauche_admin)):
    from PIL import Image, ImageOps

    _hole_projekt(projekt_id)
    s = get_settings()
    limit = s.max_upload_mb * 1024 * 1024
    gesichert = []
    for f in files:
        endung = (f.filename or "").rsplit(".", 1)[-1].lower()
        if endung not in ERLAUBTE_ENDUNGEN:
            raise HTTPException(status_code=400, detail=f"Dateityp .{endung} nicht erlaubt (jpg/png/webp)")
        inhalt = await f.read(limit + 1)
        if len(inhalt) > limit:
            raise HTTPException(status_code=413, detail=f"{f.filename} größer als {s.max_upload_mb} MB")
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(inhalt)))  # Handy-Fotos korrekt drehen
            img = img.convert("RGB")
            img.thumbnail((2560, 2560), Image.LANCZOS)  # wie Signage-App: downscaled fürs Web
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"{f.filename} ist kein gültiges Bild") from e
        name = f"{projekt_id}_{uuid.uuid4().hex[:10]}.jpg"
        ziel = s.media_dir / name
        img.save(ziel, format="JPEG", quality=85)
        conn = connect()
        try:
            cur = conn.execute(
                "INSERT INTO bilder (projekt_id, dateiname, created_at) VALUES (?,?,?)",
                (projekt_id, name, utc_now()),
            )
            conn.commit()
            gesichert.append({"id": cur.lastrowid, "dateiname": name})
        finally:
            conn.close()
    return {"status": "ok", "bilder": gesichert}


@router.get("/bilder/{bild_id}/datei")
async def bild_datei(bild_id: int, _: None = Depends(brauche_admin)):
    conn = connect()
    try:
        row = conn.execute("SELECT dateiname FROM bilder WHERE id=?", (bild_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden")
    pfad = get_settings().media_dir / row["dateiname"]
    if not pfad.exists():
        raise HTTPException(status_code=404, detail="Datei fehlt")
    return FileResponse(pfad, media_type="image/jpeg")


@router.delete("/bilder/{bild_id}")
async def loesche_bild(bild_id: int, _: None = Depends(brauche_admin)):
    conn = connect()
    try:
        row = conn.execute("SELECT dateiname FROM bilder WHERE id=?", (bild_id,)).fetchone()
        if row:
            conn.execute("DELETE FROM bilder WHERE id=?", (bild_id,))
            conn.commit()
    finally:
        conn.close()
    if row:
        (get_settings().media_dir / row["dateiname"]).unlink(missing_ok=True)
    return {"status": "ok"}


# --------------------------------------------------------------------------
# KI-Analyse + Spec
# --------------------------------------------------------------------------

@router.post("/projekte/{projekt_id}/analyse")
async def analyse(projekt_id: int, inp: AnalyseIn, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    if not provider_erlaubt(inp.provider, bool(p["privacy_lokal"])):
        raise HTTPException(
            status_code=403,
            detail=f"Projekt steht auf 'nur lokal' — Provider {inp.provider} ist gesperrt",
        )
    conn = connect()
    try:
        rows = conn.execute("SELECT id, dateiname FROM bilder WHERE projekt_id=? ORDER BY id", (projekt_id,)).fetchall()
    finally:
        conn.close()
    if not rows:
        raise HTTPException(status_code=400, detail="Keine Bilder zum Analysieren")
    pfade = [str(get_settings().media_dir / r["dateiname"]) for r in rows]
    try:
        fragment = await analysiere_bilder(pfade, inp.provider, inp.model)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(status_code=502, detail=f"KI-Antwort unbrauchbar: {e}") from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KI ({inp.provider}) nicht erreichbar: {e}. Läuft der Dienst und sind die Einstellungen korrekt?") from e
    fragment_json = fragment.model_dump_json()
    conn = connect()
    try:
        conn.executemany(
            "UPDATE bilder SET analyse=? WHERE id=?",
            [(fragment_json, r["id"]) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()
    spec = _fusion(projekt_id)
    return {"status": "ok", "fragment": fragment.model_dump(), "spec": spec}


@router.get("/projekte/{projekt_id}/spec")
async def hole_spec(projekt_id: int, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    return {"status": "ok", "spec": json.loads(p["spec"]) if p.get("spec") else None}


@router.put("/projekte/{projekt_id}/spec")
async def speichere_spec(projekt_id: int, inp: SpecIn, _: None = Depends(brauche_admin)):
    try:
        spec = SceneSpec.model_validate(inp.spec)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Spec invalide: {e}") from e
    conn = connect()
    try:
        conn.execute(
            "UPDATE projekte SET spec=?, updated_at=? WHERE id=?",
            (spec.model_dump_json(), utc_now(), projekt_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok", "spec": spec.model_dump()}


# --------------------------------------------------------------------------
# Preview + Export
# --------------------------------------------------------------------------

def _spec_oder_demo(projekt_id: int) -> SceneSpec:
    p = _hole_projekt(projekt_id)
    if p.get("spec"):
        return SceneSpec.model_validate_json(p["spec"])
    # Ohne Spec: Demo-Szene (Default-Rechteck), damit die Preview nie leer ist
    return fusioniere(None, [])


def _luftbild_injektion(p: dict) -> dict | None:
    """Luftbild als Data-URL fürs Standalone-HTML (Datei bleibt lokal, aber der
    Export muss die Szene offline zeigen können)."""
    if not p.get("luftbild"):
        return None
    pfad = get_settings().media_dir / p["luftbild"]
    if not pfad.exists():
        return None
    meta = json.loads(p["luftbild_meta"]) if p.get("luftbild_meta") else {}
    b64 = base64.b64encode(pfad.read_bytes()).decode()
    return {
        "dataUrl": f"data:image/jpeg;base64,{b64}",
        "offset": meta.get("offset", [0.0, 0.0]),
        "laenge_m": meta.get("laenge_m", 300.0),
        "quelle": meta.get("quelle", "esri"),
    }


@router.get("/projekte/{projekt_id}/preview", response_class=None)
async def preview(projekt_id: int, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    html = baue_html(_spec_oder_demo(projekt_id), titel=p["name"], luftbild=_luftbild_injektion(p))
    return Response(content=html, media_type="text/html")


@router.get("/projekte/{projekt_id}/export")
async def export(projekt_id: int, _: None = Depends(brauche_admin)):
    p = _hole_projekt(projekt_id)
    html = baue_html(_spec_oder_demo(projekt_id), titel=p["name"], luftbild=_luftbild_injektion(p))
    sicher = "".join(c if c.isalnum() else "_" for c in p["name"])[:40] or "anwesen"
    return Response(
        content=html,
        media_type="text/html",
        headers={"Content-Disposition": f'attachment; filename="{sicher}.html"'},
    )
