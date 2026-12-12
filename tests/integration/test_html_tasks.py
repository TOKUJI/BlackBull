"""Browser form flow for the HTML task-manager example, over the real server."""
import re

import httpx
import pytest

from examples.SimpleTaskManager import db, html_app
from tests.harness import served


async def titles(user):
    return [row["title"] for row in await db.get_tasks(user)]


def token(page):
    return re.search(r'name="csrf" value="([^"]+)"', page.text)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("http2", [False, True], ids=["h1", "h2"])
async def test_html_task_flow(tmp_path, monkeypatch, http2):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setenv("BB_SESSION_SECRET", "test-secret-for-html-example")
    await db.init_db(seed_demo_user=False)
    await db.create_user("reader", "test-password")
    await db.create_user("other", "another-password")

    async with served(html_app.create_app(), tls=True) as server:
        def browser():
            return httpx.AsyncClient(base_url=f"https://127.0.0.1:{server.server.port}",
                                     verify=False, http2=http2)

        async with browser() as client, browser() as other:
            first = await client.get("/")
            assert first.http_version == ("HTTP/2" if http2 else "HTTP/1.1")
            assert first.headers["location"] == "/login"
            login = await client.get("/login")
            credentials = {"username": "reader", "password": "test-password"}
            assert (await client.post("/login", data=credentials)).status_code == 403
            signed_in = await client.post("/login", data={"csrf": token(login), **credentials})
            assert signed_in.status_code == 303
            csrf = token(await client.get("/"))

            async def post(path, **fields):
                return await client.post(path, data={"csrf": csrf, **fields})

            for title in ("Plan <trip>", "Groceries"):
                saved = await post("/tasks", title=title)
                assert saved.status_code == 303
                assert saved.headers["location"] == "/"
                assert (await client.get("/")).status_code == 200
            for _ in range(2):
                page = await client.get("/?q=trip")
                assert page.text.count("Plan &lt;trip&gt;") == 1
                assert "Groceries" not in page.text
            invalid = await post("/tasks/1", title="", completed="on")
            assert invalid.status_code == 422
            assert "Title is required" in invalid.text
            assert re.search(r'name="completed"[^>]*checked', invalid.text)
            assert (await post("/tasks/1", title="Book tickets", completed="on")).status_code == 303
            assert "Book tickets" in (await client.get("/")).text

            before = await titles("reader")
            assert (await client.post("/tasks/1/delete")).status_code == 403
            assert (await client.post("/tasks/1/delete", data={"csrf": "wrong"})).status_code == 403
            assert (await client.post("/tasks", data={"title": "Forged"})).status_code == 403
            assert await titles("reader") == before

            login = await other.get("/login")
            assert (await other.post("/login", data={
                "csrf": token(login), "username": "other",
                "password": "another-password"})).status_code == 303
            other_page = await other.get("/")
            assert "Book tickets" not in other_page.text
            foreign = {"csrf": token(other_page)}
            assert (await client.post("/tasks/1/delete", data=foreign)).status_code == 403
            fields = {**foreign, "title": "Edited"}
            assert (await other.post("/tasks/1", data=fields)).status_code == 404
            assert (await other.post("/tasks/1/delete", data=fields)).status_code == 404
            assert await titles("reader") == before

            assert (await post("/tasks/1/delete")).status_code == 303
            assert "Book tickets" not in (await client.get("/")).text
            assert (await post("/logout")).status_code == 303
            assert (await client.get("/")).headers["location"] == "/login"
            signed_out = await post("/tasks", title="After logout")
            assert signed_out.headers["location"] == "/login"
            assert await titles("reader") == ["Groceries"]
