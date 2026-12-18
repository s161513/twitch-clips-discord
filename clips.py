"""Post nieuwe Twitch-clips van kijkers naar een Discord-webhook.

Draait via GitHub Actions (zie .github/workflows/clips.yml).
Nodig in de omgeving: TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET, DISCORD_WEBHOOK.
Status (welke clips al gepost zijn) staat in gepost.json, dat de workflow terug commit.
"""
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request

KANAAL = os.environ.get("TWITCH_KANAAL", "jekkermeister")
STATUS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gepost.json")
TERUG_DAGEN = 3       # zo ver terug kijken (Twitch toont clips soms later in de API)
BEWAAR_DAGEN = 14     # zo lang een gepost clip-ID onthouden
KEEPALIVE_DAGEN = 30  # GitHub zet geplande workflows uit na 60 dagen zonder commits
UA = "DiscordBot (twitch-clips-discord, 1.0)"


def nu():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def vraag(url, data=None, headers=None, methode=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=methode)
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        return json.loads(body) if body else None


def token(cid, secret):
    q = urllib.parse.urlencode({"client_id": cid, "client_secret": secret,
                                "grant_type": "client_credentials"})
    return vraag("https://id.twitch.tv/oauth2/token?" + q, data=b"", methode="POST")["access_token"]


def helix(pad, params, cid, tok):
    url = "https://api.twitch.tv/helix/" + pad + "?" + urllib.parse.urlencode(params)
    return vraag(url, headers={"Client-Id": cid, "Authorization": "Bearer " + tok})


def clips_ophalen(bid, cid, tok):
    params = {"broadcaster_id": bid, "started_at": iso(nu() - dt.timedelta(days=TERUG_DAGEN)),
              "ended_at": iso(nu() + dt.timedelta(hours=1)), "first": 100}
    alle = []
    while True:
        r = helix("clips", params, cid, tok)
        alle += r["data"]
        cursor = r.get("pagination", {}).get("cursor")
        if not cursor or not r["data"]:
            return alle
        params["after"] = cursor


def lees_status():
    if not os.path.exists(STATUS):
        return None
    with open(STATUS, encoding="utf-8") as f:
        return json.load(f)


def schrijf_status(st):
    with open(STATUS, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


def bericht(c):
    titel = c["title"].replace("*", "\\*").replace("_", "\\_")
    return f"🎬 **{titel}**\nGeclipt door **{c['creator_name']}**\n{c['url']}"


def live_melding(st, bid, cid, tok):
    """Post een melding als het kanaal live is en die stream nog niet gemeld werd."""
    hook = os.environ.get("DISCORD_WEBHOOK_LIVE")
    if not hook:
        print("Live-melding staat uit (geen DISCORD_WEBHOOK_LIVE)")
        return False
    streams = helix("streams", {"user_id": bid}, cid, tok)["data"]
    if not streams:
        print("Niet live")
        return False
    s = streams[0]
    if st.get("live_id") == s["id"]:
        print("Live, al gemeld")
        return False
    # Korte onderbreking (stream valt weg en start opnieuw): niet opnieuw melden.
    vorige = st.get("live_gemeld", "")
    if vorige and vorige > iso(nu() - dt.timedelta(minutes=30)):
        print("Nieuwe stream-ID, maar net nog gemeld: overgeslagen")
        st["live_id"] = s["id"]
        return True
    ping = os.environ.get("LIVE_PING", "").strip()
    tekst = f"🔴 **{s['user_name']} is live!**\n{s['title']}"
    if s.get("game_name"):
        tekst += f"\n🎮 {s['game_name']}"
    tekst += f"\nhttps://twitch.tv/{s['user_login']}"
    if ping:
        tekst = ping + " " + tekst
    toegestaan = {"parse": []}
    if "@everyone" in ping or "@here" in ping:
        toegestaan["parse"].append("everyone")
    rollen = [r for r in ping.replace("<@&", " ").replace(">", " ").split() if r.isdigit()]
    if rollen:
        toegestaan["roles"] = rollen
    vraag(hook, data={"content": tekst, "allowed_mentions": toegestaan}, methode="POST")
    print(f"Live gemeld: {s['title']}")
    st["live_id"] = s["id"]
    st["live_gemeld"] = iso(nu())
    return True


def main():
    try:
        cid = os.environ["TWITCH_CLIENT_ID"]
        secret = os.environ["TWITCH_CLIENT_SECRET"]
        hook = os.environ["DISCORD_WEBHOOK"]
    except KeyError as e:
        sys.exit(f"Ontbrekend secret: {e.args[0]}")

    tok = token(cid, secret)
    users = helix("users", {"login": KANAAL}, cid, tok)["data"]
    if not users:
        sys.exit(f"Twitch-kanaal {KANAAL} niet gevonden")
    bid = users[0]["id"]

    st = lees_status()
    eerste_keer = st is None
    st = st or {"gepost": {}, "bijgewerkt": iso(nu())}

    live_gewijzigd = False
    if os.environ.get("TEST") != "true":
        try:
            live_gewijzigd = live_melding(st, bid, cid, tok)
        except Exception as e:  # een fout hier mag de clips niet tegenhouden
            print(f"Live-melding mislukt: {e}")

    clips = clips_ophalen(bid, cid, tok)
    clips.sort(key=lambda c: c["created_at"])
    nieuw = [c for c in clips if c["id"] not in st["gepost"] and c["creator_id"] != bid]

    if os.environ.get("TEST") == "true":
        # Testrun: post de nieuwste clip van een kijker, ook als die al gepost is.
        kijkers = [c for c in clips if c["creator_id"] != bid]
        if not kijkers:
            sys.exit("Test: geen clips van kijkers in de laatste dagen")
        c = kijkers[-1]
        vraag(hook, data={"content": bericht(c), "allowed_mentions": {"parse": []}}, methode="POST")
        print(f"Test gepost: {c['title']} ({c['creator_name']})")
        return

    if eerste_keer:
        # Eerste run: bestaande clips alleen onthouden, niet allemaal ineens posten.
        print(f"Eerste run: {len(nieuw)} bestaande clips onthouden zonder te posten")
        for c in nieuw:
            st["gepost"][c["id"]] = c["created_at"]
    else:
        for c in nieuw:
            vraag(hook, data={"content": bericht(c), "allowed_mentions": {"parse": []}},
                  methode="POST")
            st["gepost"][c["id"]] = c["created_at"]
            print(f"Gepost: {c['title']} ({c['creator_name']})")
        if not nieuw:
            print("Geen nieuwe clips")

    grens = iso(nu() - dt.timedelta(days=BEWAAR_DAGEN))
    st["gepost"] = {k: v for k, v in st["gepost"].items() if v >= grens}
    if eerste_keer or nieuw or live_gewijzigd or st["bijgewerkt"] < iso(nu() - dt.timedelta(days=KEEPALIVE_DAGEN)):
        st["bijgewerkt"] = iso(nu())
    schrijf_status(st)


if __name__ == "__main__":
    main()
