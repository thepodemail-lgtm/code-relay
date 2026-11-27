#!/usr/bin/env python3
"""Code Relay setup wizard.

Run:  python3 setup.py

Opens a small setup page in your browser (on this computer only).
Fill in the boxes, click Save, and it writes the two files the relay
needs:

  roster.json                          (next to relay.py)
  ~/.config/code-relay/secret.env      (chmod 600)

Nothing is sent anywhere. The page is served on 127.0.0.1 and the
wizard exits as soon as you save. Pure Python 3 standard library.
"""

import html
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
ROSTER_FILE = os.path.join(BASE, "roster.json")
SECRET_DIR = os.path.expanduser("~/.config/code-relay")
SECRET_FILE = os.path.join(SECRET_DIR, "secret.env")
PORT = 8901
SERVICES = ["Disney+", "Hulu", "Max", "Paramount+"]

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Code Relay setup</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 2em auto; padding: 0 1em; line-height: 1.45; }}
  label {{ display: block; font-weight: 600; margin-top: 1.2em; }}
  .hint {{ font-weight: 400; color: #555; font-size: 0.9em; }}
  input[type=text], input[type=password], textarea {{ width: 100%; padding: 0.5em; margin-top: 0.3em; box-sizing: border-box; }}
  textarea {{ height: 4.5em; }}
  button {{ margin-top: 1.6em; padding: 0.7em 1.6em; font-size: 1em; cursor: pointer; }}
  .err {{ color: #b00020; font-weight: 600; }}
</style>
</head>
<body>
<h1>Code Relay setup</h1>
<p>This page runs only on your computer. Fill in the boxes and click
Save &mdash; it writes the relay&rsquo;s two config files for you.
Nothing is sent anywhere.</p>
{error}
<form method="post" action="/save">
  <label>Account email
    <span class="hint">&mdash; the Gmail address that receives the streaming codes</span>
    <input type="text" name="account" value="{account}" autocomplete="off">
  </label>
  <label>Gmail app password
    <span class="hint">&mdash; 16 letters. Google account &rarr; Security &rarr;
    2-Step Verification &rarr; App passwords. Spaces are fine, they are removed.</span>
    <input type="password" name="app_password" autocomplete="off">
  </label>
  <p style="margin-top:1.4em">Who gets codes for each service? One person
  per line, like this: <code>Alex, alex@example.com</code><br>
  <span class="hint">Today only Disney+ and Hulu send email codes, so only
  those two lists are used. The other two are saved for later.</span></p>
  {service_fields}
  <button type="submit">Save</button>
</form>
</body>
</html>
"""

DONE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Code Relay setup done</title>
<style>body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 2em auto; padding: 0 1em; line-height: 1.45; }}
code {{ background: #f0f0f0; padding: 0.1em 0.35em; }}</style></head>
<body>
<h1>You are set up.</h1>
<p>Written:</p>
<ul>
  <li><code>{roster}</code> &mdash; {people} people across {services} services</li>
  <li><code>{secret}</code> &mdash; locked to your user only (chmod 600)</li>
</ul>
<p>Now start the relay:</p>
<p><code>python3 {relay}</code></p>
<p>You should see <code>IMAP login OK - relay is live</code>. To run it
as an always-on service instead, see <code>code-relay.service</code> in
the README. You can close this window &mdash; the setup wizard has
already exited.</p>
</body>
</html>
"""


def service_fields(values=None):
    values = values or {}
    out = []
    for i, svc in enumerate(SERVICES):
        key = "svc_{}".format(i)
        val = html.escape(values.get(key, ""))
        out.append(
            '<label>{svc}\n<textarea name="{key}">{val}</textarea></label>'.format(
                svc=html.escape(svc), key=key, val=val
            )
        )
    return "\n".join(out)


def render_form(error="", account="", values=None):
    err = '<p class="err">{}</p>'.format(html.escape(error)) if error else ""
    return PAGE.format(
        error=err, account=html.escape(account), service_fields=service_fields(values)
    )


def parse_people(text):
    people = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "," in line:
            name, email = line.rsplit(",", 1)
            name, email = name.strip(), email.strip()
        else:
            name, email = "", line
        if "@" not in email:
            raise ValueError("Could not read an email address in this line: " + line)
        people.append({"name": name or email, "email": email})
    return people


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_page(self, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send_page(render_form())

    def do_POST(self):
        if self.path != "/save":
            self.send_page(render_form(), status=404)
            return
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode("utf-8"))
        get = lambda k: (form.get(k, [""])[0] or "").strip()
        account = get("account")
        password = re.sub(r"\s+", "", get("app_password"))
        values = {("svc_{}".format(i)): get("svc_{}".format(i)) for i in range(len(SERVICES))}
        if "@" not in account:
            self.send_page(render_form("Please enter the account email address.", account, values))
            return
        if not re.fullmatch(r"[A-Za-z]{16}", password):
            self.send_page(
                render_form(
                    "The app password should be 16 letters (spaces are ok). "
                    "Check it and try again.",
                    account,
                    values,
                )
            )
            return
        try:
            services = {s: parse_people(values["svc_{}".format(i)]) for i, s in enumerate(SERVICES)}
        except ValueError as e:
            self.send_page(render_form(str(e), account, values))
            return

        roster = {
            "note": "Who gets codes for each service. Written by setup.py. "
            "Edit freely; the relay re-reads this file every cycle, no restart needed.",
            "services": services,
        }
        with open(ROSTER_FILE, "w") as f:
            json.dump(roster, f, indent=2)
        os.makedirs(SECRET_DIR, exist_ok=True)
        with open(SECRET_FILE, "w") as f:
            f.write("ACCOUNT={}\nAPP_PASSWORD={}\n".format(account, password))
        os.chmod(SECRET_FILE, 0o600)

        people = sum(len(v) for v in services.values())
        used = sum(1 for v in services.values() if v)
        self.send_page(
            DONE_PAGE.format(
                roster=html.escape(ROSTER_FILE),
                secret=html.escape(SECRET_FILE),
                relay=html.escape(os.path.join(BASE, "relay.py")),
                people=people,
                services=used,
            )
        )
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def main():
    server = HTTPServer(("127.0.0.1", PORT), Handler)
    print("Code Relay setup is open in your browser at:")
    print("  http://127.0.0.1:{}/".format(PORT))
    print("Fill in the page and click Save. This window can then be closed.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    print("Setup wizard closed.")


if __name__ == "__main__":
    main()
