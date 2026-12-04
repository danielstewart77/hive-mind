# Operator host access

Operator host access is an explicit grant of administration over the Hive's Docker
host. An Operator can log in as `hive-operator`, run `sudo`, and manage Docker,
containers, files, and services. Grant it only to Minds, owners, and shared skill
authors you trust with that host. These SSH commands run directly on the host and
do not pass through Hive Tools approvals. The ordinary installer does not edit
OpenSSH or sudo configuration.

## Enable on a host

On the existing Hive's Linux Docker host, with a working `hivemind` Docker network
and OpenSSH listening on port 22:

```sh
sudo bash installer/operator-host.sh /path/to/hive-mind
```

The path is the host checkout you want Operators to maintain; it defaults to
the checkout the script was run from. The command sets up a dedicated,
password-locked account, a host SSH drop-in, and
`/var/lib/hive-operator`. It uses the installed host key and the Hive network's
private IPv4 subnet. Rerun the Hive installer to attach that directory to the
console, or on a hand-managed install add the following to the **hive-site**
service and recreate only that service:

```yaml
environment:
  HIVE_OPERATOR_HOST_ROOT: /operator_host
  HIVE_OPERATOR_HOST_SOURCE: /var/lib/hive-operator
volumes:
  - /var/lib/hive-operator:/operator_host:rw
```

The console must run as root to write the host key store and assign each Mind's
bundle to its container UID/GID (set the console's `HIVE_MIND_UID` and
`HIVE_MIND_GID` to match the Minds). Keep this host directory outside any project
mount roots available to Minds. Never attach the whole key store to a Mind.

Ensure Minds use an image built from this release so `ssh` and the host helper
are present. Use the shipped Operator role or add `operate-hive-host` to a
customized copy from the Roles page. The role catalog deliberately does not
overwrite local role customizations on an upgrade.

## Give, use, or remove access

Select **Operator** when creating a Mind, or save the role on an existing Mind
while signed in as a Hive administrator. Existing role assignments do not get
host access by themselves. The console creates one SSH identity for that Mind's
stable ID. The private part is attached read-only, and is never returned in the
API response or stored in a shared skill. Verify inside an Operator:

```sh
sh /usr/src/app/tools/stateless/operator_host/connect.sh 'sudo -n docker ps'
```

Operators have full read/write access to that checkout. Use
`hive-operator-repo COMMAND [ARGUMENT ...]` over SSH to run a command there
as the checkout's owner, including Git and file edits:

```sh
sh /usr/src/app/tools/stateless/operator_host/connect.sh 'hive-operator-repo git status --short'
```

If Docker publishes a different host gateway address, ensure the Mind can resolve
`host.docker.internal` to its Docker host and reach port 22. The helper requires
the pinned host key; it does not fall back to trusting a different server.

For installer or hand-managed Minds such as an Atlas defined in the primary
Compose file, first save Operator as an administrator. Use the Mount value
reported by the role endpoint (`attachments.operator_host_mount`) or substitute
the Mind's **ID**, not its name, below. Merge these entries into that Mind's
existing service, then rebuild and recreate only that service:

```yaml
extra_hosts:
  - host.docker.internal:host-gateway
volumes:
  - /var/lib/hive-operator/private/<mind-id>:/run/hive-operator:ro
```

Taking Operator away, or deleting the Operator role, removes the public
authorization for new SSH logins even if a Compose recreation is still waiting.
It does not terminate SSH sessions that are already open or undo commands
previously run as a host administrator. If host access has to be disabled
independently of Hive, disable logins for the dedicated account on the host and
terminate its sessions; changing a Hive inference key is not host revocation.

Removing a Mind without first taking Operator away also ends its host login.
The console checks once a minute, and when it starts, that every authorized
key belongs to a registered Mind that holds Operator, and removes any that
does not. Each removal is written to the console's log as
`operator_host.login_withdrawn`.
