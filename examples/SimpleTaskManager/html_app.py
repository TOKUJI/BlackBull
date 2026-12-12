"""Server-rendered companion to the JSON task manager."""
import argparse
import asyncio
import os
from getpass import getpass
from http import HTTPStatus
from pathlib import Path

from blackbull_session import SessionExtension, csrf_token, protect_form
from jinja2 import Environment, FileSystemLoader, select_autoescape

from blackbull import (
    BlackBull,
    Listener,
    RedirectResponse,
    Response,
    Tcp,
    ValidationError,
)

from . import db

ROOT = Path(__file__).parent
templates = Environment(loader=FileSystemLoader(ROOT / "html"), autoescape=select_autoescape())


def redirect(path):
    return RedirectResponse(path, status=HTTPStatus.SEE_OTHER)


def page(conn, template, status=HTTPStatus.OK, **values):
    return Response(templates.get_template(template).render(csrf=csrf_token(conn), **values),
                    status=status, headers={"cache-control": "no-store"})


async def require_user(conn, receive, send, call_next):
    if "user" in conn.state["session"]:
        await call_next(conn, receive, send)
    else:
        await send(redirect("/login"))


def create_app():
    app = BlackBull()
    SessionExtension(app, secure=os.environ.get("BLACKBULL_ENV", "").lower() != "development", max_age=3600)
    app.static("/static", ROOT / "static")
    forms = app.group(middlewares=[protect_form])
    tasks = app.group(middlewares=[require_user, protect_form])

    @app.on_startup
    async def startup():
        await db.init_db(seed_demo_user=False)

    @forms.route(methods=["GET", "POST"], path="/login")
    async def login(conn):
        if conn.method == "GET":
            return page(conn, "login.html")
        form = await conn.form()
        username = form.get("username", "")
        if not await db.verify_user(username, form.get("password", "")):
            return page(conn, "login.html", HTTPStatus.UNAUTHORIZED,
                        username=username, error="Invalid username or password")
        session = conn.state["session"]
        session.clear()
        session["user"] = username
        return redirect("/")

    @tasks.route(methods="POST", path="/logout")
    async def logout(conn):
        conn.state["session"].clear()
        return redirect("/login")

    @tasks.route(path="/")
    async def index(conn, q: str = ""):
        rows = await db.get_tasks(conn.state["session"]["user"])
        query = q.casefold()
        matches = [row for row in rows if query in row["title"].casefold()]
        return page(conn, "tasks.html", q=q, rows=matches)

    async def save(conn, task_id):
        try:
            task = await conn.form(db.TaskCreate if task_id is None else db.TaskEdit)
        except ValidationError as exc:
            return page(conn, "invalid.html", HTTPStatus.UNPROCESSABLE_ENTITY,
                        task_id=task_id, values=exc.values, errors=exc.errors)
        user = conn.state["session"]["user"]
        if task_id is None:
            await db.create_task(user, task.title)
        elif await db.update_task(user, task_id, task.title, task.completed) is None:
            return Response("Task not found", status=HTTPStatus.NOT_FOUND)
        return redirect("/")

    @tasks.route(methods="POST", path="/tasks")
    async def create(conn):
        return await save(conn, None)

    @tasks.route(methods="POST", path="/tasks/{task_id:int}")
    async def edit(conn, task_id: int):
        return await save(conn, task_id)

    @tasks.route(methods="POST", path="/tasks/{task_id:int}/delete")
    async def delete(conn, task_id: int):
        if not await db.delete_task(conn.state["session"]["user"], task_id):
            return Response("Task not found", status=HTTPStatus.NOT_FOUND)
        return redirect("/")

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--create-user", metavar="USERNAME")
    args = parser.parse_args()
    db.DB_PATH = Path("html-tasks.sqlite3")
    if args.create_user:
        password = getpass("New password: ")
        if not password:
            parser.error("Password is required")
        asyncio.run(db.init_db(seed_demo_user=False))
        if not asyncio.run(db.create_user(args.create_user, password)):
            parser.error("Username already exists")
    else:
        create_app().run(listeners=[Listener(Tcp(8000, host="127.0.0.1"))])
