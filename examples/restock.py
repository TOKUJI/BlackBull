"""One rule, two entrances: a positive quantity from an HTML form or a JSON API.

``Restock`` states the rule once; the form, the API and /openapi.json follow it.
No sign-in or CSRF protection here: SimpleTaskManager/html_app.py shows both.

    python examples/restock.py
"""
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from typing import Annotated

from annotated_types import Gt

from blackbull import BlackBull, RedirectResponse, Response, ValidationError

stock = {"apples": 0}


@dataclass
class Restock:
    quantity: Annotated[int, Gt(0)]


def page(values, errors, status=HTTPStatus.OK):
    error = f'<span role="alert">{escape(errors["quantity"])}</span>' if "quantity" in errors else ""
    return Response(f"""<!doctype html><title>Restock</title>
<p>Apples in stock: {stock["apples"]}</p>
<form method="post"><label>Quantity <input name="quantity" value="{escape(values.get("quantity", ""))}"></label>
{error}<button>Restock</button></form>""", status=status)


def create_app():
    app = BlackBull()

    @app.route(methods=["GET", "POST"], path="/")
    async def form(conn):
        if conn.method == "GET":
            return page({}, {})
        try:
            order = await conn.form(Restock)
        except ValidationError as exc:
            return page(exc.values, exc.errors, HTTPStatus.UNPROCESSABLE_ENTITY)
        stock["apples"] += order.quantity
        return RedirectResponse("/", status=HTTPStatus.SEE_OTHER)

    @app.route(methods="POST", path="/api/restock")
    async def api(order: Restock) -> dict[str, int]:
        stock["apples"] += order.quantity
        return stock

    app.enable_openapi(title="Restock")
    return app


if __name__ == "__main__":
    create_app().run(port=8000)
