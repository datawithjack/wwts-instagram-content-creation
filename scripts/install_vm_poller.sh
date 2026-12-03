#!/usr/bin/env bash
# Set up the backlog poller (#44) and the weekly Meta token refresh (#49) on the VM. Safe to re-run: every step checks
# before it acts. Run as ubuntu on the VM:
#
#   bash install_vm_poller.sh
#
# Stops and says what to do when it needs a person: adding the deploy key to
# GitHub, or filling in .env (copy it from the laptop with scp; never paste
# values into a terminal).
#
# The first install enables the timer only if a dry-run poll finds nothing due,
# so it cannot post a backlog of overdue entries the moment it switches on.
set -euo pipefail

DIR=/opt/wwts-content
REPO=git@github.com:datawithjack/wwts-instagram-content-creation.git
KEY=$HOME/.ssh/wwts-content-deploy
SSH_CMD="ssh -i $KEY -o IdentitiesOnly=yes"
UNITS="wwts-igpoller.service wwts-igpoller.timer wwts-igtoken.service wwts-igtoken.timer"

# 1. Deploy key: write access to this repo only.
if [[ ! -f $KEY ]]; then
  ssh-keygen -q -t ed25519 -N '' -C wwts-igpoller -f "$KEY"
  echo "Add this as a deploy key WITH write access on the repo, then re-run:"
  cat "$KEY.pub"
  exit 2
fi
ssh-keygen -F github.com >/dev/null || ssh-keyscan -t ed25519 github.com >> "$HOME/.ssh/known_hosts" 2>/dev/null

# 2. Checkout, on main.
sudo mkdir -p "$DIR"
sudo chown "$USER:$USER" "$DIR"
[[ -d $DIR/.git ]] || GIT_SSH_COMMAND=$SSH_CMD git clone -q "$REPO" "$DIR"
git -C "$DIR" config core.sshCommand "$SSH_CMD"
git -C "$DIR" checkout -q main
git -C "$DIR" pull -q --rebase origin main

# 3. venv and Chromium.
python3 -m venv --help >/dev/null 2>&1 || sudo apt-get install -y -q python3-venv
[[ -x $DIR/venv/bin/python ]] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
sudo "$DIR/venv/bin/playwright" install-deps chromium >/dev/null
"$DIR/venv/bin/playwright" install chromium

# 4. .env: names checked, values never printed.
[[ -f $DIR/.env ]] || touch "$DIR/.env"
chmod 600 "$DIR/.env"
missing=
for v in META_ACCESS_TOKEN META_INSTAGRAM_ACCOUNT_ID R2_ACCOUNT_ID R2_ACCESS_KEY_ID \
         R2_SECRET_ACCESS_KEY R2_BUCKET_NAME R2_PUBLIC_URL HC_PING_IGPOLLER \
         META_APP_ID META_APP_SECRET META_USER_ACCESS_TOKEN HC_PING_IGTOKEN; do
  grep -q "^$v=." "$DIR/.env" || missing="$missing $v"
done
if [[ -n $missing ]]; then
  echo "$DIR/.env is missing:$missing"
  exit 2
fi

# 5. Units, copied from the checkout: that copy is the source of truth.
for u in $UNITS; do sudo install -m 644 "$DIR/deployment/systemd/$u" /etc/systemd/system/; done
sudo systemctl daemon-reload

# 6. Token refresh timer: no gate, a refresh posts nothing.
sudo systemctl enable -q wwts-igtoken.timer
sudo systemctl restart wwts-igtoken.timer

# 7. Poller timer.
if systemctl is-enabled -q wwts-igpoller.timer; then
  sudo systemctl restart wwts-igpoller.timer
else
  out=$(cd "$DIR" && venv/bin/python schedule.py --calendar content_backlog.yaml --publish poll --dry-run)
  echo "$out"
  if ! grep -q "^0 post(s) due" <<<"$out"; then
    echo "Posts are due: timer NOT enabled. Park or publish them, then re-run."
    exit 3
  fi
  sudo systemctl enable --now wwts-igpoller.timer
fi
systemctl list-timers wwts-igpoller.timer wwts-igtoken.timer --no-pager
