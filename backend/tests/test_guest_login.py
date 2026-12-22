"""POST /auth/guest (TEST_MODE dev login) against the Postgres test DB."""


def test_guest_login_reuses_guild(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("TEST_MODE", "1")

    first = c.post("/auth/guest")
    assert first.status_code == 200, first.text
    second = c.post("/auth/guest")
    assert second.status_code == 200, second.text

    assert first.json()["slug"] == second.json()["slug"]
    assert first.json()["login_token"] != second.json()["login_token"]


def test_guest_login_requires_test_mode(client, monkeypatch):
    c, _ = client
    monkeypatch.delenv("TEST_MODE", raising=False)
    assert c.post("/auth/guest").status_code == 403
