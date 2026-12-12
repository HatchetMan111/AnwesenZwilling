"""Laufzeit-Einstellungen: DB schlägt Env, Key wird nur maskiert zurückgegeben."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from anwesen_twin.main import app

    with TestClient(app) as c:
        r = c.post("/api/login", json={"password": "test-pass"})
        assert r.status_code == 200
        yield c


def test_settings_brauchen_auth(client):
    from anwesen_twin.main import app  # noqa: F401
    roh = TestClient(app)
    assert roh.get("/api/settings").status_code == 401
    assert roh.put("/api/settings", json={"ollama_url": "http://x"}).status_code == 401


def test_ollama_url_aendern(client):
    r = client.put("/api/settings", json={"ollama_url": "http://192.168.1.77:11434/"})
    d = r.json()
    assert r.status_code == 200
    assert d["ollama_url"] == "http://192.168.1.77:11434"  # Slash entfernt


def test_key_wird_nur_maskiert(client):
    geheim = "sk-or-v1-abcdef1234567890abcdef1234567890"
    client.put("/api/settings", json={"openrouter_key": geheim})
    d = client.get("/api/settings").json()
    assert d["openrouter_aktiv"] is True
    assert geheim not in d["openrouter_key_maskiert"]
    assert d["openrouter_key_maskiert"].startswith("sk-or-v1")
    assert "…" in d["openrouter_key_maskiert"]


def test_key_leerer_string_loescht(client):
    client.put("/api/settings", json={"openrouter_key": "sk-or-v1-abcdef1234567890abcdef1234567890"})
    client.put("/api/settings", json={"openrouter_key": ""})
    d = client.get("/api/settings").json()
    assert d["openrouter_aktiv"] is False


def test_key_none_ist_unveraendert(client):
    client.put("/api/settings", json={"openrouter_key": "sk-or-v1-abcdef1234567890abcdef1234567890"})
    client.put("/api/settings", json={"ollama_model": "gemma3:12b"})
    assert client.get("/api/settings").json()["openrouter_aktiv"] is True


def test_test_ollama_nicht_erreichbar(client):
    client.put("/api/settings", json={"ollama_url": "http://127.0.0.1:1"})
    d = client.post("/api/settings/test-ollama").json()
    assert d["erreichbar"] is False
    assert d["fehler"]


def test_runtime_hole_env_fallback(client):
    """Ohne DB-Eintrag greift der Env-Default (ANWESENTWIN-Env bzw. Built-in)."""
    from anwesen_twin import runtime

    wert = runtime.hole("ollama_model")
    assert wert  # Env-Default oder DB — nie leer-krachen


def test_openrouter_test_ohne_key(client):
    client.put("/api/settings", json={"openrouter_key": ""})
    d = client.post("/api/settings/test-openrouter").json()
    assert d["gueltig"] is False
    assert "kein" in d["fehler"].lower()


def test_unbekannter_provider_wird_abgelehnt(client):
    """Literal-Validierung: unbekannter Provider = 422, kein 500 im Handler."""
    r = client.post("/api/projekte/999/analyse", json={"provider": "bogus"})
    assert r.status_code == 422


def test_gps_nan_wird_abgelehnt(client):
    client.post("/api/projekte", json={"name": "T"})
    r = client.put("/api/projekte/1", json={"lat": "NaN"})
    # NaN als String → pydantic lehnt ab; direkt als float kommt json nicht durch
    assert r.status_code in (400, 422)


def test_login_rate_limit(client):
    """Nach 5 Fehlversuchen sperrt der Login (429) — LAN-Tool mit einem Passwort."""
    from fastapi.testclient import TestClient
    from anwesen_twin import api
    from anwesen_twin.main import app

    roh = TestClient(app)
    try:
        for _ in range(5):
            assert roh.post("/api/login", json={"password": "falsch"}).status_code == 401
        assert roh.post("/api/login", json={"password": "falsch"}).status_code == 429
    finally:
        api._login_fehler.clear()  # globalen Zustand nicht in Folgetests lecken


def test_ollama_url_bekommt_schema(client):
    d = client.put("/api/settings", json={"ollama_url": "192.168.1.50:11434"}).json()
    assert d["ollama_url"] == "http://192.168.1.50:11434"


def test_google_key_nur_maskiert(client):
    client.put("/api/settings/luftbild", json={"quelle": "google", "google_maps_key": "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12"})
    d = client.get("/api/settings").json()
    assert d["luftbild_quelle"] == "google"
    assert d["google_aktiv"] is True
    assert "AIzaSyAB" in d["google_maps_key_maskiert"]
    assert d["google_maps_key_maskiert"].endswith("YZ12")
    assert "KLMNOPQRSTUVWXYZ" not in d["google_maps_key_maskiert"]
