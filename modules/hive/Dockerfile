FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt requirements-kerberos.txt ./
# python-gssapi has no Linux wheel: it is compiled here against MIT Kerberos,
# whose build tools are removed again once it is installed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git libgssapi-krb5-2 gcc libkrb5-dev \
    && pip install --no-cache-dir -r requirements.txt -r requirements-kerberos.txt \
    && apt-get purge -y gcc libkrb5-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# The hive's data-access layer, from a build context of its own
# (hive-mind's modules/hive-data, see docker-compose.yml) rather than from git. `--no-deps` is deliberate — its dependencies are
# declared in requirements.txt above, where this image's resolver can see
# them beside everything else.
COPY --from=hive_data . /tmp/hive-data
RUN pip install --no-cache-dir --no-deps /tmp/hive-data && rm -rf /tmp/hive-data

# Accounts, sessions and the data store — the modules this site shares with
# the terminal site, installed from this repository rather than copied into
# each. Editable, and bind-mounted in compose beside ./src, so a change to
# the shared auth lands on a restart like a change to any other module
# rather than on a rebuild. `--no-deps` for the same reason as above.
COPY hive_site/ ./hive_site/
RUN pip install --no-cache-dir --no-deps -e ./hive_site

COPY src/ ./src/

# The tracked programs a new Claude or codex mind is given, and the installer that places
# them: minds/harness of this checkout, from a build context of its own (docker-compose.yml).
# The console runs this code, and holds every mind's key folder, so it runs a copy its image
# holds, which no mind can write, and never the minds folder, which every container mind can.
COPY --from=tracked_harness . /opt/tracked_programs/minds/harness
RUN touch /opt/tracked_programs/minds/__init__.py \
    && find /opt/tracked_programs -name __pycache__ -prune -exec rm -rf {} + \
    && chmod -R go-w /opt/tracked_programs

ENV HIVE_HOST=0.0.0.0

CMD ["python", "src/main.py"]
