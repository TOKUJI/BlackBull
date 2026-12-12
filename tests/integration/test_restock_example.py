"""The restock example: one positive-quantity rule behind a form and a JSON API."""
import httpx
import pytest

from examples import restock
from tests.harness import served


@pytest.mark.asyncio
@pytest.mark.parametrize("http2", [False, True], ids=["h1", "h2"])
async def test_form_and_api_share_the_rule(monkeypatch, http2):
    monkeypatch.setattr(restock, "stock", {"apples": 0})
    async with served(restock.create_app(), tls=True) as server, httpx.AsyncClient(
            base_url=f"https://127.0.0.1:{server.server.port}", verify=False, http2=http2) as client:
        saved = await client.post("/", data={"quantity": "3"})
        assert saved.http_version == ("HTTP/2" if http2 else "HTTP/1.1")
        assert saved.status_code == 303
        for typed in ("0", "abc", "<b>"):
            page = await client.post("/", data={"quantity": typed})
            assert page.status_code == 422
            assert 'role="alert"' in page.text
            assert "<b>" not in page.text
        assert 'value="abc"' in (await client.post("/", data={"quantity": "abc"})).text
        for sent in ("3", True, 0):
            rejected = await client.post("/api/restock", json={"quantity": sent})
            assert rejected.status_code == 422
            assert list(rejected.json()["errors"]) == ["quantity"]
        assert (await client.post("/api/restock", json={"quantity": 2})).json() == {"apples": 5}
        assert "Apples in stock: 5" in (await client.get("/")).text

        op = (await client.get("/openapi.json")).json()["paths"]["/api/restock"]["post"]
        schema = op["requestBody"]["content"]["application/json"]["schema"]
        assert schema["properties"]["quantity"] == {"type": "integer", "exclusiveMinimum": 0}
        assert "422" in op["responses"]
