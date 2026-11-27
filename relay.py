#!/usr/bin/env python3
"""Claim-first household-code relay.

Watches a Gmail inbox over IMAP for streaming one-time passcode emails
(Disney+, Hulu) and re-sends each code, from the same account via SMTP,
to the people on that service's list in roster.json. Recipients never
see each other: the message is addressed to the account itself and
delivered to the list as SMTP envelope recipients.

Claim-first delivery: a passcode email does not say who requested it,
so a fresh code is HELD, not blasted. A person claims it by emailing
the account from their roster address with the word "code" and the
service name (e.g. "CODE Disney") before or just after signing in;
the matching code then goes to that person only. A code nobody claims
within FALLBACK_SECONDS is broadcast to the whole service list as a
fallback, so nobody is stranded.

Config lives in ~/.config/code-relay/secret.env (chmod 600):

    ACCOUNT=you@gmail.com
    APP_PASSWORD=xxxxxxxxxxxxxxxx

The app password is a Gmail app password (requires 2-Step
Verification on the account). Without it this watcher idles and
waits. Passwords and passcodes are never written to the log.

Pure Python 3 standard library. No dependencies.
"""
import imaplib
import json
import os
import re
import smtplib
import ssl
import time
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime

BASE = os.path.expanduser("~/code-relay")
SECRET_FILE = os.path.expanduser("~/.config/code-relay/secret.env")
STATE_FILE = os.path.join(BASE, "state.json")
ROSTER_FILE = os.path.join(BASE, "roster.json")
LOG_FILE = os.path.join(BASE, "relay.log")
ACCOUNT = os.environ.get("CODE_RELAY_ACCOUNT", "")
APP_PASSWORD_RE = re.compile(r"[A-Za-z]{16}")
TIME_FMT = "%Y-%m-%d %H:%M:%S"
POLL_SECONDS = 45
MAX_CODE_AGE_SECONDS = 20 * 60
CLAIM_TTL_SECONDS = 10 * 60
FALLBACK_SECONDS = 3 * 60
SERVICE_TOKENS = {"Disney+": ("disney",), "Hulu": ("hulu",), "TEST": ("test",)}
NOTE_BROADCAST = "You are getting this email because a sign-in passcode was requested for your shared streaming account - codes go to everyone on the plan. If you requested it, your passcode is in the message below - it expires in about 15 minutes. If you did not request it, no action is needed - just ignore this email.\n\n"
NOTE_TARGETED = "You are getting this email because you asked for a sign-in passcode for your shared streaming account. Your passcode is in the message below - it expires in about 15 minutes. Codes are now sent only to the person who asks for one, so the rest of the plan is not bothered.\n\n"

SENDERS = {
    "Disney+": ("disneyplus@trx.mail2.disneyplus.com", "Your one-time passcode for Disney+"),
    "Hulu": ("hulu@account.email.hulu.com", "Your one-time passcode for Hulu"),
}


def log(msg):
    line = f"{time.strftime(TIME_FMT)} {msg}"
    print(line, flush=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1_000_000:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_secret():
    global ACCOUNT
    password = None
    try:
        with open(SECRET_FILE) as f:
            for line in f:
                if line.startswith("APP_PASSWORD="):
                    password = line.strip().split("=", 1)[1].replace(" ", "")
                elif line.startswith("ACCOUNT="):
                    ACCOUNT = line.strip().split("=", 1)[1]
    except OSError:
        pass
    return password


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"uidvalidity": None, "seen": [], "claims_seen": [], "pending_claims": [], "held_codes": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def load_roster():
    with open(ROSTER_FILE) as f:
        return json.load(f)["services"]


def classify(msg):
    frm = msg.get("From") or ""
    subj = (msg.get("Subject") or "").strip()
    for service, (sender, subject) in SENDERS.items():
        if sender in frm and subj == subject:
            return service
    return None


def sender_email(msg):
    return parseaddr(msg.get("From") or "")[1].lower()


def message_text(msg):
    body = msg.get_body(preferencelist=("plain"))
    if body is not None:
        try:
            return body.get_content()
        except Exception:
            pass
    if msg.is_multipart():
        chunks = []
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    chunks.append(part.get_content())
                except Exception:
                    pass
        return "\n".join(chunks)
    try:
        return msg.get_content() or ""
    except Exception:
        return ""


def fetch_raw(imap, uid):
    typ, fdata = imap.uid("fetch", uid, "(RFC822)")
    if typ != "OK":
        return None
    return next((p[1] for p in fdata if isinstance(p, tuple)), None)


def email_age_seconds(msg):
    date_hdr = msg.get("Date")
    if not date_hdr:
        return None
    sent_at = parsedate_to_datetime(date_hdr)
    if sent_at is None:
        return None
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - sent_at).total_seconds()


def claim_map(roster):
    """email (lowercase) -> [(service, name), ...] for relayed services only."""
    cmap = {}
    for service in SENDERS:
        for buyer in roster.get(service, []):
            cmap.setdefault(buyer["email"].lower(), []).append(
                (service, buyer.get("name") or buyer.get("reddit") or buyer["email"]))
    return cmap


def requested_services(text_lower, eligible_services):
    found = [s for s in eligible_services
             if any(tok in text_lower for tok in SERVICE_TOKENS.get(s, (s.lower(),)))]
    if found:
        return found
    if len(eligible_services) == 1:
        return list(eligible_services)
    return []


def relay_message(raw_bytes, service, buyers, password, note=NOTE_BROADCAST):
    orig = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    new = EmailMessage()
    new["From"] = ACCOUNT
    new["To"] = ACCOUNT
    new["Subject"] = f"Your one-time passcode for {service}"
    text_part = orig.get_body(preferencelist=("plain"))
    html_part = orig.get_body(preferencelist=("html"))
    if text_part is not None:
        new.set_content(note + text_part.get_content())
    else:
        new.set_content(note)
    if html_part is not None:
        new.add_alternative(html_part.get_content(), subtype="html")
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx) as s:
        s.login(ACCOUNT, password)
        s.send_message(new, to_addrs=buyers)


def run_cycle(imap, password):
    roster = load_roster()
    state = load_state()
    imap.select("INBOX", readonly=True)
    _typ, uv_data = imap.response("UIDVALIDITY")
    uidvalidity = uv_data[0].decode() if uv_data and uv_data[0] else "?"

    if state.get("uidvalidity") != uidvalidity:
        # First run (or mailbox recreated): mark the whole backlog as seen
        # so old, expired codes are never blasted to buyers and old mail
        # from buyers is never mistaken for a live claim.
        seen = set()
        claims_seen = set()
        for sender, _subject in SENDERS.values():
            typ, data = imap.uid("search", None, "FROM", sender)
            if typ == "OK" and data and data[0]:
                seen.update(u.decode() for u in data[0].split())
        for addr in claim_map(roster):
            typ, data = imap.uid("search", None, "FROM", addr)
            if typ == "OK" and data and data[0]:
                claims_seen.update(u.decode() for u in data[0].split())
        save_state({"uidvalidity": uidvalidity, "seen": sorted(seen),
                    "claims_seen": sorted(claims_seen), "pending_claims": [],
                    "held_codes": {}})
        log(f"initialized: {len(seen)} existing passcode email(s) marked seen, none relayed")
        return

    now = time.time()
    seen = set(state.get("seen", []))
    claims_seen = set(state.get("claims_seen", []))
    pending = [c for c in state.get("pending_claims", [])
               if now - c.get("ts", 0) <= CLAIM_TTL_SECONDS]
    held = dict(state.get("held_codes", {}))
    changed = len(pending) != len(state.get("pending_claims", []))
    if changed:
        log("expired stale claim(s) dropped")

    def take_claim(service):
        for i, c in enumerate(pending):
            if c["service"] == service:
                return pending.pop(i)
        return None

    # 1) Register new claims: a roster buyer emailing the account with the
    # word "code" (or "passcode") and a service name. A passcode email
    # itself is never a claim, and neither is mail older than the claim
    # window (e.g. a backlog after downtime).
    cmap = claim_map(roster)
    for addr, eligible in cmap.items():
        typ, data = imap.uid("search", None, "FROM", addr)
        if typ != "OK" or not data or not data[0]:
            continue
        for u in data[0].split():
            uid = u.decode()
            if uid in claims_seen:
                continue
            claims_seen.add(uid)
            changed = True
            raw = fetch_raw(imap, uid)
            if raw is None:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            if sender_email(msg) != addr:
                continue
            if classify(msg) is not None:
                continue
            age = email_age_seconds(msg)
            if age is not None and age > CLAIM_TTL_SECONDS:
                continue
            text = ((msg.get("Subject") or "") + "\n" + message_text(msg)).lower()
            if "code" not in text:
                continue
            reddit_by_service = dict(eligible)
            for service in requested_services(text, [s for s, _r in eligible]):
                pending[:] = [c for c in pending
                              if not (c["service"] == service and c["email"] == addr)]
                pending.append({"service": service, "email": addr,
                                "reddit": reddit_by_service[service], "ts": now})
                log(f"claim registered: {service} code for {reddit_by_service[service]}")

    # 2) Held codes: a claimer gets theirs; an unclaimed code falls back
    # to the old broadcast once FALLBACK_SECONDS have passed.
    for service in list(held):
        entry = held[service]
        claim = take_claim(service)
        if claim is not None:
            raw = fetch_raw(imap, entry["uid"])
            if raw is not None:
                relay_message(raw, service, [claim["email"]], password, note=NOTE_TARGETED)
                log(f"relayed {service} passcode to 1 buyer(s) (claimed by {claim['reddit']})")
            else:
                log(f"held {service} code could not be re-fetched - dropped")
            seen.add(entry["uid"])
            del held[service]
            changed = True
            continue
        if now - entry["since"] >= FALLBACK_SECONDS:
            raw = fetch_raw(imap, entry["uid"])
            buyers = [b["email"] for b in roster.get(service, [])]
            if raw is not None and buyers:
                relay_message(raw, service, buyers, password)
                log(f"relayed {service} passcode to {len(buyers)} buyer(s) (no claim - fallback broadcast)")
            seen.add(entry["uid"])
            del held[service]
            changed = True

    # 3) New passcode emails: claimed ones go to the claimer at once;
    # unclaimed ones are held for step 2 of a later cycle.
    for service, (sender, _subject) in SENDERS.items():
        typ, data = imap.uid("search", None, "FROM", sender)
        if typ != "OK" or not data or not data[0]:
            continue
        for u in data[0].split():
            uid = u.decode()
            if uid in seen:
                continue
            if held.get(service, {}).get("uid") == uid:
                continue
            raw = fetch_raw(imap, uid)
            if raw is None:
                continue
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            if classify(msg) != service:
                seen.add(uid)
                changed = True
                continue
            age = email_age_seconds(msg)
            if age is not None and age > MAX_CODE_AGE_SECONDS:
                log(f"{service} code email too old to relay (arrived {msg.get('Date')}) - skipped")
                seen.add(uid)
                changed = True
                continue
            buyers = [b["email"] for b in roster.get(service, [])]
            if not buyers:
                log(f"{service} code arrived but that roster is empty - not relayed")
                seen.add(uid)
                changed = True
                continue
            if service in held:
                # A fresher code supersedes the held one; services
                # generally honor only the newest code.
                seen.add(held[service]["uid"])
                del held[service]
                log(f"newer {service} code superseded a held code")
            claim = take_claim(service)
            if claim is not None:
                relay_message(raw, service, [claim["email"]], password, note=NOTE_TARGETED)
                log(f"relayed {service} passcode to 1 buyer(s) (claimed by {claim['reddit']})")
                seen.add(uid)
            else:
                held[service] = {"uid": uid, "since": now}
                log(f"{service} passcode held - waiting for a claim (fallback broadcast in {FALLBACK_SECONDS // 60} min if unclaimed)")
            changed = True
    if changed:
        state.update({"seen": sorted(seen), "claims_seen": sorted(claims_seen),
                      "pending_claims": pending, "held_codes": held})
        save_state(state)


def main():
    log("watcher started")
    imap = None
    waiting_logged = False
    last_bad = None
    while True:
        password = load_secret()
        if password and not APP_PASSWORD_RE.fullmatch(password):
            # Never offer Google a malformed value: repeated failed logins
            # can trip account security alerts. Wait for a clean re-paste.
            if password != last_bad:
                log("saved value is not shaped like an app password (16 letters) - ignoring it, waiting for a clean value in secret.env")
                last_bad = password
            password = None
        if password and not ACCOUNT:
            if not waiting_logged:
                log("ACCOUNT is not set - add ACCOUNT=you@gmail.com to secret.env (or set CODE_RELAY_ACCOUNT)")
            password = None
        if not password:
            if not waiting_logged:
                log("no app password yet - waiting (add APP_PASSWORD to ~/.config/code-relay/secret.env)")
                waiting_logged = True
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass
                imap = None
            time.sleep(30)
            continue
        waiting_logged = False
        try:
            if imap is None:
                imap = imaplib.IMAP4_SSL("imap.gmail.com")
                imap.login(ACCOUNT, password)
                log("IMAP login OK - relay is live")
            run_cycle(imap, password)
        except imaplib.IMAP4.error as e:
            log(f"IMAP error: {e} - will retry in 60s")
            imap = None
            time.sleep(60)
            continue
        except (OSError, smtplib.SMTPException) as e:
            log(f"network/SMTP error: {e} - will retry shortly")
            imap = None
            time.sleep(30)
            continue
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
