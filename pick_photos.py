"""Pick athlete photos for a post from the PWA Drive, by eye.

Builds a contact sheet of *every* candidate frame for each rider, shown as the
1080x1350 slide it would become, and serves it on localhost so that clicking
Save writes the photos and the json straight into the repo.

    python pick_photos.py --event 124 --score-type Wave --sex Women
    python pick_photos.py --event 122 --athletes 49,68,97,19

Why a browser and not a model choosing: scanning fifty thumbnails is a
three-second job for a person and an expensive, error-prone one for a model,
which is how the first Tenerife and Gran Canaria posts ended up with photos
picked out of an arbitrary sample of six.
"""

import argparse
import glob
import json
import mimetypes
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from pipeline import post_flow
from pipeline.api import fetch_event, fetch_event_top_scores
from pipeline.helpers import ordinal
from pipeline.photo_picker import (
    cheapest_copies,
    credit_for,
    find_year_root,
    install_photo,
    match_event_folder,
    matches_token,
    merge_json_entry,
    sail_tokens,
    thumbnail_for,
)
from pipeline.photo_sheet import render_sheet

PHOTOS_DIR = Path("assets/photos")
CACHE_DIR = Path(".cache/photo_picker")
REPO_ROOT = Path(__file__).resolve().parent
BACKLOG = str(REPO_ROOT / "content_backlog.yaml")

FOCUS_COMMENT = ("object-position per athlete, set from the picker's crop slider. "
                 "A landscape frame keeps its full height at 1080x1350 and loses "
                 "about half its width, so the X value is what matters.")
CREDITS_COMMENT = ("Photographer per photo, resolved from the filename then the "
                   "file's own XMP. Entries marked unconfirmed carry no credit "
                   "tag anywhere: confirm before crediting them.")
FACE_CREDITS_COMMENT = ("Photographer per headshot, resolved from the filename "
                        "then the file's own XMP. Entries marked unconfirmed "
                        "carry no credit tag anywhere: confirm before "
                        "crediting them.")
# Frames offered per rider, per slot. Each one streams off the Drive.
MAX_FRAMES = 10


def _athlete_index(event_id, sex):
    """athlete_id -> API record, for sail numbers and countries."""
    import requests

    from pipeline.api import API_BASE_URL
    params = {"sex": sex} if sex else {}
    resp = requests.get(f"{API_BASE_URL}/events/{event_id}/athletes",
                        params=params, timeout=30)
    resp.raise_for_status()
    return {a["athlete_id"]: a for a in resp.json().get("athletes", [])}


def _db_sails(athlete_ids) -> dict:
    """athlete_id -> {sail_number, country} read from the results table.

    The API only rosters the disciplines it covers, which at Sylt is the wave
    event: none of the historic slalom fleet is in it, so every one of them
    came back without a sail and matched no frame. The results table has
    them, keyed through ATHLETE_SOURCE_IDS.

    Most-used sail per rider, not the latest. A sail changes hands and a
    rider's own number changes over a career; the one they raced under most
    is the one most of the archive is filed under.
    """
    if not athlete_ids:
        return {}
    from pipeline.db import run_query

    holes = ", ".join(["%s"] * len(athlete_ids))
    rows = run_query(f"""
        SELECT asi.athlete_id AS aid,
               r.sail_number  AS sail,
               a.nationality  AS country,
               COUNT(*)       AS n
        FROM PWA_IWT_RESULTS r
        JOIN ATHLETE_SOURCE_IDS asi
          ON asi.source = 'PWA' AND asi.source_id = r.athlete_id
        LEFT JOIN ATHLETES a ON a.id = asi.athlete_id
        WHERE asi.athlete_id IN ({holes})
          AND r.sail_number IS NOT NULL AND r.sail_number <> ''
        GROUP BY asi.athlete_id, r.sail_number, a.nationality
        ORDER BY aid, n DESC
    """, tuple(athlete_ids))

    # The country is only here to expand the sail token: "F-465" has to reach
    # FRA465, which is how every one of Nicolas Goyard's frames is filed. The
    # same riders missing a nationality in ATHLETES are the ones the slide
    # overrides, so read it from there rather than leaving the token short.
    from pipeline.sylt_kings import NATIONALITY_OVERRIDES

    best = {}
    for row in rows:
        best.setdefault(row["aid"], {
            "sail_number": row["sail"],
            "country": (row["country"]
                        or NATIONALITY_OVERRIDES.get(row["aid"], "")),
        })
    return best


def _event_dir(event_id):
    """The Drive folder holding this event's photos, plus its name and year."""
    event = fetch_event(event_id)
    name = event.get("event_name") or event.get("name") or ""
    year = (event.get("date_start") or "")[:4] or event.get("year")
    if not year:
        return None, name, year

    root = find_year_root(year)
    if not root:
        return None, name, year

    folders = [p.name for p in root.iterdir() if p.is_dir()]
    match = match_event_folder(name, folders)
    return (root / match if match else None), name, year


def _riders_from_scores(event_id, score_type, sex, top):
    """One slot per top-N score, in slide order.

    A rider with two top scores gets two slots, keyed ``{id}`` then ``{id}-2``:
    the carousel gives each score its own slide and looks for those keys
    (``pipeline/carousel.py``), so each can carry a different photo.
    """
    data = fetch_event_top_scores(event_id=event_id, score_type=score_type, sex=sex)
    metric = data["title_metric"][:-1].upper()
    seen, riders = {}, []
    for entry in data["entries"][:top]:
        aid = entry.get("athlete_id")
        if aid is None:
            continue
        seen[aid] = seen.get(aid, 0) + 1
        riders.append({
            "key": str(aid) if seen[aid] == 1 else f"{aid}-{seen[aid]}",
            "athlete_id": aid,
            "name": entry["athlete"],
            "score": entry["score"],
            "rank_label": ordinal(entry["rank"]).upper(),
            "metric": metric,
        })
    return riders


def _collect(riders, event_dir, index):
    """Attach every candidate frame, cheapest copy of each, to each rider."""
    all_files = glob.glob(os.path.join(str(event_dir), "**", "*.jpg"), recursive=True)
    print(f"  scanning {len(all_files)} files in {event_dir.name}")

    lifestyle = [_candidate(p, 0.0) for p in _spread(
        [p for p in cheapest_copies(all_files) if _kind_of(p.name) == "ls"])]

    for rider in riders:
        record = index.get(rider["athlete_id"], {})
        sail = record.get("sail_number") or ""
        tokens = sail_tokens(sail, record.get("country", ""))
        rider["sail"] = sail or "unknown"
        rider["tokens"] = tokens or ["-"]

        hits = [f for f in all_files
                if any(matches_token(f, t) for t in tokens)] if tokens else []
        # A rider whose sail matches no filename gets nothing. Offering the
        # whole folder instead meant streaming ~2,000 frames off the Drive
        # (Wissant 2026, Jules Denel registered FRA-41 but filed as F41).
        # Action shots first: a leaderboard slide wants the rider on the water.
        ordered = sorted(cheapest_copies(hits),
                         key=lambda p: (_kind_of(p.name) != "wv", p.name))
        rider["candidates"] = [_candidate(p, rider["score"]) for p in _spread(ordered)]

        # The headshot is a second slot, in a different folder, feeding the
        # summary-card thumbnail rather than the hero. Only offered where one
        # is missing: a face is timeless, so a rider who has one is not asked
        # about again. Lifestyle frames first -- that is where the faces are.
        first_slot = rider.get("key", str(rider["athlete_id"])) == str(rider["athlete_id"])
        if first_slot and _face_missing(rider["athlete_id"]):
            rider["face_candidates"] = _face_pool(rider["candidates"], lifestyle)[:MAX_FRAMES]
        else:
            rider["face_candidates"] = []
    return riders


def _spread(items, n=None):
    """At most ``n`` items, evenly spaced so the first and last both survive.

    The first ten by filename are usually one heat; spacing them out reaches
    across the event.
    """
    n = n or MAX_FRAMES
    if len(items) <= n:
        return list(items)
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def _face_pool(candidates, lifestyle):
    """Frames worth showing as a headshot, best first.

    A rider whose own frames are all water shots gets the folder's lifestyle
    frames instead. Faces are photographed on the beach and on the podium, and
    those land in the untagged MISC / PODIUM buckets that no sail lookup can
    reach -- which is exactly the rider the headshot slot exists for.
    """
    mine = sorted(candidates, key=lambda c: (c["kind"] != "ls", c["name"]))
    if any(c["kind"] == "ls" for c in mine):
        return mine
    picked = {c["path"] for c in mine}
    return mine + [c for c in lifestyle if c["path"] not in picked]


def _kind_of(filename: str) -> str:
    """``WI26_ls_F777_150.jpg`` -> ``ls``: wave, lifestyle or slalom."""
    parts = filename.split("_")
    return parts[1] if len(parts) > 1 else ""


def _candidate(path, score: float) -> dict:
    return {
        "path": str(path),
        "name": path.name,
        "kind": _kind_of(path.name),
        "credit": credit_for(path),
        "score_label": f"{score:.2f}",
    }


def _face_missing(athlete_id) -> bool:
    """Whether this rider still has no headshot in ``assets/photos/faces``."""
    return not any((PHOTOS_DIR / "faces" / f"{athlete_id}{ext}").exists()
                   for ext in (".jpg", ".jpeg", ".png"))


def _build_thumbs(riders):
    cards = [c for r in riders
             for c in r["candidates"] + r.get("face_candidates", [])]
    total, done, built = len(cards), 0, {}
    for cand in cards:
        # The same frame can be offered in both slots, and the lifestyle pool
        # is shared between riders. Build it once.
        if cand["path"] not in built:
            built[cand["path"]] = thumbnail_for(cand["path"], CACHE_DIR).name
        cand["thumb"] = built[cand["path"]]
        done += 1
        if done % 10 == 0 or done == total:
            print(f"  thumbnails {done}/{total}", end="\r", flush=True)
    print()


# The square headshot the summary table sets in a circle. 640px matches what
# the existing faces are stored at.
FACE_PX = 640


def _install(selection, event_id, faces: bool = False):
    """Write the chosen frames and their json into the repo.

    ``faces`` installs athlete-level square headshots into ``faces/`` instead
    of an event folder. A headshot is timeless, so it is not event-keyed, and
    the table slide reads it from there for every post. A key of
    ``face-{id}`` is the headshot pick made beside a hero, which goes to
    ``faces/`` too.
    """
    event_dir = (PHOTOS_DIR / "faces" if faces
                 else PHOTOS_DIR / "events" / str(event_id))
    installed = []
    for key, choice in selection.items():
        if str(key).startswith("face-"):
            installed.append(_install_face(str(key)[5:], choice))
            continue
        athlete_id = key
        src = Path(choice["file"])
        dest = install_photo(src, event_dir, athlete_id,
                             square=FACE_PX if faces else 0)
        if not faces:
            # object-position only means something on a full-bleed hero. A
            # square crop of a square file has no slack to shift.
            merge_json_entry(event_dir / "focus.json", athlete_id,
                             choice.get("focus", "50% 50%"),
                             comment=FOCUS_COMMENT)

        credit = credit_for(src)
        entry = {"photographer": credit["photographer"], "handle": credit["handle"],
                 "source_file": credit["source_file"]}
        if not credit["confirmed"]:
            entry["note"] = "UNTAGGED - credit unconfirmed"
        merge_json_entry(event_dir / "credits.json", athlete_id, entry,
                         comment=CREDITS_COMMENT)
        installed.append(f"{athlete_id} <- {src.name}")
        print(f"  installed {dest} ({dest.stat().st_size // 1024}KB) "
              f"from {src.name}")
    return installed


def _install_face(athlete_id, choice):
    """Write one headshot to ``assets/photos/faces`` and record its credit."""
    faces_dir = PHOTOS_DIR / "faces"
    src = Path(choice["file"])
    dest = install_photo(src, faces_dir, athlete_id, square=FACE_PX,
                         focus=choice.get("focus", "50% 50%"))

    credit = credit_for(src)
    if not credit["confirmed"]:
        credit["note"] = "UNTAGGED - credit unconfirmed"
    merge_json_entry(faces_dir / "credits.json", athlete_id, credit,
                     comment=FACE_CREDITS_COMMENT)
    print(f"  installed {dest} ({dest.stat().st_size // 1024}KB) "
          f"from {src.name}")
    return f"face {athlete_id} <- {src.name}"


def _athletes_in(selection) -> set:
    """Athlete ids behind the saved keys: ``46``, ``46-2`` and ``face-46`` are all 46."""
    return {int(m.group(1)) for key in selection
            if (m := re.fullmatch(r"(?:face-)?(\d+)(?:-\d+)?", str(key)))}


def _open_adjuster(event_id, source_dir, only, return_url):
    """Start the crop adjuster for these riders, inside this process.

    It used to be a separate process on the fixed port 8712, so an adjuster
    left over from an earlier run answered instead and showed the old photos.
    Now it is a server on a free port that lives and dies with the picker.
    Returns ``(server, url)``, or ``(None, None)`` if there is nothing to
    crop: the photos are already installed, so a failure here is reported and
    the flow goes straight on to the post.
    """
    import adjust_photos
    try:
        items = adjust_photos.collect_items(event_id, source_dir, only,
                                            cover=True)
        if not items:
            return None, None
        server = adjust_photos.make_server(items, 0, return_url)
    except Exception as exc:
        print(f"  adjuster did not start ({type(exc).__name__}: {exc})")
        return None, None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"  crop adjuster: {url} ({len(items)} photo(s))")
    return server, url


def save_picks(selection, flow) -> dict:
    """Step 2: install the picks, then open the adjuster on just those riders.

    ``flow`` carries the run: event_id, faces, source_dir, picker_url, and
    what this step leaves behind for :func:`finish`.
    """
    installed = _install(selection, flow["event_id"], faces=flow["faces"])
    flow["installed"] = installed
    server, url = _open_adjuster(flow["event_id"], flow["source_dir"],
                                 _athletes_in(selection),
                                 flow["picker_url"] + "post")
    flow["adjuster"] = server
    return {"ok": True, "installed": installed, "adjuster": url}


def finish(flow) -> dict:
    """Step 3, after Done in the adjuster: stop it and build the post.

    Built here rather than on Save so the slides carry the crops just made.
    """
    server = flow.pop("adjuster", None)
    if server:
        server.shutdown()
        server.server_close()
    return generate_after_save(flow["plan"], flow.get("installed", []),
                               **(flow.get("meta") or {}))


def generation_plan(event_id, score_type, sex, athletes_mode: bool):
    """What post to build once the photos are in, or None if there isn't one.

    ``--athletes`` names riders directly rather than coming from a leaderboard,
    so there is no top-10 post to generate from it. That mode is for topping up
    the photo library, and it should say so rather than fail.
    """
    if athletes_mode:
        return None
    return {"event_id": event_id, "score_type": score_type, "sex": sex}


def generate_post(event_id, score_type, sex, event_name="", year=None):
    """Build the photo-variant carousel for this event, for review in the page.

    The slides used to open as a browser tab each, which is eight tabs and no
    way to write a caption while looking at them. They come back as HTML now and
    the page shows them inline.
    """
    return post_flow.review_payload(
        {"event_id": event_id, "score_type": score_type, "sex": sex},
        event_name, year,
    )


def generate_after_save(plan, installed, event_name="", year=None):
    """Build the post, reporting rather than raising.

    The photos are already written by the time this runs, so a failure here must
    never read as though the picking was lost. Whatever happens, the caller gets
    the list of what was installed back.
    """
    if not plan:
        return {"ok": True, "skipped": True, "installed": installed,
                "message": "Photos installed. No post to build for --athletes."}
    try:
        post = generate_post(event_name=event_name, year=year, **plan)
    except Exception as exc:
        return {"ok": False, "installed": installed,
                "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "skipped": False, "installed": installed,
            "slides": len(post["slides"]), "post": post}


def _serve(html, riders, event_id, plan=None, meta=None, faces=False,
           source_dir=None):
    """Serve the flow: pick, install, review, caption, schedule, save, stop.

    The server stays up past the photo install now, because the page still
    needs it: it serves the slide photographs, answers backlog id lookups, and
    takes the finished entry. It stops when the entry is written, or when there
    was no post to write one for.
    """
    done = threading.Event()
    result = {}
    flow = {"event_id": event_id, "faces": faces, "source_dir": source_dir,
            "plan": plan, "meta": meta}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # the CLI prints what matters; access logs only add noise

        def _send(self, body, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload):
            self._send(json.dumps(payload).encode("utf-8"), "application/json")

        def do_GET(self):
            route = urlparse(self.path)
            if route.path.startswith("/thumbs/"):
                path = CACHE_DIR / os.path.basename(route.path)
                if not path.exists():
                    self.send_error(404)
                    return
                self._send(path.read_bytes(), "image/jpeg")
                return

            # Slide photos. The page is served over http, so the slides' own
            # file:/// urls are blocked by the browser; post_flow rewrites them
            # to here. Confined to the repo, which is where every one of them
            # lives -- this is a localhost tool, not a file server.
            if route.path == "/local":
                wanted = parse_qs(route.query).get("p", [""])[0]
                try:
                    path = Path(wanted).resolve()
                    path.relative_to(REPO_ROOT)
                except (ValueError, OSError):
                    self.send_error(403)
                    return
                if not path.is_file():
                    self.send_error(404)
                    return
                self._send(path.read_bytes(),
                           mimetypes.guess_type(path.name)[0]
                           or "application/octet-stream")
                return

            if route.path == "/lookup":
                post_id = parse_qs(route.query).get("id", [""])[0]
                self._send_json(post_flow.lookup(BACKLOG, post_id))
                return

            self._send(html.encode("utf-8"), "text/html; charset=utf-8")

        def _payload(self):
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length) or b"{}")

        def do_POST(self):
            route = urlparse(self.path).path
            if route == "/backlog":
                self._send_json(self._save_backlog())
                return
            if route == "/build":
                self._build()
                return

            # Save: install, then hand the tab to the adjuster. The card's
            # slider only pans sideways; "too much sky" needs a real re-crop.
            try:
                print()
                body = save_picks(self._payload(), flow)
                result["installed"] = body["installed"]
            except Exception as exc:                      # surfaced in the page
                body = {"ok": False, "error": str(exc)}
                result["error"] = str(exc)
                done.set()
            self._send_json(body)

        def _build(self):
            # Reports rather than raising: the photos are already written, so
            # a failure here must not read as though the picking was lost.
            print("\nBuilding the post...")
            body = finish(flow)
            if not body["ok"]:
                print(f"  build failed: {body['error']}")
                print("  the photos are installed and safe")
            elif not body.get("skipped"):
                result["credits"] = body.get("post", {}).get("credits", [])
                print("  post built. Caption and time are in the browser.")
            self._send_json(body)
            # Nothing to caption or schedule without a post (--athletes,
            # --faces, or a failed build), so the run ends after the adjuster.
            if not body["ok"] or body.get("skipped"):
                done.set()
            # There is nothing to caption or schedule without a post, so a run
            # that cannot build one ends here, as it always did.
            if not body.get("ok") or body.get("skipped"):
                done.set()

        def _save_backlog(self):
            try:
                entry = self._payload()
                saved = post_flow.save_to_backlog(
                    BACKLOG, entry, result.get("credits") or [])
            except Exception as exc:
                print(f"  backlog write failed: {exc}")
                return {"ok": False, "error": str(exc)}

            result["backlog"] = saved
            print(f"\n  {saved['action']} {saved['id']} "
                  f"@ {saved['scheduled_date']}Z in {BACKLOG}")
            if saved["credits_restored"]:
                print("  credit line restored: "
                      + ", ".join(saved["credits_restored"]))
            if saved["was_published"]:
                print("  WARNING: that id has already published; the poller "
                      "skips published posts, so re-dating it publishes nothing")
            if saved["time_warning"]:
                print(f"  {saved['time_warning']}")
            done.set()
            return {"ok": True, **saved}

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    flow["picker_url"] = url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"\nSheet: {url}")
    webbrowser.open(url)
    print("Pick a frame per rider and hit Save, then read the post, write the "
          "caption and set a time.")
    print("Ctrl-C at any point leaves everything as it is.")
    try:
        done.wait()
    except KeyboardInterrupt:
        print("\nStopped.")
    if flow.get("adjuster"):
        flow["adjuster"].shutdown()
    server.shutdown()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    # Not an int. The value is an API event id in the Drive-lookup path, but
    # in --folder mode it is only ever the name of the folder photos install
    # into, and some of those are named rather than numbered: the Sylt venue
    # posts span years the API has no id for, so their photos live in
    # "syltslalom" and "syltfreestyle".
    parser.add_argument("--event", required=True,
                        help="API event id, or a folder name under "
                             "assets/photos/events/")
    parser.add_argument("--faces", action="store_true",
                        help="Install square headshots into assets/photos/faces/ "
                             "instead of an event folder")
    parser.add_argument("--folder",
                        help="Photo folder to read instead of the Drive lookup, "
                             "e.g. a PWA archive directory like '2018 Sylt'")
    parser.add_argument("--athletes", help="Comma-separated athlete ids")
    parser.add_argument("--score-type", choices=["Wave", "Jump"], default="Wave")
    parser.add_argument("--sex", choices=["Men", "Women"])
    parser.add_argument("--top", type=int, default=5,
                        help="How many top scores to source riders for (default 5)")
    parser.add_argument("--drive-root", help="Override the PWA Drive location")
    args = parser.parse_args()

    if args.drive_root:
        os.environ["PWA_DRIVE_ROOT"] = args.drive_root

    if args.folder:
        # The archive is flat -- "2018 Sylt", "Sylt Archive Individual Riders"
        # -- so find_year_root, which wants {root}/{year}/{event}, resolves
        # none of it. Naming the folder skips the lookup entirely.
        event_dir = Path(args.folder)
        if not event_dir.is_dir():
            print(f"No such folder: {event_dir}")
            sys.exit(1)
        event_name, year = event_dir.name, None
    else:
        event_dir, event_name, year = _event_dir(args.event)
        if not event_dir:
            print(f"No Drive folder found for event {args.event} ({event_name!r}).")
            print("Check the season shortcut is in My Drive, or pass --drive-root.")
            sys.exit(1)
    print(f"Event: {event_name}\nPhotos: {event_dir}")

    try:
        index = _athlete_index(args.event, args.sex)
    except Exception as exc:
        # A folder named directly does not need the event to roster anyone.
        print(f"  no API roster ({type(exc).__name__}); falling back to the DB")
        index = {}
    if args.athletes:
        wanted = [int(x) for x in args.athletes.split(",")]
        gaps = [a for a in wanted if not index.get(a, {}).get("sail_number")]
        if gaps:
            found = _db_sails(gaps)
            print(f"  {len(found)}/{len(gaps)} sails from the DB "
                  f"(not in the API roster)")
            for aid, rec in found.items():
                index[aid] = {**index.get(aid, {}), **rec}
        riders = [{"athlete_id": a, "name": index.get(a, {}).get("name", str(a)),
                   "score": 0.0, "rank_label": "", "metric": args.score_type.upper()}
                  for a in wanted]
    else:
        riders = _riders_from_scores(args.event, args.score_type, args.sex, args.top)

    _collect(riders, event_dir, index)
    for rider in riders:
        print(f"  {rider['name']:26} sail {rider['sail']:8} "
              f"{len(rider['candidates']):3} frames")

    if not any(r["candidates"] for r in riders):
        print("\nNo candidates for anyone. Check the sail numbers above.")
        sys.exit(1)

    print("\nBuilding thumbnails (first run on an event is the slow one)...")
    _build_thumbs(riders)

    label = f"{event_name} {args.sex or ''} {args.score_type}s".strip()
    plan = generation_plan(args.event, args.score_type, args.sex,
                           athletes_mode=bool(args.athletes))
    _serve(render_sheet(riders, label), riders, args.event, plan,
           meta={"event_name": event_name, "year": year}, faces=args.faces,
           source_dir=event_dir)


if __name__ == "__main__":
    main()
