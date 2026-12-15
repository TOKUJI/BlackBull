"""Dataclass input binding: strict JSON bodies, lenient forms, one set of rules."""
from dataclasses import dataclass, field
from typing import Annotated, Literal

import httpx
import pytest
import pytest_asyncio
from annotated_types import (
    Ge,
    Gt,
    Interval,
    Le,
    Lt,
    MaxLen,
    MinLen,
    MultipleOf,
    Predicate,
)

from blackbull import QUERY, BlackBull, UnprocessableQuery, ValidationError
from blackbull.env import reset_settings_cache
from tests.harness import served


@dataclass
class Line:
    sku: Annotated[str, MinLen(1)]
    qty: Annotated[int, Gt(0)]


@dataclass
class Order:
    lines: Annotated[list[Line], MinLen(1), MaxLen(3)]
    note: str | None = None


@dataclass
class Limits:
    whole: int = 1
    ratio: float = 0.5
    flag: bool = False
    pct: Annotated[int, Interval(ge=0, le=100)] = 50
    lo: Annotated[float, Ge(1.5), Lt(2)] = 1.5
    hi: Annotated[int, Le(9)] = 0
    even: Annotated[int, MultipleOf(2)] = 0
    name: Annotated[str, MaxLen(3)] = ""
    pair: tuple[int, str] = (0, "")
    step: Annotated[float, MultipleOf(0.1)] = 0.0
    scores: dict[str, int] = field(default_factory=dict)
    kind: Literal["a", "b"] = "a"
    label: Annotated[str, {"ui": "Name"}] = ""
    tags: list[Annotated[str, {"ui": "Tag"}]] = field(default_factory=list)


@dataclass
class Buggy:
    n: int

    def __post_init__(self):
        if self.n == 2:
            raise RecursionError("application bug")
        self.n = None + self.n


@dataclass
class Node:
    value: int
    child: "Node | None" = None


@dataclass
class Tree:
    root: Node


@dataclass
class Holder:
    inner: "LateNode"


@dataclass
class LateNode:
    child: "LateNode | None" = None
    tag: "Late | None" = None  # noqa: F821 -- resolvable only once the test defines Late


@dataclass
class P:
    p: int
    c: "P | Q | None" = None


@dataclass
class Q:
    q: int
    c: "P | Q | None" = None


@dataclass
class Back:
    back: "Unresolved | None" = None


@dataclass
class BackOrZ:
    back: "Unresolved | None" = None
    z: int = 0


@dataclass
class Unresolved:
    c: Back | BackOrZ | None = None
    never: "NeverDefined | None" = None  # noqa: F821 -- the plan is rebuilt on every use


@dataclass
class X:
    n: int
    next: "X | None" = None


@dataclass
class Y:
    m: int


@dataclass
class Shared:
    child: X | Y


@dataclass
class Rejecting:
    shared: Shared

    def __post_init__(self):
        self.shared.child.n = 99
        raise ValidationError({"shared": "rejected"})


@dataclass
class Accepting:
    shared: Shared


@dataclass
class Either:
    branch: Rejecting | Accepting


def _chain(levels: int) -> bytes:
    """JSON text, so the test does not depend on how deep this interpreter's encoder goes."""
    return b'{"value": 1, "child": ' * levels + b"null" + b"}" * levels


@dataclass
class Signup:
    name: Annotated[str, MinLen(1)]
    age: Annotated[int, Gt(0)]
    newsletter: bool = False
    nickname: str | None = None
    consent: Annotated[bool, "checkbox"] = True
    height: float = 1.0

    def __post_init__(self):
        if self.name == "root":
            raise ValidationError({"name": "is reserved"})


def make_app():
    app = BlackBull()

    @app.route(methods="POST", path="/orders")
    async def order(body: Order):
        return {"skus": [line.sku for line in body.lines], "qty": [line.qty for line in body.lines]}

    @app.route(methods="POST", path="/nodes")
    async def nodes(body: Node):
        depth = 0
        while body is not None:
            depth, body = depth + 1, body.child
        return {"depth": depth}

    @app.route(methods="POST", path="/branches")
    async def branches(body: P):
        kinds = []
        while body is not None:
            kinds, body = kinds + [type(body).__name__], body.c
        return {"kinds": kinds}

    @app.route(methods="POST", path="/unresolved")
    async def unresolved(body: Unresolved):
        return "unreachable"

    @app.route(methods="POST", path="/either")
    async def either(body: Either):
        return {"kind": type(body.branch).__name__, "n": body.branch.shared.child.n}

    @app.route(methods="POST", path="/trees")
    async def trees(body: Tree):
        return "unreachable"

    @app.route(methods="POST", path="/json")
    async def any_json(conn):
        return {"invalid": await conn.json() is None}

    @app.route(methods="POST", path="/limits")
    async def limits(body: Limits):
        return {"whole": body.whole, "ratio": body.ratio, "flag": body.flag, "pair": list(body.pair)}

    @app.route(methods="POST", path="/buggy")
    async def buggy(body: Buggy):
        return "unreachable"

    @app.route(methods="POST", path="/signup")
    async def signup_json(body: Signup):
        return {"name": body.name}

    @app.route(methods="POST", path="/form")
    async def signup_form(conn):
        try:
            data = await conn.form(Signup)
        except ValidationError as exc:
            return {"errors": exc.errors, "values": exc.values}
        return {"name": data.name, "age": data.age, "newsletter": data.newsletter,
                "nickname": data.nickname, "consent": data.consent}

    @app.route(path="/items")
    async def items(page: Annotated[int, Gt(0)] = 1,
                    limit: Annotated[Annotated[int, Gt(0)] | None, Le(100)] = None,
                    q: Annotated[str, MaxLen(3)] = ""):
        return {"page": page, "limit": limit, "q": q}

    @app.route(path="/items/{item_id:int}")
    async def item(item_id: Annotated[int, Gt(0)]):
        return {"id": item_id}

    @app.route(path="/optional/{item_id}")
    async def optional_item(item_id: Annotated[int | None, Gt(0)]):
        return {"id": item_id}

    @app.route(path="/search", methods=[QUERY], accept_query=["text/plain"])
    async def search(body: bytes):
        raise UnprocessableQuery("unknown field")

    @app.route(methods="POST", path="/form-unhandled")
    async def unhandled(conn):
        await conn.form(Signup)
        return "saved"

    return app


@pytest_asyncio.fixture(params=[False, True], ids=["h1", "h2"])
async def client(request):
    async with served(make_app(), tls=True) as server, httpx.AsyncClient(
            base_url=f"https://127.0.0.1:{server.server.port}", verify=False, http2=request.param) as c:
        assert (await c.get("/")).http_version == ("HTTP/2" if request.param else "HTTP/1.1")
        yield c


async def errors(response):
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")
    return response.json()["errors"]


@pytest.mark.asyncio
async def test_json_too_deep_to_decode_is_malformed(client, too_deep_json):
    assert (await client.post("/orders", content=too_deep_json)).status_code == 400
    r = await client.post("/json", content=too_deep_json)
    assert r.status_code == 200 and r.json() == {"invalid": True}


@pytest.mark.asyncio
async def test_a_self_nesting_model_binds_up_to_128_levels(client):
    r = await client.post("/nodes", content=_chain(128))
    assert r.status_code == 200 and r.json() == {"depth": 128}
    # 600 levels decode on every supported Python but overflow unchecked binding.
    for levels in (129, 600):
        assert await errors(await client.post("/nodes", content=_chain(levels))) == {
            "": "nested more than 128 levels"}
    assert await errors(await client.post("/trees", content=b'{"root": ' + _chain(600) + b"}")) == {
        "": "nested more than 128 levels"}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [4, 256])
async def test_the_nesting_limit_is_configurable(client, monkeypatch, limit):
    monkeypatch.setenv("BB_JSON_MAX_NESTING", str(limit))
    reset_settings_cache()
    try:
        assert (await client.post("/nodes", content=_chain(limit))).json() == {"depth": limit}
        assert await errors(await client.post("/nodes", content=_chain(limit + 1))) == {
            "": f"nested more than {limit} levels"}
    finally:
        monkeypatch.delenv("BB_JSON_MAX_NESTING")
        reset_settings_cache()


@pytest.mark.asyncio
async def test_nesting_counts_containers_not_brackets_in_strings(client):
    shallow = {"value": 1, "label": "[{" * 200}
    assert await errors(await client.post("/nodes", json=shallow)) == {"label": "unknown field"}
    deep = '{"value":' + '[' * 128 + '0' + ']' * 128 + '}'
    for encoding in ("utf-8", "utf-16", "utf-32"):
        assert await errors(await client.post("/nodes", content=deep.encode(encoding))) == {
            "": "nested more than 128 levels"}


@pytest.mark.asyncio
@pytest.mark.timeout(20)
async def test_a_union_of_self_nesting_models_binds_in_time_linear_in_the_body(client):
    kinds = ["P", "Q"] * 50
    valid = "".join(f'{{"{k.lower()}": 1, "c": ' for k in kinds) + "null" + "}" * len(kinds)
    assert (await client.post("/branches", content=valid)).json() == {"kinds": kinds}
    # Every level fits both branches until the last, which fits neither; without
    # reuse, each level would bind the rest of the body once per branch.
    invalid = '{"p": 1, "c": ' * 100 + '{"r": 1}' + "}" * 100
    assert await errors(await client.post("/branches", content=invalid)) == {"c": "matches no allowed type"}
    invalid = '{"c": {"back": ' * 60 + '{"r": 1}' + "}}" * 60
    assert await errors(await client.post("/unresolved", content=invalid)) == {"c": "matches no allowed type"}


@pytest.mark.asyncio
async def test_a_rejected_union_branch_passes_its_nested_models_on(client):
    r = await client.post("/either", json={"branch": {"shared": {"child": {"n": 1}}}})
    assert r.json() == {"kind": "Accepting", "n": 99}


@pytest.mark.asyncio
async def test_a_self_nesting_model_resolved_after_registration_is_limited(monkeypatch):
    app = BlackBull()

    @app.route(methods="POST", path="/holders")
    async def holders(body: Holder):
        return "unreachable"

    monkeypatch.setitem(globals(), "Late", Line)
    async with served(app, tls=True) as server, httpx.AsyncClient(
            base_url=f"https://127.0.0.1:{server.server.port}", verify=False) as c:
        inner = b'{"child": ' * 600 + b"null" + b"}" * 600
        assert await errors(await c.post("/holders", content=b'{"inner": ' + inner + b"}")) == {
            "": "nested more than 128 levels"}


@pytest.mark.asyncio
async def test_valid_json_binds_nested_items(client):
    r = await client.post("/orders", json={"lines": [{"sku": "a", "qty": 1}, {"sku": "b", "qty": 2}]})
    assert r.status_code == 200
    assert r.json() == {"skus": ["a", "b"], "qty": [1, 2]}


@pytest.mark.asyncio
@pytest.mark.parametrize("value,message", [
    ("3", "must be an integer"),
    (True, "must be an integer"),
    (2.5, "must be an integer"),
    (0, "must be greater than 0"),
])
async def test_json_integers_are_strict(client, value, message):
    r = await client.post("/orders", json={"lines": [{"sku": "a", "qty": 1}, {"sku": "b", "qty": value}]})
    assert await errors(r) == {"lines.1.qty": message}


@pytest.mark.asyncio
async def test_json_reports_every_field(client):
    r = await client.post("/signup", json={"name": "", "age": "7", "extra": 1})
    assert await errors(r) == {
        "name": "length must be at least 1",
        "age": "must be an integer",
        "extra": "unknown field",
    }
    assert await errors(await client.post("/signup", json={})) == {
        "name": "required", "age": "required"}
    assert await errors(await client.post("/signup", json=[1])) == {"": "must be an object"}
    assert await errors(await client.post("/orders", json={"lines": "x"})) == {
        "lines": "must be an array"}
    assert await errors(await client.post("/orders", json={"lines": []})) == {
        "lines": "length must be at least 1"}
    colliding = await client.post("/orders", json={"lines.0.qty": 1, "lines": [{"sku": "a"}]})
    assert colliding.status_code == 422
    assert await errors(await client.post("/signup", json={"name": "root", "age": 1})) == {
        "name": "is reserved"}


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [
    ({"whole": 2, "ratio": 1, "flag": True, "pair": [1, "a"]},
     {"whole": 2, "ratio": 1, "flag": True, "pair": [1, "a"]}),
    ({"ratio": 10**400}, {"ratio": "must be a number"}),
    ({"pair": [1, 2]}, {"pair.1": "must be a string"}),
    ({"step": 0.3}, {"whole": 1, "ratio": 0.5, "flag": False, "pair": [0, ""]}),
    ({"step": 0.25}, {"step": "must be a multiple of 0.1"}),
    ({"step": 300000000.05}, {"step": "must be a multiple of 0.1"}),
    ({"step": 1e308}, {"step": "must be a multiple of 0.1"}),
    ({"scores": {"x": 1}, "kind": "z"}, {"whole": 1, "ratio": 0.5, "flag": False, "pair": [0, ""]}),
    ({"scores": {"x": "1"}}, {"scores.x": "must be an integer"}),
    ({"scores": [1]}, {"scores": "must be an object"}),
    ({"tags": ["a"]}, {"whole": 1, "ratio": 0.5, "flag": False, "pair": [0, ""]}),
    ({"tags": [1]}, {"tags.0": "must be a string"}),
    ({"pair": [1]}, {"pair": "must have 2 items"}),
    ({"ratio": True}, {"ratio": "must be a number"}),
    ({"flag": 1}, {"flag": "must be a boolean"}),
    ({"name": 5}, {"name": "must be a string"}),
    ({"name": "abcd"}, {"name": "length must be at most 3"}),
    ({"pct": 101}, {"pct": "must be at most 100"}),
    ({"pct": -1}, {"pct": "must be at least 0"}),
    ({"lo": 2}, {"lo": "must be less than 2"}),
    ({"lo": 1}, {"lo": "must be at least 1.5"}),
    ({"hi": 10}, {"hi": "must be at most 9"}),
    ({"even": 3}, {"even": "must be a multiple of 2"}),
])
async def test_json_types_and_constraints(client, body, expected):
    r = await client.post("/limits", json=body)
    if r.status_code == 200:
        assert r.json() == expected
    else:
        assert await errors(r) == expected


@pytest.mark.asyncio
async def test_malformed_json_stays_400(client):
    r = await client.post("/signup", content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400
    huge = b'{"name": "a", "age": ' + b"1" * 5000 + b"}"
    assert (await client.post("/signup", content=huge)).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [1, 2])
async def test_post_init_bug_is_a_server_error(client, n):
    assert (await client.post("/buggy", json={"n": n})).status_code == 500


def test_a_default_breaking_its_constraint_fails_at_registration():
    app = BlackBull()
    with pytest.raises(TypeError, match="must be greater than 0"):
        @app.route(path="/bad")
        async def bad(page: Annotated[int, Gt(0)] = 0):
            return "ok"


PositiveId = Annotated[int, Gt(0)]


@pytest.mark.asyncio
async def test_constraints_survive_an_unresolvable_annotation():
    app = BlackBull()

    @app.route(path="/a/{item_id:int}")
    async def resolved(conn: "Undefined", item_id: Annotated[int, Gt(0)]):  # noqa: F821
        return "ok"

    @app.route(path="/alias/{item_id:int}")
    async def aliased(conn: "Undefined", item_id: "PositiveId"):  # noqa: F821
        return "ok"

    @app.route(path="/bare/{item_id}")
    async def bare(conn: "Undefined", item_id: "PositiveId"):  # noqa: F821
        return "ok"

    async with served(app) as server, httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{server.server.port}") as c:
        assert (await c.get("/a/0")).status_code == 422
        assert (await c.get("/alias/0")).status_code == 422
        assert (await c.get("/bare/1")).status_code == 200
        assert (await c.get("/bare/0")).status_code == 422
    with pytest.raises(TypeError, match="item_id"):
        @BlackBull().route(path="/b/{item_id:int}")
        async def unresolved(conn: "Undefined", item_id: "Annotated[int, Missing(0)]"):  # noqa: F821
            return "ok"


def test_unsupported_constraint_fails_at_registration():
    @dataclass
    class Odd:
        n: Annotated[int, Predicate(lambda n: n % 2)]

    app = BlackBull()
    with pytest.raises(TypeError, match="unsupported constraint"):
        @app.route(methods="POST", path="/odd")
        async def odd(body: Odd):
            return "ok"


@pytest.mark.asyncio
async def test_form_converts_strings_and_ignores_unknown_fields(client):
    r = await client.post("/form", data={"csrf": "t", "name": "ann", "age": "7"})
    assert r.json() == {"name": "ann", "age": 7, "newsletter": False, "nickname": None, "consent": False}
    r = await client.post("/form", data={"name": "ann", "age": "7", "newsletter": "on", "nickname": "a",
                                         "consent": "on"})
    assert r.json() == {"name": "ann", "age": 7, "newsletter": True, "nickname": "a", "consent": True}


@pytest.mark.asyncio
async def test_form_error_keeps_values_and_field_errors(client):
    sent = {"csrf": "t", "name": "", "age": "abc"}
    assert (await client.post("/form", data=sent)).json() == {
        "errors": {"name": "length must be at least 1", "age": "must be an integer"},
        "values": sent,
    }
    assert (await client.post("/form", data={"name": "ann", "age": "0"})).json()["errors"] == {
        "age": "must be greater than 0"}
    assert (await client.post("/form", data={"name": "ann"})).json()["errors"] == {"age": "required"}
    assert (await client.post("/form", data={"name": "a", "age": "1", "newsletter": "maybe"})).json()[
        "errors"] == {"newsletter": "must be a boolean"}
    for height in ("nan", "inf", "1e999"):
        assert (await client.post("/form", data={"name": "a", "age": "1", "height": height})).json()[
            "errors"] == {"height": "must be a number"}


@pytest.mark.asyncio
async def test_unhandled_form_error_answers_422(client):
    assert await errors(await client.post("/form-unhandled", data={"name": "ann", "age": "x"})) == {
        "age": "must be an integer"}


@pytest.mark.asyncio
async def test_query_parameters_carry_constraints(client):
    assert (await client.get("/items?page=2&limit=100&q=abc")).json() == {"page": 2, "limit": 100, "q": "abc"}
    assert (await client.get("/items")).json() == {"page": 1, "limit": None, "q": ""}
    assert await errors(await client.get("/items?page=0")) == {"page": "must be greater than 0"}
    assert await errors(await client.get("/items?limit=101")) == {"limit": "must be at most 100"}
    assert await errors(await client.get("/items?limit=0")) == {"limit": "must be greater than 0"}
    assert await errors(await client.get("/items?q=abcd")) == {"q": "length must be at most 3"}
    assert await errors(await client.get("/items?page=0&q=abcd")) == {
        "page": "must be greater than 0", "q": "length must be at most 3"}
    assert (await client.get("/items?page=abc")).status_code == 400
    assert (await client.get("/items/3")).json() == {"id": 3}
    assert await errors(await client.get("/items/0")) == {"item_id": "must be greater than 0"}
    assert (await client.get("/optional/1")).json() == {"id": 1}
    assert await errors(await client.get("/optional/0")) == {"item_id": "must be greater than 0"}


@pytest.mark.asyncio
async def test_unprocessable_query_uses_the_validation_format(client):
    r = await client.request("QUERY", "/search", content=b"x", headers={"content-type": "text/plain"})
    assert await errors(r) == {"": "unknown field"}
