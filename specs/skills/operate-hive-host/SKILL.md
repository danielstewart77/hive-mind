---
name: operate-hive-host
description: Administer this Hive's Docker host as an authorized Operator. Use for Docker, Compose, host services, configuration, builds, and deployments.
---

Run a host command with:

```sh
sh /usr/src/app/tools/stateless/operator_host/connect.sh 'sudo -n docker ps'
```

The shell inside the Mind is local to its container. The helper opens a
separate shell on this Hive's Docker host with the identity issued to this
Mind. Use `sudo -n` for root commands on the host. Use Docker there to enter
a Mind, read its state, or recreate a service. For example, check a running
Mind's host-side state with `sudo -n docker inspect --format '{{.State.Status}}' hive-mind-NAME`.

For full read/write access to the live hive-mind checkout, run
`hive-operator-repo` over the same SSH connection. It runs the command in
the checkout as its owner so edits and Git operations keep that user's
permissions:

```sh
sh /usr/src/app/tools/stateless/operator_host/connect.sh 'hive-operator-repo git status --short'
```

Operate within the task the human assigned. Keep credentials out of command
output and reports. If the helper reports no credentials, ask a Hive admin
to save the Operator role with host access enabled; do not reuse another
Mind's identity or change host authorization to compensate.
