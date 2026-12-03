"""pick_photos: Save -> crop adjuster in the same tab -> post built after Done (#48)."""

import json
import socket
import threading
import urllib.error
import urllib.request

import pytest
from PIL import Image

import adjust_photos
import pick_photos


@pytest.fixture
def event(tmp_path, monkeypatch):
    """Event 132 with heroes for 46 (two cards) and 75, as if just installed."""
    monkeypatch.setattr(adjust_photos, "PHOTOS_DIR", tmp_path)
    folder = tmp_path / "events" / "132"
    folder.mkdir(parents=True)
    for stem in ("46", "46-2", "75"):
        Image.new("RGB", (1080, 1350)).save(folder / f"{stem}.jpg")
    # The install itself is covered elsewhere; here it only reports.
    monkeypatch.setattr(pick_photos, "_install",
                        lambda sel, event_id, faces=False: [f"{k} <- x.jpg" for k in sel])
    return folder


def _flow(plan=None):
    return {"event_id": "132", "faces": False, "source_dir": None,
            "plan": plan, "meta": {}, "picker_url": "http://127.0.0.1:1/"}


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.read().decode("utf-8")


def _post(url, payload=None):
    req = urllib.request.Request(url, data=json.dumps(payload or {}).encode(),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _close(flow):
    if flow.get("adjuster"):
        flow["adjuster"].shutdown()
        flow["adjuster"].server_close()


def test_adjuster_uses_free_port(event):
    """A leftover adjuster on 8712 must not be the one the browser reaches."""
    squatter = socket.socket()
    try:
        squatter.bind(("127.0.0.1", 8712))
        squatter.listen()
    except OSError:
        pass  # something already holds 8712, which is the case being guarded
    flow = _flow()
    try:
        body = pick_photos.save_picks({"46": {}}, flow)
        port = flow["adjuster"].server_port
        assert port != 8712
        assert body["adjuster"] == f"http://127.0.0.1:{port}/"
        assert "Adjust crops" in _get(body["adjuster"])
    finally:
        _close(flow)
        squatter.close()


def test_two_runs_get_their_own_adjusters(event):
    a, b = _flow(), _flow()
    try:
        pick_photos.save_picks({"46": {}}, a)
        pick_photos.save_picks({"75": {}}, b)
        assert a["adjuster"].server_port != b["adjuster"].server_port
    finally:
        _close(a)
        _close(b)


def test_adjuster_scoped_to_saved_riders(event):
    """Only 46's cards, its second card included, plus its cover. Not 75."""
    flow = _flow()
    try:
        pick_photos.save_picks({"46": {}, "46-2": {}}, flow)
        keys = {r["key"] for r in flow["adjuster"].RequestHandlerClass.riders}
        assert keys == {"a46", "a46-2", "c46"}
    finally:
        _close(flow)


def test_athletes_in_reads_every_key_shape():
    assert pick_photos._athletes_in({"46": 1, "46-2": 1, "face-75": 1}) == {46, 75}


def test_post_builds_after_adjuster_done(event, monkeypatch):
    built = []
    monkeypatch.setattr(pick_photos, "generate_post",
                        lambda **kw: built.append(kw) or {"slides": ["<p>"], "credits": []})
    flow = _flow(plan={"event_id": "132", "score_type": "Wave", "sex": "Women"})

    body = pick_photos.save_picks({"46": {}}, flow)
    assert built == []                       # Save installs and crops; no post yet
    adjuster = body["adjuster"]

    out = pick_photos.finish(flow)           # Done in the adjuster
    assert out["ok"] and out["slides"] == 1 and len(built) == 1
    with pytest.raises(urllib.error.URLError):
        _get(adjuster)                       # and the adjuster is gone


def test_save_returns_adjuster_url(event, monkeypatch):
    """Through the real server: Save hands back the adjuster, whose Done
    returns to the picker's /post."""
    _run = _serve_in_thread(monkeypatch, plan=None)
    picker, thread = _run
    body = _post(picker + "save", {"46": {"file": "x.jpg"}})
    assert body["ok"] and body["adjuster"].startswith("http://127.0.0.1:")
    assert json.dumps(picker + "post") in _get(body["adjuster"])
    _post(picker + "build")
    thread.join(10)


def test_no_post_run_ends_after_adjuster(event, monkeypatch):
    """--athletes / --faces build no post: the run ends on Done, not on Save."""
    picker, thread = _serve_in_thread(monkeypatch, plan=None)
    body = _post(picker + "save", {"46": {"file": "x.jpg"}})
    assert body["adjuster"]
    thread.join(0.5)
    assert thread.is_alive()                 # still waiting on the adjuster

    out = _post(picker + "build")
    assert out["skipped"]
    thread.join(10)
    assert not thread.is_alive()


def _serve_in_thread(monkeypatch, plan):
    opened = []
    ready = threading.Event()
    monkeypatch.setattr(pick_photos.webbrowser, "open",
                        lambda url: opened.append(url) or ready.set())
    thread = threading.Thread(target=pick_photos._serve,
                              args=("<html>", [], "132", plan, {}),
                              daemon=True)
    thread.start()
    assert ready.wait(10)
    return opened[0], thread
