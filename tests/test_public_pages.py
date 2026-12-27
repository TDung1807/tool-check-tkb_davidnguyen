from fastapi.testclient import TestClient

import webhook_app


def test_health_identifies_render_revision_without_changing_response_body(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "1234abcd" * 5)
    response = TestClient(webhook_app.app).get("/health")
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Bot-Revision"] == "1234abcd1234"


def test_public_home_and_privacy_pages_are_available_without_authentication():
    client = TestClient(webhook_app.app)

    home = client.get("/")
    privacy = client.get("/privacy")

    assert home.status_code == 200
    assert "text/html" in home.headers["content-type"]
    assert 'href="/privacy"' in home.text
    assert "Google Calendar" in home.text
    assert privacy.status_code == 200
    assert "text/html" in privacy.headers["content-type"]
    assert "Google Calendar" in privacy.text
    assert "Đăng xuất tất cả" in privacy.text
