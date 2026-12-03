"""One poll of the content backlog on the VM (#44). Run by wwts-igpoller.service.

pull main -> publish what is due -> commit the backlog state -> push.

The order is the safety: nothing publishes unless the pull succeeded, so a post
marked published elsewhere is never posted twice. A failed push leaves the commit
in this checkout, and the next run's `pull --rebase` replays it, so the post stays
marked published here and is not posted again either.

Exits non-zero if the pull, a publish or the push failed; systemd turns that into
a /fail ping to Healthchecks.
"""
import subprocess
import sys
from pathlib import Path

BACKLOG = "content_backlog.yaml"
IDENTITY = ["-c", "user.name=wwts-igpoller", "-c", "user.email=igpoller@localhost"]


def _git(repo, *args):
    print("$ git " + " ".join(args), flush=True)
    return subprocess.run(["git", *IDENTITY, *args], cwd=repo).returncode


def _schedule_poll(repo):
    return subprocess.run(
        [sys.executable, "schedule.py", "--calendar", BACKLOG, "--publish", "poll"],
        cwd=repo,
    ).returncode


def run(repo, poll=_schedule_poll):
    if _git(repo, "pull", "--rebase", "origin", "main") != 0:
        _git(repo, "rebase", "--abort")  # no-op unless the rebase half-applied
        print("Pull failed: publishing nothing.", flush=True)
        return 1

    poll_rc = poll(repo)

    _git(repo, "add", BACKLOG)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode != 0:
        if _git(repo, "commit", "-q", "-m", "Update backlog state (published / failure attempts)") != 0:
            return 1

    if _ahead(repo):  # includes a commit stranded by an earlier failed push
        if _git(repo, "pull", "--rebase", "origin", "main") != 0 or _git(repo, "push", "origin", "HEAD:main") != 0:
            _git(repo, "rebase", "--abort")
            print("Push failed: the state commit stays here and goes out next run.", flush=True)
            return 1

    return poll_rc


def _ahead(repo):
    out = subprocess.run(
        ["git", "rev-list", "--count", "origin/main..HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    return out not in ("", "0")


if __name__ == "__main__":
    sys.exit(run(Path(__file__).resolve().parent))
