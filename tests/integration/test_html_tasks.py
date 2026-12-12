"""Browser form flow for the HTML task-manager example."""
import asyncio
import re

from blackbull.testing import TestClient
from examples.SimpleTaskManager import db, html_app


def titles(user):
    return [row["title"] for row in asyncio.run(db.get_tasks(user))]


def test_html_task_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setenv("BB_SESSION_SECRET", "test-secret-for-html-example")
    with TestClient(html_app.create_app(), base_url="https://testserver") as client:
        asyncio.run(db.create_user("reader", "test-password"))

        assert client.get("/").headers["location"] == "/login"
        login = client.get("/login")

        def token(page):
            return re.search(r'name="csrf" value="([^"]+)"', page.text)[1]

        assert client.post("/login", data={"username": "reader",
                                          "password": "test-password"}).status_code == 403
        assert client.post("/login", data={"csrf": token(login), "username": "reader",
                                          "password": "test-password"}).status_code == 303
        page = client.get("/")
        csrf = token(page)

        def post(path, **fields):
            return client.post(path, data={"csrf": csrf, **fields})

        for title in ("Plan <trip>", "Groceries"):
            saved = post("/tasks", title=title)
            assert saved.status_code == 303
            assert saved.headers["location"] == "/"
            assert client.get("/").status_code == 200
        for _ in range(2):
            page = client.get("/?q=trip")
            assert page.text.count("Plan &lt;trip&gt;") == 1
            assert "Groceries" not in page.text
        invalid = post("/tasks/1", title="", completed="on")
        assert invalid.status_code == 422
        assert "Title is required" in invalid.text
        assert re.search(r'name="completed"[^>]*checked', invalid.text)
        assert post("/tasks/1", title="Book tickets", completed="on").status_code == 303
        assert "Book tickets" in client.get("/").text
        before = titles("reader")
        assert client.post("/tasks/1/delete").status_code == 403
        assert client.post("/tasks/1/delete", data={"csrf": "wrong"}).status_code == 403
        assert client.post("/tasks", data={"title": "Forged"}).status_code == 403
        assert titles("reader") == before
        asyncio.run(db.create_user("other", "another-password"))
        with TestClient(html_app.create_app(), base_url="https://testserver") as other:
            login = other.get("/login")
            assert other.post("/login", data={"csrf": token(login), "username": "other",
                                              "password": "another-password"}).status_code == 303
            other_page = other.get("/")
            assert "Book tickets" not in other_page.text
            assert client.post("/tasks/1/delete", data={"csrf": token(other_page)}).status_code == 403
            fields = {"csrf": token(other_page), "title": "Edited"}
            assert other.post("/tasks/1", data=fields).status_code == 404
            assert other.post("/tasks/1/delete", data=fields).status_code == 404
        assert titles("reader") == before
        assert post("/tasks/1/delete").status_code == 303
        assert "Book tickets" not in client.get("/").text
        assert post("/logout").status_code == 303
        assert client.get("/").headers["location"] == "/login"
        signed_out = post("/tasks", title="After logout")
        assert signed_out.headers["location"] == "/login"
        assert titles("reader") == ["Groceries"]
