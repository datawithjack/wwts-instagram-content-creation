"""Keep the Meta publishing token alive, and say so when it can't be.

Each run exchanges the long-lived user token for a fresh 60-day one, derives
the Page token from it, writes both through store_tokens(), then checks the
stored Page token with debug_token. Any failure raises one GitHub issue.

The publisher reads META_ACCESS_TOKEN (the Page token); META_USER_ACCESS_TOKEN
is only the source it is derived from.
"""
import json
import os
import subprocess
import time
from pathlib import Path

import requests

GRAPH_API_BASE = "https://graph.facebook.com/v22.0"
# Query the Page by id: /me/accounts is empty under the New Pages Experience.
PAGE_ID = "1055784894276445"
REPO = "datawithjack/wwts-instagram-content-creation"
ALERT_TITLE = "Meta access token needs attention"
EXPIRY_WARNING_DAYS = 7


def _graph_get(path: str, params: dict) -> dict:
    resp = requests.get(f"{GRAPH_API_BASE}/{path}", params=params, timeout=30)
    if resp.status_code >= 400:
        try:
            err = resp.json().get("error", {})
        except Exception:
            err = {}
        raise requests.HTTPError(
            f"Graph {resp.status_code} on /{path}: code={err.get('code')} "
            f"subcode={err.get('error_subcode')} {err.get('message', '')}",
            response=resp,
        )
    return resp.json()


def exchange_user_token(user_token: str, app_id: str, app_secret: str) -> str:
    return _graph_get("oauth/access_token", {
        "grant_type": "fb_exchange_token",
        "client_id": app_id,
        "client_secret": app_secret,
        "fb_exchange_token": user_token,
    })["access_token"]


def derive_page_token(user_token: str) -> str:
    return _graph_get(PAGE_ID, {
        "fields": "access_token", "access_token": user_token,
    })["access_token"]


def debug_token(token: str, app_id: str, app_secret: str) -> dict:
    return _graph_get("debug_token", {
        "input_token": token, "access_token": f"{app_id}|{app_secret}",
    })["data"]


def expiry_problem(data: dict, now: float | None = None) -> str | None:
    """What is wrong with a debug_token result, or None. 0 means never expires."""
    if not data.get("is_valid"):
        msg = data.get("error", {}).get("message", "")
        return f"token is invalid. {msg}".strip()
    now = time.time() if now is None else now
    limit = now + EXPIRY_WARNING_DAYS * 86400
    for field in ("expires_at", "data_access_expires_at"):
        at = data.get(field) or 0
        if at and at < limit:
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(at))
            return f"{field} is {when}, within {EXPIRY_WARNING_DAYS} days"
    return None


def store_tokens(user_token: str, page_token: str, env_path=".env") -> None:
    """The one place tokens are written. Edits .env line by line, keeping comments."""
    path = Path(env_path)
    values = {"META_USER_ACCESS_TOKEN": user_token, "META_ACCESS_TOKEN": page_token}
    lines = path.read_text(encoding="utf-8").splitlines()
    seen = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values and "=" in line:
            lines[i] = f"{key}={values[key]}"
            seen.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ.update(values)


def raise_alert(summary: str, details: str) -> None:
    """Open one GitHub issue; do nothing while one is already open.

    Where gh is missing or not logged in (the VM, #49) it only prints: there the
    alert is the Healthchecks /fail ping, and this line is the reason in the journal.
    """
    try:
        _open_alert_issue(summary, details)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"ALERT (no GitHub issue, gh unavailable: {type(e).__name__}): "
              f"{summary}: {details}")


def _open_alert_issue(summary: str, details: str) -> None:
    found = subprocess.run(
        ["gh", "issue", "list", "--repo", REPO, "--state", "open",
         "--search", f'in:title "{ALERT_TITLE}"', "--json", "number,title"],
        capture_output=True, text=True, check=True,
    )
    if any(i["title"] == ALERT_TITLE for i in json.loads(found.stdout or "[]")):
        print(f"Alert already open: {summary}")
        return
    body = (
        f"**{summary}**\n\n{details}\n\n"
        "Fix: generate a short-lived user token in the Graph API Explorer and run\n"
        "`python refresh_token.py --bootstrap <token>` from the repo root.\n\n"
        "Raised by `pipeline/token_refresh.py`. Close this once the token works."
    )
    subprocess.run(
        ["gh", "issue", "create", "--repo", REPO, "--title", ALERT_TITLE,
         "--body", body, "--label", "stream:windsurf,type:bug,p0,automated"],
        check=True,
    )
    print(f"Alert raised: {summary}")


def refresh(env_path=".env", user_token: str | None = None,
            now: float | None = None) -> bool:
    """One run. True if the tokens were refreshed and the stored one is healthy.

    user_token: a short-lived token to start from (bootstrap); default is the
    stored long-lived one.
    """
    from dotenv import dotenv_values
    env = {**os.environ, **dotenv_values(env_path)}  # the file is the store
    app_id, app_secret = env.get("META_APP_ID"), env.get("META_APP_SECRET")
    if not (app_id and app_secret):
        raise_alert("Meta token refresh failed",
                    "META_APP_ID and META_APP_SECRET must be set in .env.")
        return False

    ok = True
    try:
        new_user = exchange_user_token(
            user_token or env["META_USER_ACCESS_TOKEN"], app_id, app_secret)
        new_page = derive_page_token(new_user)
    except (requests.RequestException, KeyError, ValueError) as e:
        raise_alert("Meta token refresh failed",
                    f"Existing tokens left in place.\n\n`{type(e).__name__}: {e}`")
        ok = False
    else:
        store_tokens(new_user, new_page, env_path)
        print("Tokens refreshed and stored.")

    page = os.environ.get("META_ACCESS_TOKEN") if ok else env.get("META_ACCESS_TOKEN")
    try:
        problem = expiry_problem(debug_token(page or "", app_id, app_secret), now)
    except (requests.RequestException, KeyError, ValueError) as e:
        problem = f"debug_token check failed: {type(e).__name__}: {e}"
    if problem:
        if ok:  # one alert per run is enough
            raise_alert("Meta publishing token check failed", problem)
        return False
    return ok
