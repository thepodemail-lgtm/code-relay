# Code Relay

**Claim-first delivery of streaming sign-in codes.**

When someone on your shared Disney+ or Hulu plan signs in on a new TV or
phone, the one-time passcode goes to the account holder's email — and it
expires in about 15 minutes. The person who needs it is rarely the person
who got the email.

Code Relay watches that inbox and passes the code on. What makes it
different from a plain forwarder: **the code is held, not blasted.**

1. A code arrives. The relay holds it.
2. The person signing in claims it: they email the account from their own
   address with `CODE DISNEY` (or `CODE HULU`) — best sent right before
   signing in.
3. The code goes to that one person, usually within a minute.
4. Nobody claims it within 3 minutes? It goes out to the whole service
   list as a fallback, so nobody is ever locked out.

Recipients never see each other. Codes and passwords are never written to
the log. Pure Python 3 standard library — nothing to install.

## What you need

- A Gmail account that receives the streaming codes, with
  [2-Step Verification](https://support.google.com/accounts/answer/185839)
  on and an
  [app password](https://support.google.com/accounts/answer/185833)
  created for this tool.
- Any always-on computer: a spare laptop, a Raspberry Pi, a tiny cloud VM.
- Python 3.

## Setup

**Easy way — the setup wizard.** Copy `relay.py` and `setup.py` to the
computer that will run the relay, then:

```sh
python3 setup.py
```

It opens a small page in your browser (on that computer only). Type in
the account email, the Gmail app password, and who gets which codes,
click Save, and it writes both config files for you and exits. Then
start the relay:

```sh
python3 relay.py
```

You should see `IMAP login OK - relay is live`.

**Manual way.** If you would rather write the files yourself:

```sh
mkdir -p ~/code-relay ~/.config/code-relay
cp relay.py ~/code-relay/
cp roster.example.json ~/code-relay/roster.json
```

Edit `~/code-relay/roster.json`: for each service, list the people who
should get its codes (`email` + a display `name`).

Create `~/.config/code-relay/secret.env` (keep the permissions tight):

```
ACCOUNT=you@gmail.com
APP_PASSWORD=your16letterapppassword
```

```sh
chmod 600 ~/.config/code-relay/secret.env
python3 ~/code-relay/relay.py
```

Either way: the roster is re-read every cycle, so edits take effect
without a restart. To run it as a service, see `code-relay.service`
(systemd user unit).

## How people claim a code

They send an email to the account address, from the address listed for
them in the roster, with `CODE DISNEY` or `CODE HULU` in the subject or
body. A claim is good for 10 minutes. One claim gets one code; if a code
expires, sign in again to trigger a new one and claim again.

## Tunables (top of relay.py)

| Setting | Default | Meaning |
| --- | --- | --- |
| `POLL_SECONDS` | 45 | How often the inbox is checked |
| `CLAIM_TTL_SECONDS` | 10 min | How long a claim stays valid |
| `FALLBACK_SECONDS` | 3 min | When an unclaimed code is broadcast |
| `MAX_CODE_AGE_SECONDS` | 20 min | Codes older than this are never sent |

## Notes

- Today only Disney+ and Hulu send email passcodes in a form the relay
  recognizes (exact sender + subject match, on purpose, so nothing else
  in the inbox is ever forwarded). Password resets and other mail are
  never touched.
- On first run the existing inbox backlog is marked as seen, so old
  expired codes are never sent.
- Use it within each service's sharing rules — your household, or the
  seats on your plan.

## License

MIT — see `LICENSE`.
