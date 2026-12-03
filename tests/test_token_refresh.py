"""Tests for the Meta token refresh job (mocked Graph API, mocked gh)."""
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest
import requests

from pipeline import token_refresh
from pipeline.token_refresh import (
    ALERT_TITLE,
    expiry_problem,
    raise_alert,
    refresh,
    store_tokens,
)

NOW = 1_800_000_000
DAY = 86400


def _resp(payload, status=200):
    r = MagicMock()
    r.status_code = status
    r.ok = status < 400
    r.json.return_value = payload
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(f"{status}", response=r)
    return r


def _graph(exchange=None, page=None, debug=None):
    """Route requests.get by URL to canned Graph responses."""
    def get(url, params=None, **kw):
        if url.endswith("/oauth/access_token"):
            return exchange
        if url.endswith(f"/{token_refresh.PAGE_ID}"):
            return page
        if url.endswith("/debug_token"):
            return debug
        raise AssertionError(f"unexpected GET {url}")
    return get


VALID_DEBUG = _resp({"data": {"is_valid": True, "expires_at": 0,
                              "data_access_expires_at": NOW + 80 * DAY}})


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text(
        "# Meta\n"
        "META_APP_ID=app\n"
        "META_APP_SECRET=secret\n"
        "META_USER_ACCESS_TOKEN=old-user\n"
        "META_ACCESS_TOKEN=old-page\n"
        "META_INSTAGRAM_ACCOUNT_ID=123\n",
        encoding="utf-8",
    )
    for k in ("META_APP_ID", "META_APP_SECRET", "META_USER_ACCESS_TOKEN",
              "META_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    return p


def _env(p):
    return dict(l.split("=", 1) for l in p.read_text().splitlines()
                if "=" in l and not l.startswith("#"))


class TestStoreTokens:
    def test_replaces_in_place_and_keeps_comments(self, env_file):
        store_tokens("new-user", "new-page", env_file)
        text = env_file.read_text()
        assert text.startswith("# Meta\n")
        assert _env(env_file)["META_USER_ACCESS_TOKEN"] == "new-user"
        assert _env(env_file)["META_ACCESS_TOKEN"] == "new-page"
        assert _env(env_file)["META_INSTAGRAM_ACCOUNT_ID"] == "123"

    def test_appends_missing_key(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("META_ACCESS_TOKEN=old\n")
        store_tokens("u", "p", p)
        assert _env(p) == {"META_ACCESS_TOKEN": "p", "META_USER_ACCESS_TOKEN": "u"}


def test_refresh_writes_new_tokens(env_file):
    get = _graph(
        exchange=_resp({"access_token": "new-user", "expires_in": 5_000_000}),
        page=_resp({"access_token": "new-page", "id": token_refresh.PAGE_ID}),
        debug=VALID_DEBUG,
    )
    with patch("pipeline.token_refresh.requests.get", side_effect=get) as g, \
         patch("pipeline.token_refresh.raise_alert") as alert:
        assert refresh(env_file, now=NOW) is True

    assert _env(env_file)["META_USER_ACCESS_TOKEN"] == "new-user"
    assert _env(env_file)["META_ACCESS_TOKEN"] == "new-page"
    alert.assert_not_called()
    ex = next(c for c in g.call_args_list if c.args[0].endswith("/oauth/access_token"))
    assert ex.kwargs["params"]["grant_type"] == "fb_exchange_token"
    assert ex.kwargs["params"]["fb_exchange_token"] == "old-user"
    pg = next(c for c in g.call_args_list if c.args[0].endswith(token_refresh.PAGE_ID))
    assert pg.kwargs["params"]["access_token"] == "new-user"


def test_bootstrap_uses_given_short_lived_token(env_file):
    get = _graph(
        exchange=_resp({"access_token": "new-user"}),
        page=_resp({"access_token": "new-page"}),
        debug=VALID_DEBUG,
    )
    with patch("pipeline.token_refresh.requests.get", side_effect=get) as g, \
         patch("pipeline.token_refresh.raise_alert"):
        refresh(env_file, user_token="short", now=NOW)
    ex = next(c for c in g.call_args_list if c.args[0].endswith("/oauth/access_token"))
    assert ex.kwargs["params"]["fb_exchange_token"] == "short"


@pytest.mark.parametrize("failure", [
    "graph_error", "network", "page_graph_error",
])
def test_refresh_failure_keeps_old_tokens_and_alerts(env_file, failure):
    before = env_file.read_text()
    good_exchange = _resp({"access_token": "new-user"})
    graph_err = _resp({"error": {"code": 190, "error_subcode": 463,
                                 "message": "Session has expired"}}, status=400)
    if failure == "graph_error":
        get = _graph(exchange=graph_err, debug=VALID_DEBUG)
    elif failure == "page_graph_error":
        get = _graph(exchange=good_exchange, page=graph_err, debug=VALID_DEBUG)
    else:
        def get(url, params=None, **kw):
            if url.endswith("/debug_token"):
                return VALID_DEBUG
            raise requests.ConnectionError("no route")

    with patch("pipeline.token_refresh.requests.get", side_effect=get), \
         patch("pipeline.token_refresh.raise_alert") as alert:
        assert refresh(env_file, now=NOW) is False

    assert env_file.read_text() == before
    alert.assert_called_once()
    assert "refresh failed" in alert.call_args.args[0].lower()


class TestExpiryThreshold:
    def test_expiry_threshold(self):
        ok = {"is_valid": True, "expires_at": NOW + 30 * DAY,
              "data_access_expires_at": NOW + 30 * DAY}
        assert expiry_problem(ok, now=NOW) is None
        # Never-expiring token
        assert expiry_problem({**ok, "expires_at": 0}, now=NOW) is None
        # Inside 7 days, either field
        assert expiry_problem({**ok, "expires_at": NOW + 6 * DAY}, now=NOW)
        assert expiry_problem({**ok, "data_access_expires_at": NOW + 6 * DAY}, now=NOW)
        # Invalid
        assert expiry_problem({**ok, "is_valid": False}, now=NOW)

    def test_refresh_alerts_when_stored_token_near_expiry(self, env_file):
        get = _graph(
            exchange=_resp({"access_token": "new-user"}),
            page=_resp({"access_token": "new-page"}),
            debug=_resp({"data": {"is_valid": True, "expires_at": 0,
                                  "data_access_expires_at": NOW + 2 * DAY}}),
        )
        with patch("pipeline.token_refresh.requests.get", side_effect=get) as g, \
             patch("pipeline.token_refresh.raise_alert") as alert:
            assert refresh(env_file, now=NOW) is False
        alert.assert_called_once()
        dbg = next(c for c in g.call_args_list if c.args[0].endswith("/debug_token"))
        assert dbg.kwargs["params"]["input_token"] == "new-page"
        assert dbg.kwargs["params"]["access_token"] == "app|secret"


class TestAlert:
    def _run(self, open_issues):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            out = json.dumps(open_issues) if cmd[:3] == ["gh", "issue", "list"] else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        with patch("pipeline.token_refresh.subprocess.run", side_effect=run):
            raise_alert("Meta token refresh failed", "details")
        return calls

    def test_alert_creates_issue(self):
        calls = self._run([])
        create = [c for c in calls if c[:3] == ["gh", "issue", "create"]]
        assert len(create) == 1
        assert ALERT_TITLE in create[0]
        assert "datawithjack/wwts-instagram-content-creation" in create[0]

    def test_alert_dedupes_open_issue(self):
        calls = self._run([{"number": 99, "title": ALERT_TITLE}])
        assert not [c for c in calls if c[:3] == ["gh", "issue", "create"]]


@pytest.mark.parametrize("gh_error", [
    FileNotFoundError("gh"),                                   # not installed (the VM)
    subprocess.CalledProcessError(4, ["gh"], stderr="not logged in"),
])
def test_alert_without_gh_does_not_crash(env_file, gh_error, capsys):
    with patch("pipeline.token_refresh.subprocess.run", side_effect=gh_error):
        raise_alert("Meta token refresh failed", "details")   # must not raise
        assert "Meta token refresh failed" in capsys.readouterr().out

        # A failed refresh still fails the run, so systemd pings /fail.
        get = _graph(exchange=_resp({"error": {"code": 190}}, status=400),
                     debug=VALID_DEBUG)
        with patch("pipeline.token_refresh.requests.get", side_effect=get):
            assert refresh(env_file, now=NOW) is False
