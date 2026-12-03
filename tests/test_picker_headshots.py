"""The picker fills two slots, not one.

The hero photo is per event and the headshot is per athlete, and they live in
different folders. Picking only the hero is how a post reaches the summary card
with a blank thumbnail, so the sheet asks for both in one pass -- but only where
the headshot is actually missing, because a face does not go out of date.
"""

from pathlib import Path

from PIL import Image

import pick_photos
from pipeline.photo_sheet import render_sheet


def _frame(tmp_path, name="WI26_ls_F777_150.jpg"):
    path = tmp_path / name
    Image.new("RGB", (2000, 1333), (30, 90, 140)).save(path, "JPEG")
    return path


def _rider(athlete_id, candidates, faces=True):
    return {
        "athlete_id": athlete_id, "name": "Kilian Couedic", "score": 8.5,
        "rank_label": "1ST", "metric": "WAVE", "sail": "F-777",
        "tokens": ["F777"], "candidates": candidates,
        "face_candidates": candidates if faces else [],
    }


def _candidate(path, kind="ls"):
    return {"path": str(path), "name": path.name, "kind": kind, "thumb": "t.jpg",
            "score_label": "8.50",
            "credit": {"photographer": "olivier caenen", "handle": "",
                       "source_file": path.name, "confirmed": True, "via": "xmp"}}


class TestWhoGetsAsked:
    """A rider with a headshot already is not asked about one again."""

    def test_a_rider_with_no_headshot_is_asked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        assert pick_photos._face_missing(1725) is True

    def test_a_rider_who_has_one_is_not(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        faces = tmp_path / "faces"
        faces.mkdir()
        (faces / "97.jpg").write_bytes(b"x")
        assert pick_photos._face_missing(97) is False

    def test_a_png_headshot_counts_too(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        faces = tmp_path / "faces"
        faces.mkdir()
        (faces / "35.png").write_bytes(b"x")
        assert pick_photos._face_missing(35) is False


class TestTheSheet:
    """The headshot section only appears where there is something to fill."""

    def test_a_headshot_section_is_rendered(self, tmp_path):
        page = render_sheet([_rider(1725, [_candidate(_frame(tmp_path))])], "Wissant")
        assert 'id="rider-face-1725"' in page
        assert 'name="pick-face-1725"' in page

    def test_no_section_when_the_headshot_exists(self, tmp_path):
        rider = _rider(97, [_candidate(_frame(tmp_path))], faces=False)
        page = render_sheet([rider], "Wissant")
        assert 'id="rider-face-97"' not in page
        assert 'id="rider-97"' in page

    def test_the_headshot_card_offers_both_anchors(self, tmp_path):
        """A square cut from a 3:2 frame has slack in both directions."""
        page = render_sheet([_rider(1725, [_candidate(_frame(tmp_path))])], "Wissant")
        assert 'class="focusy"' in page


class TestTheHeadshotPool:
    """Faces are shot on the beach, and the beach shots carry no sail number."""

    def test_a_riders_own_lifestyle_frames_win(self, tmp_path):
        mine = [_candidate(_frame(tmp_path, "WI26_wv_F111_66.jpg"), "wv"),
                _candidate(_frame(tmp_path, "WI26_ls_F111_130.jpg"), "ls")]
        pool = pick_photos._face_pool(mine, lifestyle=[])
        assert pool[0]["name"] == "WI26_ls_F111_130.jpg"

    def test_water_shots_only_falls_back_to_the_folders_faces(self, tmp_path):
        """Alice at Wissant: four frames, all of her a hundred metres out."""
        mine = [_candidate(_frame(tmp_path, "WI26_wv_F111_66.jpg"), "wv")]
        podium = _candidate(_frame(tmp_path, "WI26_ls_PRIZE_WOMEN_154.jpg"), "ls")
        pool = pick_photos._face_pool(mine, lifestyle=[podium])
        assert [c["name"] for c in pool] == ["WI26_wv_F111_66.jpg",
                                             "WI26_ls_PRIZE_WOMEN_154.jpg"]

    def test_the_fallback_never_repeats_a_frame(self, tmp_path):
        shared = _candidate(_frame(tmp_path, "WI26_wv_F111_66.jpg"), "wv")
        pool = pick_photos._face_pool([shared], lifestyle=[shared])
        assert len(pool) == 1


class TestTenFramesPerRider:
    """Every frame offered streams off the Drive, so offer ten, not a hundred."""

    def _collect(self, tmp_path, names, sail="E-334", country="Spain"):
        for name in names:
            _frame(tmp_path, name)
        riders = [{"athlete_id": 1, "name": "Marc", "score": 7.88}]
        index = {1: {"sail_number": sail, "country": country}}
        return pick_photos._collect(riders, tmp_path, index)[0]

    def test_a_rider_gets_at_most_ten(self, tmp_path):
        rider = self._collect(tmp_path, [f"WI26_wv_E334_{i}.jpg" for i in range(30)])
        assert len(rider["candidates"]) == 10

    def test_the_ten_are_spread_across_the_set(self, tmp_path):
        """The first ten by filename are one heat; the spread reaches the last."""
        rider = self._collect(tmp_path, [f"WI26_wv_E334_{i:02d}.jpg" for i in range(30)])
        names = [c["name"] for c in rider["candidates"]]
        assert "WI26_wv_E334_00.jpg" in names
        assert "WI26_wv_E334_29.jpg" in names

    def test_an_unmatched_rider_gets_none_not_the_whole_folder(self, tmp_path):
        rider = self._collect(tmp_path, [f"WI26_wv_F41_{i}.jpg" for i in range(5)])
        assert rider["candidates"] == []

    def test_the_headshot_pool_is_capped_too(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        names = ([f"WI26_wv_E334_{i}.jpg" for i in range(3)]
                 + [f"WI26_ls_MISC_{i}.jpg" for i in range(30)])
        rider = self._collect(tmp_path, names)
        assert len(rider["face_candidates"]) == 10


class TestWhereThePicksLand:
    """The routing is the whole point: two slots, two folders."""

    def test_a_face_pick_goes_to_the_faces_folder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        src = _frame(tmp_path)
        pick_photos._install({"face-1725": {"file": str(src), "focus": "40% 20%"}}, 278)

        dest = tmp_path / "faces" / "1725.jpg"
        assert Image.open(dest).size == (pick_photos.FACE_PX, pick_photos.FACE_PX)
        assert not (tmp_path / "events" / "278" / "1725.jpg").exists()

    def test_a_hero_pick_still_goes_to_the_event(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        src = _frame(tmp_path)
        pick_photos._install({"1725": {"file": str(src), "focus": "40% 50%"}}, 278)

        assert (tmp_path / "events" / "278" / "1725.jpg").exists()
        assert not (tmp_path / "faces" / "1725.jpg").exists()

    def test_a_face_pick_records_its_photographer(self, tmp_path, monkeypatch):
        """A headshot carries a slide, so its credit is owed like any other."""
        import json
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        monkeypatch.setattr(pick_photos, "credit_for", lambda src: {
            "photographer": "olivier caenen", "handle": "", "confirmed": True,
            "source_file": Path(src).name, "via": "xmp"})
        pick_photos._install({"face-1725": {"file": str(_frame(tmp_path))}}, 278)

        record = json.loads((tmp_path / "faces" / "credits.json").read_text())
        assert record["1725"]["photographer"] == "olivier caenen"

    def test_an_untagged_face_pick_is_flagged(self, tmp_path, monkeypatch):
        import json
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        monkeypatch.setattr(pick_photos, "credit_for", lambda src: {
            "photographer": "", "handle": "", "confirmed": False,
            "source_file": Path(src).name, "via": ""})
        pick_photos._install({"face-1725": {"file": str(_frame(tmp_path))}}, 278)

        record = json.loads((tmp_path / "faces" / "credits.json").read_text())
        assert "UNTAGGED" in record["1725"]["note"]

    def test_both_slots_in_one_save(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        src = _frame(tmp_path)
        installed = pick_photos._install({
            "1725": {"file": str(src), "focus": "50% 50%"},
            "face-1725": {"file": str(src), "focus": "50% 30%"},
        }, 278)

        assert (tmp_path / "events" / "278" / "1725.jpg").exists()
        assert (tmp_path / "faces" / "1725.jpg").exists()
        assert len(installed) == 2


class TestTheAdjuster:
    """It opens on every save rather than being remembered as a second command."""

    def test_it_is_opened_on_the_event_and_its_source(self, monkeypatch):
        import adjust_photos
        seen = {}
        monkeypatch.setattr(adjust_photos, "collect_items",
                            lambda *a, **kw: seen.setdefault("args", (a, kw)) and [])
        pick_photos._open_adjuster(278, "G:/drive/2026/01 - WISSANT", {46}, "u")

        args, kw = seen["args"]
        assert args == (278, "G:/drive/2026/01 - WISSANT", {46})
        assert kw == {"cover": True}

    def test_a_failure_to_start_does_not_lose_the_photos(self, monkeypatch, capsys):
        """The photos are already written by the time it runs."""
        import adjust_photos

        def boom(*a, **kw):
            raise OSError("drive gone")

        monkeypatch.setattr(adjust_photos, "collect_items", boom)
        assert pick_photos._open_adjuster(278, None, {46}, "u") == (None, None)
        assert "adjuster did not start" in capsys.readouterr().out


class TestARiderWithSeveralTopWaves:
    """The carousel gives each top-5 wave its own slide, so a rider with two
    of them needs two photos: ``7`` and ``7-2``, in rank order, the same keys
    ``pipeline/carousel.py`` looks for. Aloha 2026 women: Behrens."""

    def _rows(self, monkeypatch):
        entries = [
            {"athlete_id": 95, "athlete": "Marine Hunter", "score": 8.0, "rank": 1},
            {"athlete_id": 7, "athlete": "Maria Behrens", "score": 7.5, "rank": 2},
            {"athlete_id": 7, "athlete": "Maria Behrens", "score": 7.0, "rank": 3},
            {"athlete_id": 95, "athlete": "Marine Hunter", "score": 6.9, "rank": 4},
            {"athlete_id": 7, "athlete": "Maria Behrens", "score": 6.5, "rank": 5},
        ]
        monkeypatch.setattr(pick_photos, "fetch_event_top_scores",
                            lambda **kw: {"title_metric": "Waves", "entries": entries})
        return pick_photos._riders_from_scores(128, "Wave", "Women", 5)

    def test_one_slot_per_score_keyed_like_the_carousel(self, monkeypatch):
        slots = self._rows(monkeypatch)
        assert [s["key"] for s in slots] == ["95", "7", "7-2", "95-2", "7-3"]
        assert [s["rank_label"] for s in slots] == ["1ST", "2ND", "3RD", "4TH", "5TH"]

    def test_the_headshot_is_asked_once_per_rider(self, tmp_path, monkeypatch):
        slots = self._rows(monkeypatch)
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        _frame(tmp_path, "AC26_wv_G209_1.jpg")
        index = {7: {"sail_number": "G-209", "country": "Germany"},
                 95: {"sail_number": "F-181", "country": "France"}}
        pick_photos._collect(slots, tmp_path, index)
        asked = [s["key"] for s in slots if s["face_candidates"]]
        assert asked == ["7"]
        assert all(s["candidates"] for s in slots if s["athlete_id"] == 7)

    def test_each_slot_is_its_own_pick_on_the_sheet(self, tmp_path):
        first = {**_rider(7, [_candidate(_frame(tmp_path))]), "key": "7"}
        second = {**_rider(7, [_candidate(_frame(tmp_path))], faces=False), "key": "7-2"}
        page = render_sheet([first, second], "Aloha")
        assert 'name="pick-7"' in page and 'name="pick-7-2"' in page
        assert 'data-athlete="7-2"' in page
        assert 'name="pick-face-7"' in page

    def test_a_second_pick_installs_as_dash_two(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pick_photos, "PHOTOS_DIR", tmp_path)
        src = _frame(tmp_path)
        pick_photos._install({"7": {"file": str(src)}, "7-2": {"file": str(src)}}, 128)
        assert (tmp_path / "events" / "128" / "7.jpg").exists()
        assert (tmp_path / "events" / "128" / "7-2.jpg").exists()
