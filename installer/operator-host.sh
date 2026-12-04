#!/usr/bin/env bash
# Explicit host-admin opt-in. The ordinary installer does not change sshd or sudo.
set -euo pipefail
umask 022

die() { printf 'Operator host setup: %s\n' "$*" >&2; exit 1; }
[[ $# -le 1 ]] || die "usage: sudo bash installer/operator-host.sh [hive-mind-checkout]"
[[ ${EUID} == 0 ]] || die "run this on the Docker host with sudo"
for tool in docker sshd ssh-keygen useradd passwd getent visudo python3 install systemctl; do
  command -v "$tool" >/dev/null || die "$tool is required"
done

checkout=$(realpath -- "${1:-$(dirname -- "${BASH_SOURCE[0]}")/..}")
[[ "$checkout" != *$'\n'* && -e "$checkout/.git" && -f "$checkout/Dockerfile" && -d "$checkout/modules/hive" ]] ||
  die "pass the path to the writable hive-mind Git checkout"
state=/var/lib/hive-operator
account=hive-operator
account_home=/var/lib/hive-operator-user
helper=/usr/local/libexec/hive-operator-authorized-keys
repo_helper=/usr/local/bin/hive-operator-repo
dropin=/etc/ssh/sshd_config.d/50-hive-operator.conf
sudoers=/etc/sudoers.d/90-hive-operator
[[ ! -L "$state" && ! -L "$state/authorized" && ! -L "$state/private" ]] ||
  die "credential storage cannot be a symlink"
[[ -d /etc/ssh/sshd_config.d && -d /etc/sudoers.d ]] ||
  die "OpenSSH and sudo drop-in folders are required"
if systemctl is-active --quiet ssh; then
  ssh_service=ssh
elif systemctl is-active --quiet sshd; then
  ssh_service=sshd
else
  die "start the host's OpenSSH service first"
fi

# SSH must see source addresses from this Hive's container subnet.
network=$(docker network inspect hivemind --format '{{json .IPAM.Config}}' | python3 -c '
import ipaddress, json, sys
nets = [ipaddress.ip_network(row["Subnet"]) for row in json.load(sys.stdin) if "Subnet" in row]
private = [n for n in nets if n.version == 4 and n.is_private and n.prefixlen >= 8]
if len(private) != 1:
    raise SystemExit("the hivemind network must have one private IPv4 subnet")
print(private[0])
')
[[ -n "$network" ]] || die "the hivemind Docker network is missing"
if [[ -f "$state/source_network" && $(cat "$state/source_network") != "$network" ]]; then
  die "the Hive subnet changed; revoke existing Operator keys before reconfiguring"
fi
host_key=$(ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key) ||
  die "configure an Ed25519 SSH host key first"
host_key=$(awk '{print $1 " " $2}' <<<"$host_key")
[[ "$host_key" == "ssh-ed25519 "* ]] || die "expected an Ed25519 host key"

work=$(mktemp -d)
trap 'rm -f -- "$work/keys" "$work/sshd" "$work/sudoers" "$work/known_hosts" "$work/source_network" "$work/repo" "$work/checkout"; rmdir -- "$work"' EXIT
cat >"$work/keys" <<'KEYS'
#!/bin/sh
for key in /var/lib/hive-operator/authorized/*.pub; do
    [ -f "$key" ] && [ ! -L "$key" ] && cat -- "$key"
done
exit 0
KEYS
cat >"$work/repo" <<'REPO'
#!/bin/bash
set -eu
if [[ $# -eq 0 ]]; then
  printf '%s\n' 'Usage: hive-operator-repo COMMAND [ARGUMENT ...]' >&2
  exit 2
fi
IFS= read -r checkout </var/lib/hive-operator/checkout
owner=$(sudo -n /usr/bin/stat -c %u -- "$checkout")
exec sudo -n -H -u "#$owner" -- /bin/bash -c 'cd -- "$1"; shift; exec "$@"' hive-operator-repo "$checkout" "$@"
REPO
printf '%s\n' "$checkout" >"$work/checkout"
cat >"$work/sshd" <<'SSHD'
Match User hive-operator
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AuthorizedKeysFile none
    AuthorizedKeysCommand /usr/local/libexec/hive-operator-authorized-keys
    AuthorizedKeysCommandUser nobody
    DisableForwarding yes
Match all
SSHD
printf '%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$account" >"$work/sudoers"
printf 'hive-operator %s\n' "$host_key" >"$work/known_hosts"
printf '%s\n' "$network" >"$work/source_network"

for item in "$helper:$work/keys" "$repo_helper:$work/repo" "$dropin:$work/sshd" "$sudoers:$work/sudoers"; do
  dest=${item%%:*}
  src=${item#*:}
  [[ ! -L "$dest" ]] || die "$dest cannot be a symlink"
  if [[ -e "$dest" ]] && ! cmp -s "$dest" "$src"; then
    die "$dest already exists with different contents"
  fi
done
visudo -cf "$work/sudoers" >/dev/null
if getent passwd "$account" >/dev/null; then
  [[ -f "$state/.managed-account" ]] ||
    die "$account already exists and was not created by this installer"
  [[ $(getent passwd "$account" | cut -d: -f6-7) == "$account_home:/bin/bash" ]] ||
    die "$account no longer matches the managed account"
else
  useradd --system --create-home --home-dir "$account_home" --shell /bin/bash "$account"
  install -d -o root -g root -m 0755 "$state"
  install -o root -g root -m 0600 /dev/null "$state/.managed-account"
fi
[[ $(passwd -S "$account" | awk '{print $2}') == L ]] || die "$account must have a locked password"

install -d -o root -g root -m 0755 "$state" "$state/authorized" "$(dirname "$helper")"
install -d -o root -g root -m 0700 "$state/private"
install -o root -g root -m 0755 "$work/keys" "$helper"
install -o root -g root -m 0755 "$work/repo" "$repo_helper"
new_dropin=false
[[ -e "$dropin" ]] || new_dropin=true
install -o root -g root -m 0644 "$work/sshd" "$dropin"
if ! sshd -t || ! sshd -T -C user=hive-operator,host=localhost,addr=127.0.0.1 |
    grep -Fx "authorizedkeyscommand $helper" >/dev/null; then
  if "$new_dropin"; then rm -f -- "$dropin"; fi
  die "sshd did not accept the Operator login configuration"
fi
install -o root -g root -m 0440 "$work/sudoers" "$sudoers"
install -o root -g root -m 0644 "$work/source_network" "$state/source_network"
install -o root -g root -m 0644 "$work/checkout" "$state/checkout"
systemctl reload "$ssh_service"
install -o root -g root -m 0644 "$work/known_hosts" "$state/known_hosts"
printf '%s\n' 'Host access is enabled. Rerun the Hive installer to attach the Operator key store to the console.'
