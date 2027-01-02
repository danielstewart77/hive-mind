"""Per-holder rotation: one value, one holder, one file.

The behaviour these guard is the one whose absence took the hive down for four
hours: a rotation that writes one value into five files, and a mint that lands
while the write it was for does not.
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import credentials_data
import holder_credentials
import mind_key_files
from hive_data import access, broker_ops, core
from hive_site import testing


def _run(coro):
    """On the suite's loop: the proxy's address is read from the store, whose
    pool belongs to that loop and to no other."""
    return testing.run(coro)


def _write_env(path, **kv):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"{k}={v}" for k, v in kv.items()) + "\n")


def _value(path, key):
    return credentials_data._read_env_value(path, key)


@pytest.fixture()
def hive(tmp_path, monkeypatch):
    """The shared `.env` several holders read, plus one holder's own file."""
    shared = tmp_path / "hive_mind.env"
    _write_env(
        shared,
        COMMS_TOKEN_ADA="ada-old",
        COMMS_TOKEN_BILBY_BOT="bilby-bot-old",  # secret-guard: allow — invented fixture
        LUCENT_TOKEN_ADA="ada-lucent-old",  # secret-guard: allow — invented fixture
        # Read off the file at each call, so issuing it restarts nothing.
        PROXY_CREDENTIAL_ADMIN_KEY="proxy-minting-key-for-tests",  # secret-guard: allow — invented fixture
    )
    own = tmp_path / "skippy.env"
    _write_env(own, COMMS_BEARER_TOKEN="skippy-old", OTHER_KEY="untouched")
    env_files = {
        label: tmp_path / f"missing-{label}.env"
        for label in credentials_data.ENV_FILES
    }
    env_files["hive_mind"] = shared
    env_files["skippy"] = own
    monkeypatch.setattr(credentials_data, "ENV_FILES", env_files)
    monkeypatch.setattr(holder_credentials, "ENV_FILES", env_files)
    monkeypatch.setattr(credentials_data, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.delenv("PROXY_CREDENTIAL_ADMIN_KEY", raising=False)
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.invalid:8899")
    return {"shared": shared, "own": own}


HOLDERS = (("ada", "mind"), ("bilby-bot", "service"), ("skippy", "mind"), ("hex", "mind"))
OLD_VALUES = {"ada": "ada-old", "bilby-bot": "bilby-bot-old", "skippy": "skippy-old", "hex": "hex-old-key-0123"}  # secret-guard: allow — invented fixture


async def _seed():
    for holder, role in HOLDERS:
        await core.upsert_credential(
            holder=holder, username="daniel", role=role,
            token_sha=access.digest(OLD_VALUES[holder]), created_at=1.0, revoked_at=None)


async def _held_by(value):
    """Which holder the one record says holds this value."""
    return await broker_ops.holder_of_digest(access.digest(value))


async def _record():
    return {row["holder"]: row for row in await holder_credentials._record_rows()}


@pytest.fixture()
def service(hive):
    """The one record of keys, in the scratch database, holding the four
    holders the env files above are for."""
    _run(_seed())
    return None


# --- where a holder reads ------------------------------------------------


def test_a_holder_in_the_shared_file_is_found_by_its_own_variable(hive):
    found = holder_credentials.locate(
        holder_credentials.SERVICES["comms"], "bilby-bot"
    )

    assert (found.file, found.env_key) == ("hive_mind", "COMMS_TOKEN_BILBY_BOT")


def test_a_holder_with_its_own_file_reads_the_plain_bearer_variable(hive):
    found = holder_credentials.locate(holder_credentials.SERVICES["comms"], "skippy")

    assert (found.file, found.env_key) == ("skippy", "COMMS_BEARER_TOKEN")


def test_a_holder_no_mounted_file_holds_a_value_for_has_nowhere_to_read(hive):
    """Hex is on another machine; this console's own file and the browser
    terminal's are on this one and simply not mounted. One answer for both,
    because to this container they are the same fact."""
    assert holder_credentials.locate(holder_credentials.SERVICES["comms"], "hex") is None


# --- the rows the page is built from ------------------------------------


def test_the_rows_name_the_holders_the_record_of_keys_holds(hive, service):
    _run(core.upsert_credential(
        holder="quokka", username="daniel", role="service",
        token_sha=access.digest("quokka-key-0123"), created_at=1.0, revoked_at=None))

    rows = _run(holder_credentials.holder_rows(holder_credentials.SERVICES["comms"]))

    assert "quokka" in [row["holder"] for row in rows]


def test_a_holder_with_nowhere_to_read_is_offered_no_rotation(hive, service):
    rows = _run(holder_credentials.holder_rows(holder_credentials.SERVICES["comms"]))
    by_holder = {row["holder"]: row for row in rows}

    assert by_holder["hex"]["rotatable"] is False
    assert by_holder["hex"]["unrotatable_reason"]
    assert by_holder["ada"]["rotatable"] is True


def test_a_rows_restart_target_is_the_one_that_reads_its_file(hive, service):
    rows = _run(holder_credentials.holder_rows(holder_credentials.SERVICES["comms"]))
    by_holder = {row["holder"]: row for row in rows}

    assert by_holder["skippy"]["restart_target"] == "skippy.service"
    assert by_holder["ada"]["restart_target"] != by_holder["skippy"]["restart_target"]


# --- rotation ------------------------------------------------------------


def test_rotating_one_holder_leaves_every_other_holders_value_alone(hive, service):
    _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "ada"))

    assert _value(hive["shared"], "COMMS_TOKEN_ADA") != "ada-old"
    assert _value(hive["shared"], "COMMS_TOKEN_BILBY_BOT") == "bilby-bot-old"
    assert _value(hive["shared"], "LUCENT_TOKEN_ADA") == "ada-lucent-old"
    assert _value(hive["own"], "COMMS_BEARER_TOKEN") == "skippy-old"


def test_the_value_minted_is_the_value_written(hive, service):
    """Minting A and writing B passes every other assertion here and leaves
    the holder refused on its next request."""
    _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "ada"))

    written = _value(hive["shared"], "COMMS_TOKEN_ADA")
    assert _run(_held_by(written)) == "ada"
    assert _run(_held_by("ada-old")) is None


def test_a_rotation_keeps_the_role_the_record_reports(hive, service):
    """Re-minting without the role retypes the holder, and comms infers
    `person` for anything it cannot find a mind row for — which is refused
    every machinery route the holder exists to call."""
    _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "bilby-bot"))

    assert _run(_record())["bilby-bot"]["role"] == "service"


def test_a_mint_the_file_will_not_take_puts_the_old_value_back(hive, service, monkeypatch):
    """The lethal order. The mint has already replaced the holder's digest, so
    a failed write leaves it with no working value anywhere — the previous one
    is only recoverable because it was read before the mint."""
    def refuse(path, key, value, label):
        return {"file": label, "path": str(path), "env_key": key,
                "written": False, "reason": "read-only mount"}

    monkeypatch.setattr(credentials_data, "_write_location", refuse)

    with pytest.raises(holder_credentials.Stranded) as raised:
        _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "ada"))

    assert raised.value.restored is True
    assert _run(_held_by("ada-old")) == "ada"


def test_a_write_that_does_not_read_back_is_treated_as_a_failed_write(
    hive, service, monkeypatch
):
    """A folded line, a duplicate key lower down, a filesystem that reported a
    write it dropped: the file is what the holder presents, so the file is
    what is believed."""
    def claim_success(path, key, value, label):
        return {"file": label, "path": str(path), "env_key": key,
                "written": True, "reason": None}

    monkeypatch.setattr(credentials_data, "_write_location", claim_success)

    with pytest.raises(holder_credentials.Stranded):
        _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "ada"))

    assert _value(hive["shared"], "COMMS_TOKEN_ADA") == "ada-old"


def test_a_holder_with_nowhere_to_read_is_never_minted(hive, service):
    """Minting with nowhere to put the value is how a holder is killed: the
    service stops accepting what that box still presents."""
    with pytest.raises(holder_credentials.MintRefused):
        _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "hex"))

    assert _run(_held_by(OLD_VALUES["hex"])) == "hex"


# --- a new mind ----------------------------------------------------------


PASTED = "pasted-mind-key-0123456789"  # secret-guard: allow - invented fixture


def test_a_new_minds_pasted_key_is_recorded_once_as_that_mind(hive, service):
    """The person's value, byte for byte, typed as a mind. One row is what the
    gateway, the memory store and the tools all read."""
    minted, failed = _run(
        holder_credentials.provision_mind("quokka", "uuid-1234", "daniel", proxy_key=PASTED)
    )

    row = _run(_record())["quokka"]
    assert failed is None
    assert _run(_held_by(PASTED)) == "quokka"
    assert (row["role"], row["username"], row["live"]) == ("mind", "daniel", True)
    assert [entry["service"] for entry in minted if entry["service"] != "proxy"] == ["comms"]


def test_a_new_mind_with_no_pasted_key_is_refused_and_nothing_is_recorded(hive, service):
    with pytest.raises(holder_credentials.MintRefused, match="Paste the mind's key"):
        _run(holder_credentials.provision_mind("quokka", "uuid-1234", "daniel", proxy_key=None))

    assert "quokka" not in _run(_record())
    assert not mind_key_files.exists("quokka")


def test_a_new_minds_key_is_in_its_own_key_file_and_the_shared_env_file_holds_no_mind_key(hive, service):
    before = hive["shared"].read_text()

    _run(holder_credentials.provision_mind("quokka", "uuid-1234", "daniel", proxy_key=PASTED))

    assert mind_key_files.read("quokka") == PASTED
    # Nothing of the new mind's key, or of any key variable for it, went into
    # the install's .env: it is byte for byte what it was.
    assert hive["shared"].read_text() == before
    assert PASTED not in hive["shared"].read_text()
    assert _value(hive["shared"], "COMMS_TOKEN_ADA") == "ada-old"


def test_a_key_held_by_a_remote_mind_is_reused_for_inference_only(hive, service):
    value = OLD_VALUES["hex"]
    _, error = _run(holder_credentials.provision_mind(
        "quokka", "uuid-1234", "daniel", proxy_key=value))

    identity = mind_key_files.read("quokka")
    assert error is None
    assert mind_key_files.read("quokka", inference=True) == value
    assert identity and identity != value
    assert _run(_held_by(value)) == "hex"
    assert _run(_held_by(identity)) == "quokka"


def test_pasting_a_key_another_mind_holds_in_the_env_file_is_refused_whatever_variable_holds_it(hive):
    hive["shared"].write_text(hive["shared"].read_text() + f"PROXY_TOKEN_ADA={PASTED}\n")

    with pytest.raises(holder_credentials.KeyHeldByAnother):
        _run(holder_credentials.validate_mind_proxy_key(PASTED, for_mind="quokka"))
    with pytest.raises(holder_credentials.KeyHeldByAnother):
        _run(holder_credentials.accept_mind_provider_token(PASTED, for_mind="quokka"))


@pytest.mark.parametrize("first", ["quokka", "wombat"])
def test_concurrent_creations_share_inference_without_sharing_identity(hive, service, first):
    minds = {"quokka": ("quokka", "uuid-1"), "wombat": ("wombat", "uuid-2")}
    order = [first] + [n for n in minds if n != first]

    async def both():
        return await asyncio.gather(
            *[holder_credentials.provision_mind(
                minds[n][0], minds[n][1], "daniel", proxy_key=PASTED) for n in order],
            return_exceptions=True)

    results = _run(both())

    second = order[1]
    assert all(isinstance(r, tuple) and r[1] is None for r in results), results
    assert mind_key_files.read(first) == PASTED
    identity = mind_key_files.read(second)
    assert identity and identity != PASTED
    assert mind_key_files.read(second, inference=True) == PASTED
    assert _run(_held_by(PASTED)) == first
    assert _run(_held_by(identity)) == second


def test_a_blank_or_tiny_key_is_refused_with_the_paste_the_minds_key_sentence(hive):
    for bad in (None, "", "   ", "abc"):
        with pytest.raises(holder_credentials.MintRefused, match="Paste the mind's key"):
            _run(holder_credentials.accept_mind_provider_token(bad, for_mind="quokka"))


def test_adding_a_variable_never_lands_on_the_last_line(hive):
    """A `.env` whose final line has no newline would otherwise take the new
    key onto the end of it, destroying whichever variable was last. Still how
    a person's key line (requirement 19) is added to the shared file."""
    hive["shared"].write_text("COMMS_TOKEN_ADA=ada-old\nLAST_ONE=matters")  # secret-guard: allow — invented fixture

    holder_credentials._ensure_key(hive["shared"], "USER_KEY_DAN")

    assert _value(hive["shared"], "LAST_ONE") == "matters"
    assert _value(hive["shared"], "USER_KEY_DAN") == ""


# --- what a rotation must not be confused with ---------------------------


def test_two_rotations_of_one_holder_do_not_interleave(hive, service):
    """A reentrant thread lock is no lock here: every request runs on one
    event-loop thread, so the second coroutine takes it during the first
    one's await and the file and the service's table end up disagreeing —
    both reporting success."""
    order: list[str] = []
    real_put = holder_credentials._put

    async def watched(*args, **kwargs):
        order.append("mint")
        await asyncio.sleep(0)
        return await real_put(*args, **kwargs)

    holder_credentials._put = watched
    try:
        real_write = credentials_data._write_location

        def watched_write(*args, **kwargs):
            order.append("write")
            return real_write(*args, **kwargs)

        original = credentials_data._write_location
        credentials_data._write_location = watched_write
        try:
            async def both():
                await asyncio.gather(
                    holder_credentials.mint(
                        holder_credentials.SERVICES["comms"], "ada", "daniel", role="mind"
                    ),
                    holder_credentials.mint(
                        holder_credentials.SERVICES["comms"], "bob", "daniel", role="mind",
                        location=holder_credentials.Location(
                            "hive_mind", "COMMS_TOKEN_BILBY_BOT"
                        ),
                    ),
                )

            _run(both())
        finally:
            credentials_data._write_location = original
    finally:
        holder_credentials._put = real_put

    assert order == ["mint", "write", "mint", "write"]


def test_an_unreadable_shared_file_is_not_reported_as_nowhere_to_read(hive, service):
    """Fourteen holders read that one file. Reported as "nowhere", every one
    of them loses its rotate control and is offered revocation in the same
    cell — so an operator who came to rotate a mind revokes it instead."""
    hive["shared"].write_bytes(b"COMMS_TOKEN_ADA=caf\xe9\n")

    rows = _run(holder_credentials.holder_rows(holder_credentials.SERVICES["comms"]))
    ada = next(row for row in rows if row["holder"] == "ada")

    assert "could not be read" in ada["unrotatable_reason"]
    assert _run(
        holder_credentials.check(holder_credentials.SERVICES["comms"], "ada")
    )["status"] == "unreadable"


def test_a_holder_named_in_two_files_is_refused_rather_than_guessed(hive, service):
    """Nothing says the holder reads the file declared first, and writing the
    wrong one reports a working row with a restart target pointed at the
    wrong machine."""
    _write_env(hive["own"], COMMS_TOKEN_ADA="a-stray-copy")  # secret-guard: allow — invented fixture

    rows = _run(holder_credentials.holder_rows(holder_credentials.SERVICES["comms"]))
    ada = next(row for row in rows if row["holder"] == "ada")

    assert ada["rotatable"] is False
    assert "each name" in ada["unrotatable_reason"]


def test_a_holder_with_its_own_file_is_read_from_that_file(hive, service):
    """The stray copy must not move a holder that has a file of its own."""
    _write_env(
        hive["shared"], COMMS_TOKEN_SKIPPY="a-stray-copy", COMMS_TOKEN_ADA="ada-old"  # secret-guard: allow — invented fixture
    )

    found = holder_credentials.locate(holder_credentials.SERVICES["comms"], "skippy")

    assert (found.file, found.env_key) == ("skippy", "COMMS_BEARER_TOKEN")


def test_a_quoted_previous_value_is_reinstated_as_the_holder_presents_it(
    hive, service, monkeypatch
):
    """Quoting is legal in a `.env`. Re-minting the raw text hands the holder
    a value it will never present, under a message saying it was recovered."""
    hive["shared"].write_text('COMMS_TOKEN_ADA="ada-old"\n')

    def refuse(path, key, value, label):
        return {"file": label, "path": str(path), "env_key": key,
                "written": False, "reason": "read-only mount"}

    monkeypatch.setattr(credentials_data, "_write_location", refuse)

    with pytest.raises(holder_credentials.Stranded):
        _run(holder_credentials.rotate(holder_credentials.SERVICES["comms"], "ada"))

    assert _run(_held_by("ada-old")) == "ada"


def test_a_name_another_holder_already_has_is_named_as_taken(hive, service):
    """`scheduler` and `spark-to-bloom` hold credentials and are nobody's
    mind. Minting over one replaces a running app's value and retypes it."""
    taken = _run(holder_credentials.name_held_by_something_else("bilby-bot"))
    free = _run(holder_credentials.name_held_by_something_else("quokka"))

    assert taken == holder_credentials.SERVICES["comms"].label
    assert free is None


def test_unprovisioning_a_mind_frees_its_key_for_another(hive, service):
    _run(holder_credentials.provision_mind("quokka", "uuid-1234", "daniel", proxy_key=PASTED))

    assert _run(holder_credentials.unprovision_mind("quokka")) == []

    assert _run(_held_by(PASTED)) is None
    assert "quokka" not in _run(_record())


def test_forgetting_a_mind_takes_its_key_file_and_folder_away(hive, service):
    _run(holder_credentials.provision_mind("quokka", "uuid-1234", "daniel", proxy_key=PASTED))
    assert mind_key_files.exists("quokka")

    failures = _run(holder_credentials.unprovision_mind("quokka"))

    assert not mind_key_files.exists("quokka")
    assert not mind_key_files.folder("quokka").exists()
    assert not [f for f in failures if "key file" in f]


def test_the_per_holder_probe_says_it_could_not_tell_when_the_record_is_unreadable(
        hive, monkeypatch):
    """The probe a mind's own row asks reads the hive's record of providers
    first. A record that cannot be read is not a crash of the page's row and
    never a refusal: the probe says it could not tell, as every probe does
    behind an outage."""
    import provider_data

    one = holder_credentials.one_key_variable("ada")
    hive["shared"].write_text(
        hive["shared"].read_text() + f"{one}=ada-proxy-key\n"
    )  # secret-guard: allow — invented fixture

    async def unreadable(name):
        raise RuntimeError("the store is down")
    monkeypatch.setattr(provider_data, "connection_for_mind", unreadable)

    answer = _run(holder_credentials.check(
        holder_credentials.SERVICES["proxy"], "ada"))

    assert answer["status"] == "undetermined"
    assert "could not be read" in answer["detail"]


def test_a_key_pasted_when_the_hive_records_no_proxy_is_refused_in_words(
        hive, monkeypatch):
    """The probe that verifies a pasted key dials the hive's own recorded
    proxy. When the record holds none, the paste is refused in plain words —
    never a crash on the page, and never a key sent anywhere."""
    import provider_data

    async def gone(provider_id):
        raise ValueError("Provider does not exist")
    monkeypatch.setattr(provider_data, "get_connection", gone)

    with pytest.raises(holder_credentials.MintRefused) as caught:
        _run(holder_credentials.validate_mind_proxy_key(
            "a-valid-looking-mind-key", for_mind="ada"))

    assert "records no inference proxy" in str(caught.value)
