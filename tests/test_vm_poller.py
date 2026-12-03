"""The backlog poller on the VM (#44): wrapper, systemd units, parked entries."""
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import yaml

import vm_poll
from pipeline.scheduler import filter_posts_due, load_calendar, mark_post_published

ROOT = Path(__file__).resolve().parent.parent
SYSTEMD = ROOT / "deployment" / "systemd"

BACKLOG = """posts:
  - id: due-post
    template: site_stats
    scheduled_date: "2026-01-01T09:00:00"
  - id: later-post
    template: site_stats
    scheduled_date: "2099-01-01T09:00:00"
"""


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _setup(tmp_path):
    """A bare 'origin', a VM checkout and a laptop checkout, both on main."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "content_backlog.yaml").write_text(BACKLOG, encoding="utf-8")
    (seed / "notes.txt").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "push", "-q", "origin", "main")
    vm = tmp_path / "vm"
    laptop = tmp_path / "laptop"
    _git(tmp_path, "clone", "-q", str(origin), str(vm))
    _git(tmp_path, "clone", "-q", str(origin), str(laptop))
    return origin, vm, laptop


def _fake_poll(published_log):
    """Stands in for `schedule.py --publish poll`: publishes what is due, marks it."""
    def poll(repo):
        path = str(Path(repo) / "content_backlog.yaml")
        for post in filter_posts_due(load_calendar(path)["posts"]):
            published_log.append(post["id"])
            mark_post_published(path, post["id"])
        return 0
    return poll


def test_vm_poll_skips_publish_when_pull_fails(tmp_path):
    origin, vm, _ = _setup(tmp_path)
    origin.rename(tmp_path / "gone.git")  # remote unreachable
    published = []

    rc = vm_poll.run(vm, poll=_fake_poll(published))

    assert rc != 0
    assert published == []


def test_vm_poll_failed_push_does_not_republish(tmp_path):
    origin, vm, laptop = _setup(tmp_path)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    published = []

    rc = vm_poll.run(vm, poll=_fake_poll(published))

    assert rc != 0, "a failed push must fail the run"
    assert published == ["due-post"]
    assert _git(vm, "rev-list", "--count", "origin/main..HEAD") == "1"

    # The laptop pushes meanwhile, so the next run has to rebase its stranded commit.
    hook.unlink()
    (laptop / "notes.txt").write_text("laptop edit\n", encoding="utf-8")
    _git(laptop, "commit", "-q", "-am", "laptop")
    _git(laptop, "push", "-q", "origin", "main")

    rc = vm_poll.run(vm, poll=_fake_poll(published))

    assert rc == 0
    assert published == ["due-post"], "published again after a failed push"
    _git(laptop, "pull", "-q", "--rebase")
    backlog = yaml.safe_load((laptop / "content_backlog.yaml").read_text(encoding="utf-8"))
    assert backlog["posts"][0]["published"] is True
    assert (laptop / "notes.txt").read_text(encoding="utf-8") == "laptop edit\n"


def test_vm_poll_commits_nothing_when_nothing_changes(tmp_path):
    _, vm, _ = _setup(tmp_path)
    head = _git(vm, "rev-parse", "HEAD")

    assert vm_poll.run(vm, poll=lambda repo: 0) == 0
    assert _git(vm, "rev-parse", "HEAD") == head


def test_vm_poll_pushes_state_even_when_a_publish_fails(tmp_path):
    """A failed publish bumps publish_attempts; that has to reach main too."""
    _, vm, laptop = _setup(tmp_path)

    def failing_poll(repo):
        p = Path(repo) / "content_backlog.yaml"
        p.write_text(p.read_text(encoding="utf-8") + "# attempt\n", encoding="utf-8")
        return 1

    assert vm_poll.run(vm, poll=failing_poll) != 0
    _git(laptop, "pull", "-q", "--rebase")
    assert "# attempt" in (laptop / "content_backlog.yaml").read_text(encoding="utf-8")


def _unit(name):
    return (SYSTEMD / name).read_text(encoding="utf-8")


def test_poller_unit_pings_healthcheck_after_every_run():
    service = _unit("wwts-igpoller.service")
    assert "Type=oneshot" in service
    assert "EnvironmentFile=/opt/wwts-content/.env" in service
    assert "Environment=PYTHONIOENCODING=utf-8" in service
    assert "vm_poll.py" in service
    stop_post = [l for l in service.splitlines() if l.startswith("ExecStopPost=")]
    assert len(stop_post) == 1, "exactly one ping per run"
    assert "HC_PING_IGPOLLER" in stop_post[0]
    assert "SERVICE_RESULT" in stop_post[0] and "/fail" in stop_post[0]
    timeout = [l for l in service.splitlines() if l.startswith("TimeoutStartSec=")]
    assert timeout and int(timeout[0].split("=")[1]) >= 1200

    timer = _unit("wwts-igpoller.timer")
    assert "OnCalendar=*:0/30" in timer
    assert "Unit=wwts-igpoller.service" in timer



def test_token_refresh_unit_pings_healthcheck_after_every_run():
    """#49: the weekly Meta token refresh runs beside the poller on the VM."""
    service = _unit("wwts-igtoken.service")
    assert "Type=oneshot" in service
    assert "WorkingDirectory=/opt/wwts-content" in service
    assert "EnvironmentFile=/opt/wwts-content/.env" in service
    assert "refresh_token.py" in service
    stop_post = [l for l in service.splitlines() if l.startswith("ExecStopPost=")]
    assert len(stop_post) == 1, "exactly one ping per run"
    assert "HC_PING_IGTOKEN" in stop_post[0]
    assert "SERVICE_RESULT" in stop_post[0] and "/fail" in stop_post[0]

    timer = _unit("wwts-igtoken.timer")
    assert "OnCalendar=weekly" in timer or "OnCalendar=Mon" in timer
    assert "Persistent=true" in timer, "a VM down on the day must still refresh"
    assert "Unit=wwts-igtoken.service" in timer

    install = (ROOT / "scripts" / "install_vm_poller.sh").read_text(encoding="utf-8")
    assert "wwts-igtoken.service" in install and "wwts-igtoken.timer" in install
    assert "HC_PING_IGTOKEN" in install

def test_post_without_scheduled_date_is_never_due():
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    assert filter_posts_due([{"id": "parked", "template": "rider_profile"}], now=now) == []

    posts = {p["id"]: p for p in load_calendar(str(ROOT / "content_backlog.yaml"))["posts"]}
    parked = [f"{e}2025-rp-{d}{n}" for e in ("aloha", "chile") for d in "mw" for n in (1, 2, 3)]
    for pid in parked:
        assert not posts[pid].get("published"), pid
        assert "scheduled_date" not in posts[pid], f"{pid} is not parked"


def test_actions_poller_has_no_schedule():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "poll-backlog.yml").read_text(encoding="utf-8"))
    triggers = wf.get("on", wf.get(True))  # PyYAML reads a bare `on:` as True
    assert "schedule" not in triggers
    assert "workflow_dispatch" in triggers
