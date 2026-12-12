#!/bin/sh
# Installs the Venture lead's systemd units into /etc/systemd/system, pointing at this checkout.
#   sh orchestrator/autostart-install.sh            the default instance: venture-lead.service and .timer
#   sh orchestrator/autostart-install.sh <name>     instance <name>: venture-lead@<name>.timer and .service
# Run as root from the permanent checkout, not from a task worktree.
set -e
here=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
units=/etc/systemd/system
instance=${1:-venture}
if [ "$instance" != venture ]; then
  # The name as `venture` spells it (lower case, [a-z0-9_-]): the unit, the workspace and the state dir agree.
  # "Venture" is the default instance too, and must not become a unit of its own next to the legacy one.
  instance=$(VENTURE_INSTANCE="$instance" "$here/orchestrator/bin/venture" paths --get instance) \
    || { echo "autostart-install: invalid instance '$1'" >&2; exit 1; }
  [ -n "$instance" ] || { echo "autostart-install: invalid instance '$1'" >&2; exit 1; }
fi
if [ "$instance" = venture ]; then
  sed "s|@REPO@|$here|g" "$here/orchestrator/systemd/venture-lead.service" >"$units/venture-lead.service"
  cp "$here/orchestrator/systemd/venture-lead.timer" "$units/venture-lead.timer"
  systemctl daemon-reload
  systemctl enable --now venture-lead.timer
  systemctl start venture-lead.service
  echo "Installed: venture-lead.timer enabled, herdr-up.sh ran from $here."
else
  name=$instance
  sed "s|@REPO@|$here|g" "$here/orchestrator/systemd/venture-lead@.service" >"$units/venture-lead@.service"
  cp "$here/orchestrator/systemd/venture-lead@.timer" "$units/venture-lead@.timer"
  systemctl daemon-reload
  systemctl enable --now "venture-lead@$name.timer"
  systemctl start "venture-lead@$name.service"
  echo "Installed: venture-lead@$name.timer enabled, herdr-up.sh $name ran from $here."
fi
