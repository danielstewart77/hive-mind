"""The one compose file and the one .env the installed hive runs from.

Generated under `$HIVE_HOME`, never the repositories' own compose files: those
carry one household's paths, cookie domain and GPU, and the hive on the
machine that wrote them mounts them live. This builds from the cloned
repositories' Dockerfiles instead.

Written as JSON, which is YAML, so the standard library can write it and
`docker compose config` reads it unchanged. Every secret is a `${NAME}`
reference into `.env`, so the live `.env` stays the one place a value lives
and a value changed there reaches every service that uses it.

Rules the rendered file keeps, each one a bug when it was not kept:
- project name `hive`, every volume named explicitly — a project or volume
  name derived from the folder changes when the folder does, and a Postgres
  volume that changes name is a new, empty database beside the old password;
- no service is rendered that the selection does not install, and nothing
  waits (`depends_on`) on one that is not rendered;
- nothing asks for a GPU;
- every bind mount's source lies under the install folder and is created
  before the first `up` (`prepare_mounts`), or Docker creates it root-owned —
  the one exception the Docker socket, which the tools service needs to
  restart a mind, and which is mounted, never created;
- the host's web proxy reaches every build and container, with NO_PROXY
  covering every hive service so their own traffic never goes through it.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from installer import plan
from installer.adapters import dsh, mind_image, proxy as proxy_adapter, site, tools
from installer.paths import MODULES, Home
from installer.host import Host

PROJECT = "hive"
NETWORK = "hivemind"

POSTGRES = "hive-postgres"
COMMS = "hive-comms"
LUCENT = "hive-lucent"
OLLAMA = "hive-ollama"
CONSOLE = "hive-site"
TERMINAL = "terminal-site"
VOICE = "hive-mind-voice"
TELEGRAM = "hive-telegram"
DISCORD = "hive-discord"

CONSOLE_PORT = 8710
TERMINAL_PORT = 8711
COMMS_HOST_PORT = 8426
LUCENT_HOST_PORT = 8425

COMMS_URL = f"http://{COMMS}:8424"
LUCENT_URL = f"http://{LUCENT}:8424"
OLLAMA_URL = f"http://{OLLAMA}:11434"
VOICE_URL = f"http://{VOICE}:8422"

POSTGRES_IMAGE = "pgvector/pgvector:pg17"
PG_VOLUME = "hive_postgres"
CONSOLE_IMAGE = "hive/console:local"
OLLAMA_IMAGE = "ollama/ollama:latest"
#: The models an installer-run proxy serves from the hive's Ollama, pulled
#: and registered before anything needs them. Every model call in the hive
#: goes through the proxy with the one key; nothing calls Ollama for one.
EMBEDDING_MODEL = "qwen3-embedding:8b"
CLASSIFIER_MODEL = "gpt-oss:20b-32k"
#: lucent's `memory.memories.embedding` is `vector(4096)`.
EMBEDDING_DIMENSIONS = 4096
#: The .env names of the two models chosen at install: lucent embeds with
#: the first; lucent's pruner and the capture hook classify with the second.
EMBEDDING_MODEL_VAR = "LUCENT_EMBEDDING_MODEL"
CLASSIFIER_MODEL_VAR = "HIVE_CLASSIFIER_MODEL"

APP = "/usr/src/app"
#: hive-mind's modules, hidden from every container that mounts the whole
#: hive-mind tree: a mind reaches Hive Tools over its API, never its code, and
#: the other modules are not its to read either. Only an operator, on the host,
#: works in them.
NO_MODULES = f"{APP}/{MODULES}:ro"
#: Their history too: every module's objects live in hive-mind's own .git.
NO_MODULE_HISTORY = f"{APP}/.git/{MODULES}:ro"

#: Secrets the installer always makes.
BASE_SECRETS = (
    "SMS_INBOUND_HMAC_SECRET",
    "HIVE_SECRET_KEY",
)

#: Comms holders minted for a service: none. The two sites and the tools ask
#: the gateway with the key of the person (or mind) they act for, and the bots
#: and the voice servers likewise (a bot presents its mind's own key, a voice
#: server the key of whoever calls it), so no service holds a gateway key that
#: stands for anyone.
COMMS_SERVICE_HOLDERS: dict[str, str] = {}
#: Memory-store holders minted for a service, role `service`, which may name the
#: mind it reads for. Comms composes every mind's prompt from the memory store,
#: so it reads for any mind; the hive site's rules page still lists and edits
#: rules with the site's own value (held for later, with the rules page).
LUCENT_SERVICE_HOLDERS = {"comms": COMMS, "console": CONSOLE}


def _build_var(name: str) -> str:
    return "HIVE_MIND_BUILD_" + name.upper()


def new_mind_build_values(host: Host, answers: dict) -> dict[str, str]:
    """The web proxy as `.env` holds it for the image build of a mind the
    console creates; that mind's compose fragment names these variables and
    never the values. Empty on a host with no web proxy."""
    web = host.proxy_env([*reserved_service_names(answers), *given_hosts(answers)])
    return {_build_var(k): v for k, v in web.items()}


def env_ref(name: str) -> str:
    return "${%s}" % name


def token_var(service: str, holder: str) -> str:
    return f"{service}_TOKEN_" + holder.upper().replace("-", "_")


#: The proxy key the hive's own services (lucent's embeddings and classifier,
#: the console, the tools' model calls) present. Theirs alone: the mind's key
#: opens the gateway, the memory store and the tools as that mind, so a service
#: holding it would hold the mind's identity.
SERVICE_PROXY_KEY = "SERVICE_PROXY_KEY"
#: The proxy client that key belongs to.
SERVICE_PROXY_CLIENT = "hive-services"


def mind_key_var(mind: str) -> str:
    """The line an install made before key files kept a mind's one key under in
    `.env`. Read once to seed the key file and then dropped from `.env`: a mind
    on its one key has its key in its own key file and nowhere in `.env`."""
    return "MIND_KEY_" + mind.upper().replace("-", "_")


#: Where a mind's key folder appears inside the mind, and the file in it
#: (the same as the console's mind_key_files; hive-mind's core/mind_key reads it).
KEY_MOUNT = "/run/mind-key"
#: The install's folder of generated skills, relative both to the install
#: folder on the host and to the code inside a mind. The console spells the
#: same two places in `configuration_data.WORKFLOW_SKILLS_*`.
WORKFLOW_SKILLS = "install/workflow-skills"
KEY_FILE = "key"
#: Where the console sees the key root, read-write.
CONSOLE_KEY_ROOT = "/mind_keys"
OPERATOR_HOST_DIR = Path("/var/lib/hive-operator")
OPERATOR_CONSOLE_DIR = "/operator_host"


def on_one_key(home: Home, answers: dict) -> bool:
    """Whether the installed mind is run on its one key.

    A fresh install is. An install that already holds the mind's per-service
    values (made before the one key) keeps running on them: its gateway and
    memory-store rows carry those values, and switching the mind to another
    value on a rerun would leave it presenting one nothing accepts. It moves
    when its key is moved, and the old values are retired after.
    """
    mind = answers.get("mind_name")
    if not mind:
        return True
    from installer import secrets_store
    return not secrets_store.current(home).get(token_var("COMMS", mind))


def service_holders(answers: dict) -> dict[str, list[str]]:
    """{"comms": [...], "lucent": [...]}: the service holders this install mints."""
    pieces = plan.installed(answers)
    comms = [h for piece, h in COMMS_SERVICE_HOLDERS.items()
             if piece in pieces and (piece != "voice" or plan.mode(answers, "voice") == plan.HERE)]
    lucent = [h for piece, h in LUCENT_SERVICE_HOLDERS.items() if piece in pieces]
    return {"comms": comms, "lucent": lucent}


def secret_names(answers: dict, one_key: bool = True) -> list[str]:
    """Every value the installer generates for this selection. The mind's own
    key is not one of them: the proxy issues it (or the operator typed it)."""
    names = list(BASE_SECRETS)
    if plan.runs_here(answers, "postgres"):
        names.append("HIVE_PG_PASSWORD")
    if plan.runs_here(answers, "proxy"):
        names += ["PROXY_SESSION_SECRET", "PROXY_ADMIN_PASSWORD"]
    if "tools" in plan.installed(answers):
        names += list(tools.SECRETS)
    holders = service_holders(answers)
    names += [token_var("COMMS", h) for h in holders["comms"]]
    names += [token_var("LUCENT", h) for h in holders["lucent"]]
    mind = answers.get("mind_name")
    if mind and not one_key:
        names += [token_var("COMMS", mind), token_var("LUCENT", mind)]
    return names


def database_url(answers: dict, values: dict) -> str:
    if plan.runs_here(answers, "postgres"):
        user, password, host, port, db = "hive", values["HIVE_PG_PASSWORD"], POSTGRES, "5432", "hive"
    else:
        user = answers["postgres_user"]
        password = values["POSTGRES_PASSWORD"]
        host, port, db = answers["postgres_host"], str(answers.get("postgres_port") or 5432), \
            answers.get("postgres_db") or "hive"
    q = urllib.parse.quote
    return f"postgresql://{q(user, safe='')}:{q(password, safe='')}@{host}:{port}/{q(db, safe='')}"


def proxy_url(answers: dict) -> str:
    if plan.runs_here(answers, "proxy"):
        return proxy_adapter.URL
    return str(answers["proxy_url"]).rstrip("/")


def embeddings_url(answers: dict) -> str:
    return OLLAMA_URL if plan.runs_here(answers, "embeddings") else \
        str(answers["embeddings_url"]).rstrip("/")


def voice_url(answers: dict) -> str | None:
    m = plan.mode(answers, "voice")
    if m == plan.HERE:
        return VOICE_URL
    if m == plan.EXISTING:
        return str(answers["voice_url"]).rstrip("/")
    return None


def given_hosts(answers: dict) -> list[str]:
    """The host names of every address the operator gave: what the hive
    reaches directly, so each must be in NO_PROXY."""
    urls = []
    if plan.runs_elsewhere(answers, "embeddings"):
        urls.append(answers.get("embeddings_url"))
    if not plan.runs_here(answers, "proxy"):
        urls.append(answers.get("proxy_url"))
    elif answers.get("provider_kind") == "ollama":
        urls.append(answers.get("provider_base_url"))
    if plan.mode(answers, "voice") == plan.EXISTING:
        urls.append(answers.get("voice_url"))
    out = [urllib.parse.urlsplit(str(u)).hostname for u in urls if u]
    if not plan.runs_here(answers, "postgres") and answers.get("postgres_host"):
        out.append(str(answers["postgres_host"]).strip())
    return [h for h in out if h]


def links(answers: dict, host: Host) -> dict[str, str]:
    out = {}
    pieces = plan.installed(answers)
    if "console" in pieces:
        out["console"] = f"http://{host.address}:{CONSOLE_PORT}"
    if "terminal" in pieces:
        out["terminal"] = f"http://{host.address}:{TERMINAL_PORT}"
    if plan.runs_here(answers, "proxy"):
        out["proxy admin"] = f"http://{host.address}:{proxy_adapter.HOST_PORT}/admin"
    return out


#: Each secret the operator types, and the .env name it lives under. A
#: secret answer is never written to answers.json: the live .env holds it,
#: so a value rotated there since (on the console, or by hand) is the one a
#: rerun keeps unless the operator types a new one this run.
SECRET_ANSWERS = {
    "admin_password": "HIVE_SEED_PASSWORD",
    "postgres_password": "POSTGRES_PASSWORD",
    "proxy_key": "MIND_PROXY_KEY",
    "provider_api_key": "PROVIDER_API_KEY",
    "telegram_token": "TELEGRAM_BOT_TOKEN",
    "discord_token": "DISCORD_BOT_TOKEN",
}


def env_values(home: Home, answers: dict, generated: dict[str, str], current: dict[str, str],
               typed: dict[str, str] | None = None,
               extra: dict[str, str] | None = None) -> dict[str, str]:
    """Everything `.env` holds: generated secrets, what the operator gave,
    and values made by a later step (a proxy key, a tools token).

    `typed` is the secrets typed on the page this run; a blank one keeps the
    live value."""
    values = {**current, **generated}
    typed = typed or {}

    def given(answer_key: str) -> None:
        env_name = SECRET_ANSWERS[answer_key]
        value = str(typed.get(answer_key) or "").strip() or current.get(env_name, "")
        if value:
            values[env_name] = value

    if answers.get("admin_username"):
        values["HIVE_SEED_USERNAME"] = str(answers["admin_username"]).strip().lower()
    given("admin_password")
    if not plan.runs_here(answers, "postgres"):
        given("postgres_password")
    if not plan.runs_here(answers, "proxy"):
        given("proxy_key")
    else:
        given("provider_api_key")
    pieces = plan.installed(answers)
    if "telegram" in pieces:
        given("telegram_token")
    if "discord" in pieces:
        given("discord_token")
    for name in ("MIND_PROXY_KEY", SERVICE_PROXY_KEY):
        if current.get(name) and name not in values:
            values[name] = current[name]
    if plan.runs_here(answers, "proxy"):
        values[proxy_adapter.ALLOW_CREATE] = current.get(proxy_adapter.ALLOW_CREATE, "true")
    values.update({k: v for k, v in (extra or {}).items() if v is not None})
    values["HIVE_DATABASE_URL"] = database_url(answers, values)
    values.setdefault("MIND_PROXY_KEY", "")
    # The services' own proxy key. Until one is minted for them (proxy step),
    # or on an existing proxy where the operator gave one key, they present
    # what they always have: the install's one proxy key.
    if not plan.runs_here(answers, "proxy"):
        # One operator-given key on a proxy the installer does not run: the
        # services cannot be given a separate one, and say so on the page.
        values[SERVICE_PROXY_KEY] = values["MIND_PROXY_KEY"]
    else:
        values.setdefault(SERVICE_PROXY_KEY, values["MIND_PROXY_KEY"])
    mind = answers.get("mind_name")
    if mind and on_one_key(home, answers):
        # The mind's one key is in its key file, never in `.env`: a line an
        # earlier install made is dropped once the file has been made from it.
        if (home.mind_keys(mind) / KEY_FILE).is_file():
            values.pop(mind_key_var(mind), None)
    values.setdefault(EMBEDDING_MODEL_VAR, "")
    values.setdefault(CLASSIFIER_MODEL_VAR, "")
    # What the compose file of a mind the console creates is written with:
    # where the install is on this host, and where its dsh tree is.
    values["HOST_PROJECT_DIR"] = str(home.root)
    values["HOST_DSH_DIR"] = str(home.dsh)
    # Where each mind's key folder is on this host, for the compose file of a
    # mind the console makes: outside the checkout, one folder per mind.
    values["HOST_KEY_DIR"] = str(home.keys)
    # The code a mind without the operator role sees: the installer's own clean
    # clone, never the install folder that holds this file (requirement 33).
    values["HOST_CODE_DIR"] = str(home.repo("hive-mind"))
    return values


@dataclass
class Rendered:
    compose: dict
    mounts: list[Path] = field(default_factory=list)
    #: Empty folders inside a read-only mount, for a nested mount to land on.
    mountpoints: list[Path] = field(default_factory=list)
    #: Single files bind-mounted (the .env the console's credentials tab
    #: rewrites): written by the config step itself, never created as folders.
    files: list[Path] = field(default_factory=list)
    #: Host paths outside the install folder, mounted and never created: the
    #: Docker socket.
    host_paths: list[Path] = field(default_factory=list)

    def text(self) -> str:
        return json.dumps(self.compose, indent=2, sort_keys=False) + "\n"


def render(home: Home, answers: dict, host: Host) -> Rendered:
    pieces = plan.installed(answers)
    services: dict[str, dict] = {}
    mounts: list[Path] = []
    mountpoints: list[Path] = []
    repo = home.repo
    hive_data = str(repo("hive-data"))
    dsn = env_ref("HIVE_DATABASE_URL")
    names = reserved_service_names(answers)
    mind = answers.get("mind_name") or "mind"
    web = host.proxy_env([*names, *given_hosts(answers)])
    tz = mind_image.tz(host)
    pg_here = plan.runs_here(answers, "postgres")
    voice = voice_url(answers)

    files: list[Path] = []
    host_paths: list[Path] = []

    def bind(source: Path, target: str, mode: str = "rw", kind: list | None = None) -> dict:
        (mounts if kind is None else kind).append(source)
        return {"type": "bind", "source": str(source), "target": target,
                "read_only": mode == "ro"}

    def base(name: str, *, build: dict | None = None, image: str | None = None,
             env: dict | None = None, waits_on_db: bool = False, needs: tuple = ()) -> dict:
        svc: dict = {"container_name": name, "init": True, "restart": "unless-stopped",
                     "networks": [NETWORK],
                     "logging": {"driver": "json-file",
                                 "options": {"max-size": "20m", "max-file": "5"}}}
        if build is not None:
            build = dict(build)
            args = {**web, **build.pop("args", {})}
            if args:
                build["args"] = args
            svc["build"] = build
        if image:
            svc["image"] = image
        svc["environment"] = {**tz, **web, **(env or {})}
        deps = {}
        if waits_on_db and pg_here:
            deps[POSTGRES] = {"condition": "service_healthy"}
        for dep in needs:
            deps[dep] = {"condition": "service_started"}
        if deps:
            svc["depends_on"] = deps
        services[name] = svc
        return svc

    if pg_here:
        svc = base(POSTGRES, image=POSTGRES_IMAGE, env={
            "POSTGRES_DB": "hive", "POSTGRES_USER": "hive",
            "POSTGRES_PASSWORD": env_ref("HIVE_PG_PASSWORD"),
            "POSTGRES_INITDB_ARGS": "--data-checksums",
        })
        svc.pop("init")
        svc["volumes"] = [{"type": "volume", "source": PG_VOLUME,
                           "target": "/var/lib/postgresql/data"}]
        svc["healthcheck"] = {
            "test": ["CMD-SHELL", "PGPASSWORD=\"$$POSTGRES_PASSWORD\" psql -h \"$$(hostname -i)\" "
                     "-U hive -d hive -c 'select 1' > /dev/null 2>&1"],
            "interval": "10s", "timeout": "5s", "retries": 12, "start_period": "30s"}

    ns = str(repo("hive-mind") / "nervous-system")
    svc = base(COMMS, image="hive/comms:local", waits_on_db=True, build={
        "context": ns, "dockerfile": "comms/Dockerfile",
        "additional_contexts": {"hive_data": hive_data}}, env={
        "COMMS_PORT": "8424", "COMMS_PROJECT_DIR": "/app", "HIVE_DATABASE_URL": dsn,
        "SMS_INBOUND_HMAC_SECRET": env_ref("SMS_INBOUND_HMAC_SECRET"),
        "LUCENT_URL": LUCENT_URL, "LUCENT_URL_HIVE": LUCENT_URL,
        "LUCENT_BEARER_TOKEN": env_ref(token_var("LUCENT", COMMS)),
        "COMMS_PRIMARY_USER": env_ref("HIVE_SEED_USERNAME"),
    })
    svc["ports"] = [f"127.0.0.1:{COMMS_HOST_PORT}:8424"]
    svc["volumes"] = [bind(home.data / "comms", "/data")]

    # The one proxy key: lucent embeds (and its pruner classifies) through
    # the proxy, with the key the mind, the hooks and the console carry.
    lucent_env = {
        "LUCENT_API_PORT": "8424", "LUCENT_URL_SELF": "http://127.0.0.1:8424",
        "HIVE_DATABASE_URL": dsn, "INFERENCE_PROXY_URL": proxy_url(answers),
        "INFERENCE_PROXY_KEY": env_ref(SERVICE_PROXY_KEY),
        "LUCENT_EMBEDDING_MODEL": env_ref(EMBEDDING_MODEL_VAR),
        "LUCENT_CLASSIFIER_MODEL": env_ref(CLASSIFIER_MODEL_VAR),
        "LUCENT_PRIMARY_USER": env_ref("HIVE_SEED_USERNAME"),
        "PRUNE_LOG_PATH": "/data/prune.log", "PRUNE_TIMEZONE": host.tz,
    }
    svc = base(LUCENT, image="hive/lucent:local", waits_on_db=True, build={
        "context": ns, "additional_contexts": {"hive_data": hive_data}}, env=lucent_env)
    svc["ports"] = [f"127.0.0.1:{LUCENT_HOST_PORT}:8424"]
    svc["volumes"] = [bind(home.data / "lucent", "/data")]

    if plan.runs_here(answers, "embeddings"):
        # Held in memory for good: lucent's embed call (through the proxy)
        # has a 30-second deadline, and reloading an 8B model on a CPU after Ollama's idle
        # unload takes longer than that.
        svc = base(OLLAMA, image=OLLAMA_IMAGE, env={"OLLAMA_KEEP_ALIVE": "-1"})
        svc["volumes"] = [{"type": "volume", "source": "hive_ollama", "target": "/root/.ollama"}]

    if plan.runs_here(answers, "proxy"):
        svc = base(proxy_adapter.SERVICE, image="hive/inference-proxy:local", waits_on_db=True,
                   build={"context": str(repo("inference-proxy"))},
                   env=proxy_adapter.environment(env_ref, dsn_ref=dsn))
        svc["healthcheck"] = {
            "test": ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen("
                     f"'http://127.0.0.1:{proxy_adapter.PORT}/health', timeout=3)"],
            "interval": "15s", "timeout": "5s", "retries": 8, "start_period": "20s"}
        # Published so the proxy's own admin pages are reachable: the place a
        # provider key or a model is changed, and the page the final links
        # name.
        svc["ports"] = [f"0.0.0.0:{proxy_adapter.HOST_PORT}:{proxy_adapter.PORT}"]

    link = links(answers, host)
    site_links = site.links(link.get("console", ""), link.get("terminal", ""))
    # The hive site as a person's browser reaches it: what the tools put in an
    # approval notice, and what the terminal links to. Empty without a site
    # here, which the tools say at start.
    tools_links = {site.PUBLIC_URL: link.get("console", "")}
    if "console" in pieces:
        env = {"HIVE_HOST": "0.0.0.0", "HIVE_PORT": str(CONSOLE_PORT), "HIVE_LOG_FORMAT": "json",
               "HIVE_DATABASE_URL": dsn, "HIVE_SECRET_KEY": env_ref("HIVE_SECRET_KEY"),
               "COMMS_URL": COMMS_URL, "GATEWAY_API_URL": COMMS_URL,
               "LUCENT_API_URL": LUCENT_URL,
               "LUCENT_BEARER_TOKEN": env_ref(token_var("LUCENT", CONSOLE)),
               # What issues a new mind its memory-store credential: Add a
               # Mind mints one per service, and without this the memory
               # store's is refused and the mind is not made. The gateway's
               # is above; the proxy's is read from the .env it has mounted.
               # The console's model address is the proxy too, with the one
               # key: OLLAMA_BASE_URL / OLLAMA_URL are where it points a mind
               # it scaffolds for local models.
               "INFERENCE_PROXY_URL": proxy_url(answers),
               "INFERENCE_PROXY_KEY": env_ref(SERVICE_PROXY_KEY),
               "OLLAMA_BASE_URL": proxy_url(answers), "OLLAMA_URL": proxy_url(answers),
               "HOST_UID": str(host.uid), "HOST_GID": str(host.gid),
               "HIVE_KEY_ROOT": CONSOLE_KEY_ROOT,
               "HIVE_MIND_UID": str(host.uid), "HIVE_MIND_GID": str(host.gid),
               # Where the hive's compose project is, for the console's
               # restart and mount controls; unset it names Daniel's checkout.
               "HIVE_MIND_PROJECT_PATH": str(home.root),
               **site_links, **site.env_files_settings(),
               # Add a Mind: where a new mind's keys, its line in the stack
               # and its image come from on this install. The web proxy goes
               # to its image build, which installs packages.
               **site.new_mind_settings(
                   proxy_url=proxy_url(answers),
                   # By reference: a web proxy's address can carry a
                   # password, and a mind's compose fragment is a file
                   # anyone on the host can read. The values are in .env.
                   build_args={k: "$${%s:-}" % _build_var(k) for k in web},
                   # A mind's name is its service name, its address on the
                   # network, and `hive-mind-<name>` its container: none of
                   # them may be one this file already uses.
                   reserved=sorted({*names, *(n[len("hive-mind-"):] for n in names
                                              if n.startswith("hive-mind-"))}))}
        if voice:
            env["KOKORO_VOICE_URL"] = voice
        if "tools" in pieces:
            env.update({"HIVE_TOOLS_URL": tools.URL})
        # The Hive Tools card reports what is really there: the module, read
        # only, where the console looks for a checkout.
        env["HIVE_TOOLS_DIR"] = str(repo("hive-tools"))
        svc = base(CONSOLE, image=CONSOLE_IMAGE, waits_on_db=True, needs=(COMMS,), build={
            "context": str(repo("hive")), "additional_contexts": {"hive_data": hive_data}}, env=env)
        svc["ports"] = [f"0.0.0.0:{CONSOLE_PORT}:{CONSOLE_PORT}"]
        svc["volumes"] = [bind(home.data / "console", "/data"),
                          bind(home.minds, "/minds_hive_mind", "ro"),
                          # The same folder, writable: where Add a Mind
                          # writes a new mind and the list that includes it.
                          bind(home.minds, site.MINDS_WRITE_MOUNT),
                          # Every mind's key folder, writable here and only
                          # here: the console puts a pasted or replaced key in
                          # its mind's folder, atomically.
                          bind(home.keys, CONSOLE_KEY_ROOT),
                          bind(repo("hive-tools"), "/hive_tools_repo", "ro"),
                          bind(home.env_file, site.ENV_FILE_MOUNT, kind=files)]
        # Root-only, opt-in host setup: the console can issue/revoke SSH
        # keys only if an administrator installed this separate key store.
        if (OPERATOR_HOST_DIR / "known_hosts").is_file():
            svc["environment"].update({
                "HIVE_OPERATOR_HOST_ROOT": OPERATOR_CONSOLE_DIR,
                "HIVE_OPERATOR_HOST_SOURCE": str(OPERATOR_HOST_DIR),
            })
            svc["volumes"].append(bind(OPERATOR_HOST_DIR, OPERATOR_CONSOLE_DIR))

    if "terminal" in pieces:
        env = {"TERMINAL_HOST": "0.0.0.0", "HIVE_DATABASE_URL": dsn,
               "HIVE_SECRET_KEY": env_ref("HIVE_SECRET_KEY"), "GATEWAY_API_URL": COMMS_URL,
               **site_links}
        if voice:
            env["VOICE_API_URL"] = voice
        svc = base(TERMINAL, image="hive/terminal:local", waits_on_db=True, needs=(COMMS,), build={
            "context": str(repo("terminal")),
            "additional_contexts": {"hive_site": str(repo("hive") / "hive_site"),
                                    "hive_data": hive_data}}, env=env)
        svc["ports"] = [f"0.0.0.0:{TERMINAL_PORT}:{TERMINAL_PORT}"]
        # No key folder: the terminal site presents the key that comes with
        # each click and holds none of its own.

    mind_build = {"context": str(repo("hive-mind")),
                  "additional_contexts": {"hive_surfaces": str(repo("hive-surfaces"))},
                  "args": mind_image.build_args(host)}
    if plan.mode(answers, "voice") == plan.HERE:
        svc = base(VOICE, image="hive/voice:local", needs=(COMMS,), build={
            **mind_build, "dockerfile": "Dockerfile.voice.kokoro"}, env={
            "TTS_ENGINE": "kokoro", "WHISPER_MODEL": "small", "COMMS_URL": COMMS_URL})
        svc["working_dir"] = APP
        svc["volumes"] = [bind(repo("hive-mind"), APP, "ro"),
                          {"type": "volume", "source": "hive_voice_cache",
                           "target": "/home/hivemind/.cache"}]
        svc["tmpfs"] = ["/tmp", NO_MODULES, NO_MODULE_HISTORY]
        svc["command"] = ["/opt/venv/bin/python3", "-m", "voice.voice_server"]

    if "tools" in pieces:
        svc = base(tools.SERVICE, image="hive/tools:local", waits_on_db=True, build={
            "context": str(repo("hive-tools")), "additional_contexts": {"hive_data": hive_data},
            "args": tools.build_args(host)}, env={
            # The classifier the hive already checked through the proxy, with
            # the hive's one proxy key, as lucent and the capture hook use.
            **tools.environment(env_ref, dsn_ref=dsn, proxy_url=proxy_url(answers),
                                key_ref=env_ref(SERVICE_PROXY_KEY),
                                model_ref=env_ref(CLASSIFIER_MODEL_VAR)),
            "COMMS_URL": COMMS_URL,
            # Where an approval is decided, and the link in a notice: the hive
            # site's address as a person's browser reaches it.
            **tools_links,
            "LUCENT_URL": LUCENT_URL})
        # The console restarts a mind through the tools service, which runs
        # `docker compose` against this install: the socket, and the install
        # folder at the same path it has on the host so the file's paths hold.
        svc["volumes"] = [bind(home.data / "tools", "/app/data"),
                          bind(Path(tools.DOCKER_SOCKET), tools.DOCKER_SOCKET, kind=host_paths),
                          bind(home.root, str(home.root))]

    one_key = on_one_key(home, answers)
    mind_value = env_ref("MIND_PROXY_KEY")
    mind_dir = home.mind(mind)
    app_mind = f"{APP}/minds/{mind}"
    mountpoints.append(repo("hive-mind") / "minds" / mind)
    # The install's one folder of generated skills (minds/skills_api.py,
    # the set-up-a-workflow skill), over the read-only code at the path every
    # mind looks for it. Writable here: the mind this installer makes is
    # defined in this file, which the console does not rewrite when a role is
    # given, so the console cannot make it writable later the way it does for
    # a mind of its own. The source is the folder the console attaches to the
    # minds it makes, and naming it here is what creates it as the installing
    # user instead of leaving it to Docker, which makes it root's.
    skills_dir = home.root / WORKFLOW_SKILLS
    mountpoints.append(repo("hive-mind") / WORKFLOW_SKILLS)
    mind_env = {
        "MIND_NAME": mind, "MIND_ID": str(answers.get("mind_id") or ""),
        "HIVE_PROJECT_DIR": APP, "CLAUDE_CONFIG_DIR": f"{app_mind}/.claude",
        "CODEX_HOME": f"{app_mind}/.codex", "KEY_RING": f"{app_mind}/data/keyring",
        "PYTHONNOUSERSITE": "1", "PYTHONPATH": f"{APP}/vendor",
        "COMMS_URL": COMMS_URL, "HIVEMIND_BROKER_URL": COMMS_URL,
        "COMMS_BEARER_TOKEN": env_ref(token_var("COMMS", mind)),
        "HIVEMIND_BROKER_TOKEN": env_ref(token_var("COMMS", mind)),
        "LUCENT_URL": LUCENT_URL, "LUCENT_URL_SELF": LUCENT_URL,
        "LUCENT_BEARER_TOKEN": env_ref(token_var("LUCENT", mind)),
        "SPECS_DIR": f"{APP}/specs/data-classes",
        "AUTO_REMEMBER_LOG_DIR": f"{app_mind}/data/auto-remember",
        # The capture hook classifies through the proxy with the mind's key.
        CLASSIFIER_MODEL_VAR: env_ref(CLASSIFIER_MODEL_VAR),
        **dsh.mind_environment(app_mind_dir=app_mind, proxy_url=proxy_url(answers),
                               key_ref=mind_value),
    }
    if one_key:
        # One value, in a file: the mind reads it at each request and sets
        # every name its harnesses and hooks read from it (core/mind_key.py),
        # so no key is named in this file and `.env` holds none.
        for name in ("COMMS_BEARER_TOKEN", "HIVEMIND_BROKER_TOKEN", "LUCENT_BEARER_TOKEN",
                     "DSH_API_KEY", "MIND_PROXY_KEY"):
            mind_env.pop(name, None)
        mind_env["MIND_KEY_FILE"] = f"{KEY_MOUNT}/{KEY_FILE}"
    if "tools" in pieces:
        mind_env.update({"HIVE_TOOLS_URL": tools.URL})
    if "console" in pieces:
        # Where the console is: the roles tool the set-up-a-workflow skill
        # runs reads it, and presents this mind's own key there. The address
        # grants nothing; the console decides by the role the mind holds.
        mind_env["HIVE_SITE_URL"] = f"http://{CONSOLE}:{CONSOLE_PORT}"
    svc = base(mind, image="hive/mind:local", needs=(COMMS, LUCENT), build=mind_build, env=mind_env)
    svc["container_name"] = f"hive-mind-{mind}"
    svc["working_dir"] = APP
    svc["volumes"] = [bind(repo("hive-mind"), APP, "ro"),
                      bind(mind_dir, app_mind),
                      # The file that defines this mind's own mounts: read-only
                      # over its own folder, so the mind cannot remove its own
                      # protection (story 891, Daniel's 7:27 PM rule).
                      bind(mind_dir / "container", f"{app_mind}/container", "ro"),
                      bind(home.dsh, dsh.MOUNT, "ro"),
                      bind(skills_dir, f"{APP}/{WORKFLOW_SKILLS}")]
    if one_key:
        # This mind's key folder, and no other mind's, read-only: replacing the
        # key is a file write by the console and needs no recreate.
        svc["volumes"].append(bind(home.mind_keys(mind), KEY_MOUNT, "ro"))
    svc["tmpfs"] = ["/tmp:exec,mode=1777", NO_MODULES, NO_MODULE_HISTORY]
    svc["security_opt"] = ["no-new-privileges:true"]
    svc["command"] = ["/opt/venv/bin/python3", "-m", "minds.mind_server"]

    for piece, name, module, var in (("telegram", TELEGRAM, "surfaces.telegram", "TELEGRAM_BOT_TOKEN"),
                                     ("discord", DISCORD, "surfaces.discord", "DISCORD_BOT_TOKEN")):
        if piece not in pieces:
            continue
        # The bot serves this one mind and presents that mind's own key: read
        # from the mind's key folder, mounted read-only into the bot, and from
        # nowhere else. A mind not yet moved to its key folder has the bot
        # present the mind's gateway value, as the mind does.
        env = {"MIND_ID": str(answers.get("mind_id") or ""), "COMMS_URL": COMMS_URL,
               "HIVE_MIND_SERVER_URL": COMMS_URL,
               var: env_ref(var), "PYTHONNOUSERSITE": "1",
               "MIND_BACKEND_URL": f"http://{mind}:8420"}
        if one_key:
            env["MIND_KEY_FILE"] = f"{KEY_MOUNT}/{KEY_FILE}"
        else:
            env["MIND_KEY"] = env_ref(token_var("COMMS", mind))
        if voice:
            env.update({"VOICE_SERVER_URL": voice, "VOICE_SERVER_URL_KOKORO": voice})
        needs = (COMMS, mind) + ((VOICE,) if plan.mode(answers, "voice") == plan.HERE else ())
        svc = base(name, image="hive/mind:local", needs=needs, build=mind_build, env=env)
        svc["working_dir"] = APP
        svc["volumes"] = [bind(repo("hive-mind"), APP, "ro"),
                          bind(mind_dir, app_mind, "ro")]
        if one_key:
            svc["volumes"].append(bind(home.mind_keys(mind), KEY_MOUNT, "ro"))
        svc["tmpfs"] = ["/tmp", NO_MODULES, NO_MODULE_HISTORY]
        svc["security_opt"] = ["no-new-privileges:true"]
        svc["command"] = ["/opt/venv/bin/python3", "-m", module]

    volumes = {}
    for svc in services.values():
        for vol in svc.get("volumes", []):
            if vol.get("type") == "volume":
                volumes[vol["source"]] = {"name": vol["source"]}
    # The minds the console creates are not in this file, which is rewritten
    # on every run: each has a compose file of its own, and the list of them
    # is one file in the minds folder that this one includes.
    doc = {"name": PROJECT,
           "include": [{"path": str(minds_stack(home).relative_to(home.root))}],
           "services": services,
           "networks": {NETWORK: {"external": True, "name": NETWORK}}}
    if volumes:
        doc["volumes"] = volumes
    return Rendered(doc, mounts, mountpoints, files, host_paths)


def reserved_service_names(answers: dict) -> list[str]:
    """Every name this install's own services answer to on its network."""
    return [POSTGRES, COMMS, LUCENT, OLLAMA, proxy_adapter.SERVICE, CONSOLE, TERMINAL, VOICE,
            tools.SERVICE, TELEGRAM, DISCORD, answers.get("mind_name") or "mind"]


def minds_stack(home: Home) -> Path:
    """The list of the minds the console has created (see `render`)."""
    return home.minds / site.MINDS_STACK


def ensure_minds_stack(home: Home) -> bool:
    """Make that list, empty, if this install has none; never rewrite one.

    The stack file includes it, and compose refuses a stack whose include is
    missing — so it exists before the first `docker compose` of a run. What
    the console has added to it since is the console's, and is kept.
    """
    path = minds_stack(home)
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(site.MINDS_STACK_EMPTY)
    return True


def console_made_minds(home: Home) -> list[str]:
    """The minds in that list, by service name: `<name>/container/compose.yaml`.

    Read as the lines the console writes, with no YAML library: the installer
    runs on a host with none. A line it does not recognise names no mind.
    """
    try:
        lines = minds_stack(home).read_text().splitlines()
    except OSError:
        return []
    names = []
    for line in lines:
        entry = line.strip()
        if not entry.startswith("- path:"):
            continue
        parts = entry[len("- path:"):].split(" #", 1)[0].strip().strip("'\"").split("/")
        if len(parts) == 3 and parts[1:] == ["container", "compose.yaml"] and parts[0]:
            names.append(parts[0])
    return names


def console_image_build(home: Home, host: Host) -> list[str]:
    """The console image on its own, for when the console is not installed:
    the first admin is seeded with its code."""
    argv = ["docker", "build", "-q", "-t", CONSOLE_IMAGE,
            "--build-context", f"hive_data={home.repo('hive-data')}"]
    for key, value in host.proxy_env(plan.SERVICE_NAMES).items():
        argv += ["--build-arg", f"{key}={value}"]
    return [*argv, str(home.repo("hive"))]


def prepare_mounts(rendered: Rendered) -> None:
    """Create every bind source and nested mountpoint before compose does.

    A missing source is created by the Docker daemon, as root, and then the
    service — running as the operator's uid — cannot write its own folder.
    """
    for path in [*rendered.mounts, *rendered.mountpoints]:
        path.mkdir(parents=True, exist_ok=True)


#: What a compose command may inherit from the installer's own environment.
#: Compose interpolates `${NAME}` from the shell before `.env`, so a variable
#: the operator happens to have exported — a bot token, a database URL from
#: another project — would silently replace the hive's own value.
COMPOSE_ENV_KEEP = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "XDG_RUNTIME_DIR",
                    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_CERT_PATH",
                    "DOCKER_TLS_VERIFY", "DOCKER_BUILDKIT", "BUILDKIT_PROGRESS")


def compose_env() -> dict[str, str]:
    import os
    return {k: os.environ[k] for k in COMPOSE_ENV_KEEP if k in os.environ}


def compose_cmd(home: Home) -> list[str]:
    return ["docker", "compose", "-p", PROJECT, "-f", str(home.compose_file),
            "--env-file", str(home.env_file), "--project-directory", str(home.root)]
