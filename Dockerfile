# The app tree as the build context has it, minus the Hive Tools source.
FROM ubuntu:24.04 AS app-tree
WORKDIR /tree
COPY . .
RUN rm -rf /tree/modules/hive-tools \
    && if [ -e /tree/modules/hive-tools ] \
       || [ -n "$(find /tree -type f \( -name auth_api.py -o -name mint_health_token.py -o -name docker_ops.py \) -print -quit)" ]; then \
         echo "BUILD STOPPED: the Hive Tools source is still in the build tree after it was removed, at modules/hive-tools or somewhere it has moved to. Fix the removal step in this Dockerfile; no mind image may carry that source." >&2; \
         exit 1; \
       fi

FROM ubuntu:24.04 AS mind

WORKDIR /usr/src/app

# System deps + GitHub CLI (Node.js is installed from NodeSource below)
# jq required by the per-mind bash hooks under minds/<name>/.claude/hooks/ and .codex/hooks/.
# tmux hosts the browser terminal — a session's harness CLI runs inside it
# (minds/pty_attach.py), so a tile is a client rather than the conversation.
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv python3-dev gcc libpq-dev curl jq \
    ca-certificates gnupg \
    ffmpeg git tmux openssh-client \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
       > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

RUN ln -sf /usr/bin/python3 /usr/bin/python

# Node.js 22 from NodeSource, not Ubuntu 24.04's apt nodejs (18.19). The dsh
# harness tree imports `parseEnv` from `node:util`, which node 18 does not
# export, so its launcher dies on its first import; its own manifest asks for
# ^22.19 || >=24. Claude Code and Codex both run on 22 as well, so one node
# serves every harness rather than one image per harness.
RUN mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*


# Non-root user, at the host operator's uid/gid so bind-mounted files stay
# theirs. Ubuntu 24.04 ships uid/gid 1000 as 'ubuntu', so rename it, then move
# it when the host's ids differ. `-o` because the host's id may already be
# taken inside the image (gid 100 is `users`): the name is what the image
# uses, the number only has to match the host.
ARG UID=1000
ARG GID=1000
RUN usermod -l hivemind -d /home/hivemind -m ubuntu \
    && groupmod -n hivemind ubuntu \
    && if [ "$GID" != "1000" ]; then groupmod -o -g "$GID" hivemind; fi \
    && if [ "$UID" != "1000" ]; then usermod -o -u "$UID" -g "$GID" hivemind; fi \
    && mkdir -p /home/hivemind/.cache \
    && chown -R hivemind:hivemind /home/hivemind

# Claude Code CLI — baked into the image's default (root-owned) global npm
# dir; rebuild the image to update.
RUN npm install -g @anthropic-ai/claude-code

# Codex CLI — installs to a hivemind-owned prefix instead of npm's default
# root-owned global dir, so `npm install -g @openai/codex` also works at
# runtime as the non-root hivemind user. A docker-compose volume mounted at
# this exact path (see minds/nagatha and minds/bilby's container/compose.yaml)
# shares one codex install across every codex-harness container on a host —
# Docker seeds a fresh named volume from whatever's already here in the
# image, so this RUN doubles as the fallback baseline if that volume is
# ever stale or missing.
ENV NPM_CONFIG_PREFIX=/home/hivemind/.npm-global
ENV PATH="/home/hivemind/.npm-global/bin:${PATH}"
RUN npm install -g @openai/codex \
    && chown -R hivemind:hivemind /home/hivemind/.npm-global

# dsh is the third harness every mind runs, and it is not installed here: the
# harness is a built working copy of our fork, bind-mounted read-only at
# /opt/dsh with DSH_BIN naming its launcher (see minds/example's fragment).
# Node 22 above is what it needs from the image.

# Python venv + deps — installed to /opt/venv so bind mounts don't clobber it
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --upgrade pip "setuptools<81" wheel
COPY requirements.txt .
RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# The chat surfaces (Telegram, Discord) are this repository's own
# modules/hive-surfaces, installed from a named build context, `hive_surfaces`,
# that the compose file points at that folder (named, because this image's own
# context excludes modules/ in .dockerignore and a named context is not read
# through it). So the commit that built the image names the surfaces code it
# runs; nothing is fetched from GitHub. The package pulls in discord.py and
# the rest of its own dependencies, which requirements.txt deliberately does
# not repeat. Every build of this Dockerfile needs the context:
# `additional_contexts: hive_surfaces: ./modules/hive-surfaces` in compose, or
# `--build-context hive_surfaces=modules/hive-surfaces` on the command line.
COPY --from=hive_surfaces . /tmp/hive-surfaces
RUN /opt/venv/bin/pip install --no-cache-dir /tmp/hive-surfaces \
    && rm -rf /tmp/hive-surfaces

# Playwright browsers (installed as root before USER switch, shared path)
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers
RUN /opt/venv/bin/playwright install --with-deps chromium

# App code (overridden by bind mount in dev, baked in for production).
# --chown rather than a `chown -R` afterwards: a recursive chown rewrites every
# file it touches, so the layer it writes is a second full copy of everything
# COPY just brought in. See .dockerignore for what the context does not carry.
#
# The Hive Tools source is never in this image (story 891): it is the human-
# approval boundary. The build context's own ignore file leaves modules/ out of a
# build from a host folder, but Docker does not read that file for a build from a
# git address, which copies the whole tree. So the tree is copied into a stage of
# its own, the tools' source is deleted there, and only the result is copied
# into this image: no layer of the image ever holds it, however the build starts.
# A console-made mind also has an empty mount laid over the same path; neither
# replaces the other.
COPY --from=app-tree --chown=hivemind:hivemind /tree/ ./

RUN mkdir -p /usr/src/app/data \
    && chown hivemind:hivemind /usr/src/app /usr/src/app/data

USER hivemind

EXPOSE 8420
CMD ["/opt/venv/bin/python3", "server.py"]

# The chief of staff's image: the mind image plus `hive_data`, which its
# ledger tool (tools/stateless/staff_ledger) reaches its own Postgres schema
# through. A target of its own, so no other mind carries a database driver it
# has no use for, and so their builds never ask for the `hive_data` context.
# From a named build context, `hive_data`, that the mind's compose fragment
# points at this checkout's modules/hive-data (named, because this image's own
# context excludes modules/ in .dockerignore and a named context is not read
# through it); asyncpg is its one dependency. Built with `target: mind-ledger`
# and `additional_contexts: hive_data:` in that mind's compose fragment.
#
# The baked copy is for the dependencies and the metadata, not the code the
# container runs: the fragment mounts the checkout's modules/hive-data/hive_data
# read-only over /opt/venv/lib/python3.12/site-packages/hive_data, as comms
# does. The ledger tool is bind-mounted live from this checkout, so a baked
# library stands still while the tool moves; on 2026-11-15 that left Stash
# unable to record a question, link a board item or register a sub-agent.
# Both tools refuse by name when the library they loaded is behind them.
FROM mind AS mind-ledger
USER root
COPY --from=hive_data . /tmp/hive-data
RUN /opt/venv/bin/pip install --no-cache-dir "asyncpg>=0.29" /tmp/hive-data \
    && rm -rf /tmp/hive-data
USER hivemind

# A mind created from the console for a person (hive story 2.1.9). Its code
# belongs to root, so the mind cannot rewrite the server that receives the
# gateway's and the console's calls; only data/ and the folders its compose
# file mounts are its own. Built from the published tree, never the host
# checkout, so nothing untracked is in it.
FROM mind AS locked-mind
USER root
RUN chown -R root:root /usr/src/app \
    && chown hivemind:hivemind /usr/src/app/data
USER hivemind


# The default target, so every other mind's build is the mind image as it
# always was.
FROM mind
