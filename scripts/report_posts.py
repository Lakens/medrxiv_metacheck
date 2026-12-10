# Posts each new Metacheck report of this site on Mastodon and on Bluesky,
# from the Metacheck accounts (@metacheck@mastodon.social and
# metacheck.bsky.social), which also post the reports of the other preprint
# servers checked this way. Called by update.py at the start of each run;
# uses only the Python standard library.
#
#   python scripts/report_posts.py --show [N]   print the posts for the N
#                     newest reports that would be posted; sends nothing and
#                     needs no key
#
# Switched on by environment variables (GitHub secrets in the workflow), each
# network by itself:
#   MASTODON_METACHECK_TOKEN, MASTODON_METACHECK_SERVER   the Mastodon account's
#                     access key and its server (https://mastodon.social)
#   BLUESKY_METACHECK_HANDLE, BLUESKY_METACHECK_PASSWORD  the Bluesky account's
#                     name and an "app password" made for it
# Without them nothing is posted and nothing changes.
#
# What is posted (Daniel, 10 December 2026), on Mastodon:
#     Metacheck report for a <server> preprint: <title>
#     a red, yellow or green circle for each such result of the report
#     <the report page's address>
#     These reports are used to improve and validate Metacheck.
# and on Bluesky the same without the last line (a post there holds 300
# characters), which is in the post's preview card instead. The card, on
# both networks, is the picture of the report page's top (report_card.py).
# Which reports: version 1 of a preprint, checked at most 3 days after it was
# first posted (so not the older preprints the runs work through, nor checks
# done again), first checked after posting was switched on, and posted at most
# 30 days after the preprint. ONLY_RED: only reports with at least one red
# result (medRxiv, whose many reports would otherwise fill the accounts). A
# report is posted at the start of the run after the one that made it, when
# its page answers on the website: pages go on the website at the end of a
# run.
#
# data/posted.json keeps what was posted, so nothing is posted twice:
#   "since": when posting was switched on
#   "reports": {"<id>": {"mastodon": {"id", "url", "at"} or null (not yet sent),
#                        "bluesky": {"uri", "cid", "url", "at"} or null}}
#     a post the network refused for good (the text is not accepted) is
#     {"error", "at"} instead, and is not tried again
#   "mastodon_problem", "bluesky_problem": {"since", "error"} while posting on
#     that network fails for another reason (the key is refused, the server
#     does not answer, too many posts); the posts wait and are tried again in
#     the next run, and watch.py reports it. null when the last attempt worked.
# A failure here never stops the checking of preprints.

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

# ── this site ──
SITE = "https://lakens.github.io/medrxiv_metacheck"    # the report pages
SERVER = "medRxiv"                                       # in "a medRxiv preprint"
ARTICLE = "a"                                            # "an" before a vowel sound
ONLY_RED = True                                         # only reports with a red result
# ──

UA = f"metacheck report posts ({SITE})"
PURPOSE = "These reports are used to improve and validate Metacheck."
CIRCLES = (("red", "\U0001F534"), ("yellow", "\U0001F7E1"), ("green", "\U0001F7E2"))
FIRST_DAYS = 3          # a report made later than this after the preprint is not posted
REPORT_DAYS = 30        # nor one older than this, counted from the preprint
PAUSE_SECONDS = 1       # between two posts
MASTODON_CHARACTERS, MASTODON_LINK = 500, 23   # when the server cannot be asked
BLUESKY_CHARACTERS = 300                       # a link counts in full
PDS = "https://bsky.social"
RECENT = 100            # the Bluesky account's newest posts read to see what was sent already
MAX_PICTURE = 1000000   # bytes; Bluesky refuses a larger picture

bluesky_session = {}
bluesky_recent = {}


class PostError(Exception):
    def __init__(self, message, final=False):
        super().__init__(message)
        self.final = final      # the network will not accept this post, however often it is sent


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp():
    return now().isoformat(timespec="seconds")


def when(s):
    t = dt.datetime.fromisoformat(str(s).strip().replace(" ", "T").replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def mastodon_on():
    return bool(os.environ.get("MASTODON_METACHECK_TOKEN") and os.environ.get("MASTODON_METACHECK_SERVER"))


def bluesky_on():
    return bool(os.environ.get("BLUESKY_METACHECK_HANDLE") and os.environ.get("BLUESKY_METACHECK_PASSWORD"))


# ── the text ──

def clean(title):
    # the title on one line
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(title or ""))).strip()


def circles(line):
    # a red, yellow or green circle for each such result, red first
    lights = list((line.get("lights") or {}).values())
    return "".join(circle * lights.count(key) for key, circle in CIRCLES)


def text(title, link, results, purpose, max_characters, link_characters):
    # the post; the title is shortened, ending in "…", when the post would be
    # longer than the network allows. Counted in characters (code points),
    # which is never less than either network counts.
    head = f"Metacheck report for {ARTICLE} {SERVER} preprint: "
    rest = "\n" + (results + "\n" if results else "") + "{link}" + ("\n" + purpose if purpose else "")
    title = clean(title)
    room = max_characters - len(head) - len(rest.format(link="")) - link_characters
    if len(title) > room:
        title = title[:max(room - 1, 0)].rstrip() + "…"
    return head + title + rest.format(link=link)


def mastodon_text(line, link, limits=(MASTODON_CHARACTERS, MASTODON_LINK)):
    # "@" before a name would notify that account: a zero-width space between
    title = re.sub(r"@(?=\w)", "@​", clean(line["title"]))
    return text(title, link, circles(line), PURPOSE, *limits)


def bluesky_text(line, link):
    return text(line["title"], link, circles(line), "", BLUESKY_CHARACTERS, len(link))


# ── the web ──

def request(url, data=None, headers=None, method=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get_content_type()


def page_answers(url):
    try:
        request(url, timeout=30)
        return True
    except Exception:
        return False


def page_card(link):
    # the title, description and picture the page gives for its preview card
    try:
        page, _ = request(link, timeout=30)
    except Exception:
        return {}
    found = {}
    for tag in re.findall(r"<meta\b[^>]*>", page.decode("utf-8", "replace"), flags=re.I):
        name = re.search(r'\bproperty\s*=\s*"og:(title|description|image)"', tag, flags=re.I)
        content = re.search(r'\bcontent\s*=\s*"([^"]*)"', tag, flags=re.I)
        if name and content:
            found.setdefault(name.group(1).lower(), html.unescape(content.group(1)))
    return found


# ── Mastodon ──

def mastodon_server():
    return os.environ["MASTODON_METACHECK_SERVER"].rstrip("/")


def mastodon_limits():
    try:
        body, _ = request(f"{mastodon_server()}/api/v2/instance", timeout=30)
        conf = json.loads(body)["configuration"]["statuses"]
        return int(conf["max_characters"]), int(conf["characters_reserved_per_url"])
    except Exception:
        return MASTODON_CHARACTERS, MASTODON_LINK


def mastodon_send(status, key):
    # one public post; `key`: the server answers a second request with the
    # same key (within an hour) with the post the first one made
    form = urllib.parse.urlencode({"status": status, "visibility": "public", "language": "en"}).encode("utf-8")
    try:
        body, _ = request(f"{mastodon_server()}/api/v1/statuses", form, method="POST",
                          headers={"Authorization": "Bearer " + os.environ["MASTODON_METACHECK_TOKEN"],
                                   "Idempotency-Key": key})
    except urllib.error.HTTPError as e:
        raise PostError(f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}", e.code in (404, 422))
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise PostError(f"{type(e).__name__}: {e}")
    res = json.loads(body)
    return {"id": str(res["id"]), "url": res.get("url"), "at": stamp()}


# ── Bluesky ──

def bluesky_call(method, body=None, token=None, content_type="application/json", query=""):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": content_type} if data is not None else {}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        res, _ = request(f"{PDS}/xrpc/{method}{query}", data, headers, "GET" if data is None else "POST")
        return json.loads(res)
    except urllib.error.HTTPError as e:
        said = e.read()[:300].decode("utf-8", "replace")
        try:
            name = json.loads(said).get("error")
        except ValueError:
            name = None
        raise PostError(f"HTTP {e.code}: {said}", e.code == 400 and name not in ("ExpiredToken", "InvalidToken"))
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise PostError(f"{type(e).__name__}: {e}")


def bluesky_login():
    # once per run (Bluesky allows few logins per day)
    if not bluesky_session:
        bluesky_session.update(bluesky_call("com.atproto.server.createSession",
                                            {"identifier": os.environ["BLUESKY_METACHECK_HANDLE"],
                                             "password": os.environ["BLUESKY_METACHECK_PASSWORD"]}))
    return bluesky_session


def bluesky_address(uri):
    return f'https://bsky.app/profile/{bluesky_login()["handle"]}/post/{uri.rsplit("/", 1)[1]}'


def bluesky_sent_already():
    # {link: post} of the account's newest posts with a card: Bluesky, unlike
    # Mastodon, accepts the same post twice
    if not bluesky_recent:
        s = bluesky_login()
        res = bluesky_call("com.atproto.repo.listRecords", token=s["accessJwt"],
                           query=f'?repo={s["did"]}&collection=app.bsky.feed.post&limit={RECENT}')
        for rec in res.get("records", []):
            link = ((rec.get("value", {}).get("embed") or {}).get("external") or {}).get("uri")
            if link:
                bluesky_recent.setdefault(link, {"uri": rec["uri"], "cid": rec["cid"],
                                                 "url": bluesky_address(rec["uri"]),
                                                 "at": rec["value"].get("createdAt") or stamp()})
        bluesky_recent.setdefault("", None)     # read once, also when there is nothing
    return bluesky_recent


def bluesky_send(line, link):
    before = bluesky_sent_already()
    if link in before:
        return dict(before[link])
    s = bluesky_login()
    card = page_card(link)
    external = {"uri": link,
                "title": clean(card.get("title") or f"MetaCheck Report: {line['title']}")[:300],
                "description": card.get("description") or PURPOSE}
    if card.get("image"):
        try:
            data, kind = request(card["image"], timeout=30)
            if len(data) <= MAX_PICTURE and kind in ("image/jpeg", "image/png", "image/webp"):
                external["thumb"] = bluesky_call("com.atproto.repo.uploadBlob", data, s["accessJwt"], kind)["blob"]
        except PostError as e:
            if not e.final:
                raise
        except Exception:
            pass        # the post goes without a picture
    status = bluesky_text(line, link)
    start = len(status[:status.index(link)].encode("utf-8"))
    record = {"$type": "app.bsky.feed.post", "text": status, "langs": ["en"],
              "createdAt": stamp().replace("+00:00", "Z"),
              "facets": [{"index": {"byteStart": start, "byteEnd": start + len(link.encode("utf-8"))},
                          "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link}]}],
              "embed": {"$type": "app.bsky.embed.external", "external": external}}
    res = bluesky_call("com.atproto.repo.createRecord", token=s["accessJwt"],
                       body={"repo": s["did"], "collection": "app.bsky.feed.post", "record": record})
    made = {"uri": res["uri"], "cid": res["cid"], "url": bluesky_address(res["uri"]), "at": stamp()}
    before[link] = made
    return made


# ── which reports, and the record of what was posted ──

def load(data_dir):
    try:
        with open(os.path.join(data_dir, "posted.json"), encoding="utf-8") as f:
            posted = json.load(f)
    except FileNotFoundError:
        posted = {}
    for key, empty in (("since", None), ("reports", {}), ("mastodon_problem", None), ("bluesky_problem", None)):
        posted.setdefault(key, empty)
    return posted


def save(data_dir, posted):
    path = os.path.join(data_dir, "posted.json")
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(posted, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(path + ".tmp", path)


def to_post(line, since):
    # True when this report is one to post (see the top of this file)
    try:
        if not line.get("report_page") or int(line.get("version") or 0) != 1:
            return False
        published, checked = when(line["published"]), when(line["checked"])
    except (KeyError, TypeError, ValueError):
        return False
    if checked < since or (checked - published).total_seconds() > FIRST_DAYS * 86400:
        return False
    if (now() - published).total_seconds() > REPORT_DAYS * 86400:
        return False
    return not ONLY_RED or "red" in (line.get("lights") or {}).values()


def note_new(posted, index):
    # adds the reports to post that are not noted yet; returns how many
    since = when(posted["since"])
    n = 0
    for osf_id, line in sorted(index.items(), key=lambda kv: str(kv[1].get("checked"))):
        if osf_id not in posted["reports"] and to_post(line, since):
            posted["reports"][osf_id] = {"mastodon": None, "bluesky": None}
            n += 1
    return n


def post_all(posted, index, data_dir, network, send):
    # sends the posts of one network not yet sent; stops at a failure that is
    # not about one post (it is tried again in the next run)
    problem = network + "_problem"
    for osf_id, done in posted["reports"].items():
        line = index.get(osf_id)
        if done.get(network) is not None or not line:
            continue
        if (now() - when(line["published"])).total_seconds() > REPORT_DAYS * 86400:
            continue
        link = f"{SITE}/{osf_id}/"
        if not page_answers(link):
            continue
        try:
            done[network] = send(osf_id, line, link)
            posted[problem] = None
        except PostError as e:
            print(f"{network}: the post of {osf_id} failed: {e}", flush=True)
            if e.final:
                done[network] = {"error": str(e), "at": stamp()}
            else:
                posted[problem] = {"since": (posted[problem] or {}).get("since") or stamp(), "error": str(e)}
                save(data_dir, posted)
                return
        save(data_dir, posted)      # after each post, so a run that stops here does not post it again
        time.sleep(PAUSE_SECONDS)


def run(data_dir, index):
    # Called by update.py with its index ({id: line of data/index.json}).
    # Returns True when data/posted.json changed. Never raises: a failure here
    # must not stop the checking of preprints.
    if not (mastodon_on() or bluesky_on()):
        return False
    try:
        posted = load(data_dir)
        before = json.dumps(posted, sort_keys=True)
        if posted["since"] is None:
            posted["since"] = stamp()
        note_new(posted, index)
        if mastodon_on():
            limits = mastodon_limits()
            post_all(posted, index, data_dir, "mastodon",
                     lambda osf_id, line, link: mastodon_send(mastodon_text(line, link, limits),
                                                              f"metacheck report {SITE} {osf_id}"))
        if bluesky_on():
            post_all(posted, index, data_dir, "bluesky", lambda osf_id, line, link: bluesky_send(line, link))
        if json.dumps(posted, sort_keys=True) == before:
            return False
        save(data_dir, posted)
        return True
    except Exception as e:
        print(f"Posting the reports went wrong ({type(e).__name__}: {e}); the checks go on.", flush=True)
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--show", nargs="?", type=int, const=5, default=5, metavar="N",
                        help="print the posts for the N newest reports that would be posted; sends nothing")
    parser.add_argument("--data-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data"))
    args = parser.parse_args()
    with open(os.path.join(args.data_dir, "index.json"), encoding="utf-8") as f:
        index = {p["id"]: p for p in json.load(f)["papers"]}
    # as if posting had been switched on 30 days ago
    posted = {"since": (now() - dt.timedelta(days=REPORT_DAYS)).isoformat(), "reports": {}}
    note_new(posted, index)
    chosen = list(posted["reports"])[-args.show:]
    print(f"{len(posted['reports'])} reports of the last {REPORT_DAYS} days would be posted"
          + (" (only those with a red result)" if ONLY_RED else "") + "; the newest:\n")
    for osf_id in chosen:
        link = f"{SITE}/{osf_id}/"
        print(f"--- Mastodon\n{mastodon_text(index[osf_id], link)}\n--- Bluesky\n{bluesky_text(index[osf_id], link)}\n")


if __name__ == "__main__":
    sys.exit(main())
