# HTML task manager

The [HTML task manager](https://github.com/TOKUJI/BlackBull/blob/master/examples/SimpleTaskManager/html_app.py)
uses the SQLite data layer from the JSON task manager. You can sign in, search,
add, edit and delete tasks using ordinary browser forms with JavaScript disabled.

From a BlackBull checkout, install the example's dependencies
(blackbull-session 0.3.0 or later and Jinja2):

```bash
python -m pip install -e '.[examples]'
python -m examples.SimpleTaskManager.html_app --create-user alice
export BB_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
BLACKBULL_ENV=development python -m examples.SimpleTaskManager.html_app
```

Open <http://127.0.0.1:8000/>. Both commands use `html-tasks.sqlite3` in
the working directory. Account creation prompts for a password. Search is a
bookmarkable GET. Successful writes redirect with 303, so refreshing
the resulting list repeats only the GET. The forms and the JSON API's
`POST /tasks` bind the same `TaskCreate` dataclass, so the blank-title rule
is written once.

In development the app serves `/static/tasks.css`. For deployment, terminate
HTTPS at the reverse proxy, serve `/static/` from
`examples/SimpleTaskManager/static/`, and forward other requests to the app.
Use production mode and a persistent session secret shared by all workers.
The session lives in a signed cookie: signing out deletes it from the browser,
but a copy stays valid until it expires (one hour here).
