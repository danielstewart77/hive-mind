"""P1/P2: physical rename and recovery preserve opaque Mind state."""

import os
from pathlib import Path
import pytest
import json
import subprocess
import yaml


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'hive'
    folder = root / 'minds' / 'original'
    (folder / 'container').mkdir(parents=True)
    (folder / 'data').mkdir()
    (folder / 'data' / 'conversation.json').write_bytes(b'original is user-authored content\x00')
    runtime = {'name': 'original', 'mind_id': 'uuid-kept', 'gateway_url': 'http://original:8420',
               'default_model': 'model-kept', 'rotation_threshold_percent': 82, 'runtime_config_dir': '/usr/src/app/minds/original/.dsh'}
    (folder / 'runtime.yaml').write_text(yaml.safe_dump(runtime))
    compose = {'services': {'original': {'image': 'hive/mind:original', 'container_name': 'hive-mind-original',
        'environment': ['MIND_NAME=original', 'DSH_HOME=/usr/src/app/minds/original/.dsh', 'MIND_PROXY_KEY=${PROXY_TOKEN_ORIGINAL}'],
        'volumes': ['${HOST_PROJECT_DIR}/minds/original:/usr/src/app/minds/original'], 'networks': ['hivemind']}}}
    (folder / 'container' / 'compose.yaml').write_text(yaml.safe_dump(compose))
    (root / 'docker-compose.yml').write_text('include:\n  - minds/original/container/compose.yaml\nservices: {}\nnetworks:\n  hivemind:\n    external: true\n')
    (root / '.env').write_text('HOST_PROJECT_DIR=' + str(root) + '\nPROXY_TOKEN_ORIGINAL=unchanged-key\nUNRELATED=keep\n')
    # Files a mind reads or runs that name its folder as real ones do: a string that ends at the
    # name, in a harness folder and in the hooks and skill folders beside them.
    (folder / '.codex').mkdir()
    (folder / '.codex' / 'config.toml').write_text('cwd = "/usr/src/app/minds/original"\n')
    (folder / 'container' / 'compose.yaml.before-x').write_text('/usr/src/app/minds/original\n')
    (folder / 'hooks').mkdir()
    (folder / 'hooks' / 'rotation_fire.sh').write_text('ROOT=/usr/src/app/minds/original\nsource $ROOT/hooks/x\n')
    (folder / 'reference' / 'skills').mkdir(parents=True)
    (folder / 'reference' / 'skills' / 'SKILL.md').write_text('run /usr/src/app/minds/original/data/x\n')
    return root


def test_physical_rename_preserves_conversation_settings_and_internal_paths(project):
    from tools import mind_rename
    operation = mind_rename.reserve(project, 'op-a', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    folder = project / 'minds' / 'renamed'
    assert not (project / 'minds' / 'original').exists()
    assert (folder / 'data' / 'conversation.json').read_bytes() == b'original is user-authored content\x00'
    runtime = yaml.safe_load((folder / 'runtime.yaml').read_text())
    assert runtime == {'name': 'renamed', 'mind_id': 'uuid-kept', 'gateway_url': 'http://renamed:8420',
        'default_model': 'model-kept', 'rotation_threshold_percent': 82, 'runtime_config_dir': '/usr/src/app/minds/renamed/.dsh'}
    compose = yaml.safe_load((folder / 'container' / 'compose.yaml').read_text())
    service = compose['services']['renamed']
    assert service['container_name'] == 'hive-mind-renamed'
    assert service['volumes'] == ['${HOST_PROJECT_DIR}/minds/renamed:/usr/src/app/minds/renamed']
    assert 'DSH_HOME=/usr/src/app/minds/renamed/.dsh' in service['environment']
    assert 'original' not in (folder / 'container' / 'compose.yaml').read_text().replace('hive/mind:original', '')
    assert 'MIND_PROXY_KEY=${PROXY_TOKEN_RENAMED}' in service['environment']
    assert 'PROXY_TOKEN_RENAMED=unchanged-key' in (project / '.env').read_text()
    assert (folder / '.codex' / 'config.toml').read_text() == 'cwd = "/usr/src/app/minds/renamed"\n'
    assert (folder / 'hooks' / 'rotation_fire.sh').read_text() == 'ROOT=/usr/src/app/minds/renamed\nsource $ROOT/hooks/x\n'
    assert (folder / 'reference' / 'skills' / 'SKILL.md').read_text() == 'run /usr/src/app/minds/renamed/data/x\n'
    # The suite blocks engine mutations. This CLI call only parses this
    # disposable configuration, and the test container has no Docker socket.
    process = subprocess.Popen(['docker', 'compose', '-f', str(project / 'docker-compose.yml'), 'config', '--format', 'json'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    output, errors = process.communicate(timeout=20)
    assert process.returncode == 0, errors
    consumed = json.loads(output)['services']['renamed']
    assert consumed['environment']['MIND_PROXY_KEY'] == 'unchanged-key'
    assert {volume['target'] for volume in consumed['volumes']} == {'/usr/src/app/minds/renamed'}
    # Another service's edit while the operation is pending must survive undo.
    with (project / '.env').open('a') as stream:
        stream.write('ADDED_LATER=keep-too\n')
    mind_rename.rollback_files(project, operation)
    assert (project / 'minds' / 'original' / 'data' / 'conversation.json').read_bytes() == b'original is user-authored content\x00'
    assert not folder.exists()
    assert 'PROXY_TOKEN_ORIGINAL=unchanged-key' in (project / '.env').read_text()
    assert 'ADDED_LATER=keep-too' in (project / '.env').read_text()


def test_destination_collision_changes_nothing(project):
    from tools import mind_rename
    (project / 'minds' / 'renamed').mkdir()
    before = (project / '.env').read_bytes()
    with pytest.raises(ValueError, match='exists'):
        mind_rename.reserve(project, 'op-a', 'uuid-kept', 'original', 'renamed', 'hive-site')
    assert (project / '.env').read_bytes() == before
    assert yaml.safe_load((project / 'minds' / 'original' / 'runtime.yaml').read_text())['name'] == 'original'


def test_failed_container_start_restores_files_and_restarts_exact_original(project, monkeypatch):
    from tools import mind_rename
    operation = mind_rename.reserve(project, 'op-a', 'uuid-kept', 'original', 'renamed', 'hive-site')
    operation['stage'] = 'authorized'
    mind_rename.save(project, operation)
    engine = {'original_running': True}
    before_runtime = (project / 'minds/original/runtime.yaml').read_bytes()
    def docker_boundary(command, **kwargs):
        rc, stdout = 0, ''
        if command[1] == 'ps':
            stdout = 'hive-mind-original\n'
        elif command[1:3] == ['inspect', 'hive-mind-original']:
            stdout = json.dumps([{'Config': {'Labels': {'com.docker.compose.service': 'original'}}, 'Image': 'sha256:exact-original', 'State': {'Running': engine['original_running']}}])
        elif command[1] == 'stop':
            engine['original_running'] = False
        elif 'up' in command:
            rc = 1  # external Docker cannot start the new container
        elif command[1:3] == ['inspect', 'hive-mind-renamed']:
            rc = 1  # no new container exists
        elif command[1] == 'start':
            engine['original_running'] = True
        return subprocess.CompletedProcess(command, rc, stdout, '')
    monkeypatch.setattr(subprocess, 'run', docker_boundary)
    with pytest.raises(ValueError, match='container operation failed'):
        mind_rename.transition(project, operation)
    assert engine['original_running']
    assert (project / 'minds/original/runtime.yaml').read_bytes() == before_runtime
    assert not (project / 'minds/renamed').exists()
    assert mind_rename.load(project, 'op-a')['stage'] == 'rolled_back'


def test_rename_is_held_for_approval_then_runs_as_the_same_call_and_requires_idle_gate(project, monkeypatch, db_conn):
    """P2: the held call cannot bypass approval or the safe-turn boundary.
    The authorize call stays open until a person approves it; the same call
    then runs and moves the rename to `authorized`, and the idle gate still
    refuses a continue."""
    import asyncio
    import time
    from tests.scratch import generate_person_key, generate_token, run
    from tools import mind_rename

    monkeypatch.setenv('HIVE_RENAME_PROJECT_DIR', str(project))
    monkeypatch.setenv('HITL_WAIT_SECONDS', '110')

    async def scenario():
        from tests.held import an_app, bearer, the_waiting_request
        from hive_data import core
        # The registry, as the hive keeps it: the Mind being renamed and the
        # Mind whose key asks, one owner — the reservation is the owner's
        # own (review 887, minor: the route holds the caller to the Mind).
        now = time.time()
        await core.upsert_mind(
            mind_id='uuid-original', name='original',
            gateway_url='http://original:8420', model='model-kept',
            harness='claude_cli', registered_at=now, last_seen=now,
            owner='daniel')
        await core.upsert_mind(
            mind_id='uuid-ada', name='ada', gateway_url='http://ada:8420',
            model='model-kept', harness='claude_cli', registered_at=now,
            last_seen=now, owner='daniel')
        _, client = await an_app()
        caller = bearer(await generate_token('ada'))
        approved_by = bearer(await generate_person_key('daniel', admin=True))
        params = {'path': str(project)}
        reserved = await client.post('/docker/mind-renames/reserve', params=params,
            headers=caller, json={'operation_id': 'op-approved', 'mind_id': 'uuid-kept',
                                 'old': 'original', 'new': 'renamed'})
        assert reserved.status_code == 200
        held = asyncio.create_task(client.post(
            '/docker/mind-renames/op-approved/authorize', params=params, headers=caller))
        request_id = await the_waiting_request()
        await asyncio.sleep(0.05)
        assert not held.done()
        assert mind_rename.load(project, 'op-approved')['stage'] == 'reserved'
        decided = await client.post(f'/hitl/{request_id}/respond',
                                    json={'action': 'approve'}, headers=approved_by)
        assert decided.status_code == 200
        released = await asyncio.wait_for(held, 5)
        assert released.status_code == 200
        assert released.json()['stage'] == 'authorized'
        assert mind_rename.load(project, 'op-approved')['stage'] == 'authorized'
        blocked = await client.post('/docker/mind-renames/op-approved/continue',
                                    params=params, headers=caller)
        assert blocked.status_code == 409
        assert mind_rename.load(project, 'op-approved')['stage'] == 'authorized'

    run(scenario())
    assert (project / 'minds/original/data/conversation.json').read_bytes() == b'original is user-authored content\x00'
    assert not (project / 'minds/renamed').exists()


def test_a_person_who_does_not_own_the_mind_cannot_reserve_its_rename(
        project, monkeypatch, db_conn):
    """Review 887, minor: the reserve route held the caller to no Mind at
    all — any valid key reserved any Mind's rename. It holds the caller to
    the Mind's owner now, and an administrator reaches any."""
    import time
    from hive_data import core
    from tests.scratch import generate_person_key, run
    from tests.held import an_app, bearer

    monkeypatch.setenv('HIVE_RENAME_PROJECT_DIR', str(project))

    async def scenario():
        now = time.time()
        await core.upsert_mind(
            mind_id='uuid-original', name='original',
            gateway_url='http://original:8420', model='model-kept',
            harness='claude_cli', registered_at=now, last_seen=now,
            owner='daniel')
        _, client = await an_app()
        params = {'path': str(project)}
        body = {'operation_id': 'op-stranger', 'mind_id': 'uuid-kept',
                'old': 'original', 'new': 'renamed'}

        stranger = bearer(await generate_person_key('sloan'))
        refused = await client.post('/docker/mind-renames/reserve',
                                    params=params, headers=stranger, json=body)
        assert refused.status_code == 403

        # The owner's own key reserves it, and nothing was reserved by the
        # stranger's refusal.
        owner = bearer(await generate_person_key('daniel'))
        reserved = await client.post('/docker/mind-renames/reserve',
                                     params=params, headers=owner,
                                     json={'operation_id': 'op-owner',
                                           'mind_id': 'uuid-kept',
                                           'old': 'original',
                                           'new': 'renamed'})
        assert reserved.status_code == 200

    run(scenario())


def test_a_link_that_leaves_the_folder_is_neither_copied_nor_undone(tmp_path):
    """Review 887, minor: the backup followed a link out of the mind's
    folder and copied what it reached, and the undo unlinked an absent
    path without asking whether it was the mind's own. A link that leads
    out reaches something shared: it is left as it is."""
    from tools import mind_rename

    root = tmp_path / 'hive'
    source = root / 'minds' / 'original'
    (source / '.dsh').mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    shared = outside / 'settings.json'
    shared.write_text('shared, and not the mind\'s')
    (source / '.dsh' / 'hooks.json').symlink_to(shared)

    directory = mind_rename._directory(root, 'op-link')
    directory.mkdir(parents=True, exist_ok=True)
    operation = {'operation_id': 'op-link', 'old': 'original',
                 'new': 'renamed', 'stage': 'reserved'}

    mind_rename._keep_start_files(source, directory, operation)
    # Nothing of the shared file was copied into the rename's folder...
    assert not (directory / 'start-files' / '.dsh' / 'hooks.json').exists()
    assert '.dsh/hooks.json' not in operation['start_files']['present']
    # ...and the link is still the mind's own.
    assert (source / '.dsh' / 'hooks.json').is_symlink()

    # The undo does not touch a path reached through a link out either: an
    # absent path that is now a link leaving the folder stays, and the file
    # it reaches is untouched.
    operation['start_files'] = {'present': [], 'absent': ['.dsh/hooks.json'],
                                'seen': {}}
    mind_rename._put_back_start_files(source, directory, operation)
    assert (source / '.dsh' / 'hooks.json').is_symlink()
    assert shared.read_text() == 'shared, and not the mind\'s'


# --- a failed rename leaves the mind running; the stack validates without the approver file (story 892) ---

def _engine(project, monkeypatch, *, up_fails=False, fail_write=False, start_writes=None):
    """The docker engine, the one place the process stops being ours."""
    from tools import mind_rename
    state = {'original_running': True, 'calls': []}

    def docker_boundary(command, **kwargs):
        rc, stdout = 0, ''
        state['calls'].append(list(command))
        if command[1] == 'ps':
            stdout = 'hive-mind-original\n'
        elif command[1:3] == ['inspect', 'hive-mind-original']:
            stdout = json.dumps([{'Config': {'Labels': {'com.docker.compose.service': 'original',
                                                        'com.docker.compose.project': 'hivemind'}},
                                  'Image': 'sha256:exact-original',
                                  'State': {'Running': state['original_running']}}])
        elif command[1] == 'stop':
            state['original_running'] = False
        elif 'up' in command and up_fails:
            if start_writes:
                start_writes()   # the renamed mind's start-up command ran before it failed
            rc = 1
        elif command[1:3] == ['inspect', 'hive-mind-renamed']:
            rc = 1
        elif command[1] == 'start':
            state['original_running'] = True
        return subprocess.CompletedProcess(command, rc, stdout, '')
    monkeypatch.setattr(subprocess, 'run', docker_boundary)
    return state


def _authorized(project):
    from tools import mind_rename
    operation = mind_rename.reserve(project, 'op-b', 'uuid-kept', 'original', 'renamed', 'hive-site')
    operation['stage'] = 'authorized'
    mind_rename.save(project, operation)
    return operation


def test_a_rollback_whose_file_write_fails_still_starts_the_original_mind(project, monkeypatch):
    from tools import mind_rename
    state = _engine(project, monkeypatch, up_fails=True)
    operation = _authorized(project)
    real = mind_rename._write_compose

    def write_that_fails_on_rollback(root, name, content):
        if name == 'original':
            raise PermissionError('Read-only file system')
        return real(root, name, content)
    monkeypatch.setattr(mind_rename, '_write_compose', write_that_fails_on_rollback)

    with pytest.raises(ValueError):
        mind_rename.transition(project, operation)

    assert state['original_running'] is True           # the mind is running again
    saved = mind_rename.load(project, 'op-b')
    assert saved['stage'] == 'recovering' and 'compose.yaml' in ' '.join(saved['problems'])
    # Recovery from the page can be run again once the write works.
    monkeypatch.setattr(mind_rename, '_write_compose', real)
    mind_rename.rollback(project, saved)
    assert mind_rename.load(project, 'op-b')['stage'] == 'rolled_back'


def test_a_rollback_puts_back_every_file_it_can_even_when_one_cannot_be(project, monkeypatch):
    from tools import mind_rename
    operation = _authorized(project)
    _engine(project, monkeypatch)
    mind_rename.rename_files(project, operation)

    def stack_write_fails(root, old, new):
        raise OSError('Read-only file system')
    monkeypatch.setattr(mind_rename, '_patch_stack', stack_write_fails)

    with pytest.raises(ValueError, match='stack file'):
        mind_rename.rollback_files(project, operation)

    assert (project / 'minds' / 'original' / 'runtime.yaml').is_file()
    assert 'PROXY_TOKEN_ORIGINAL=unchanged-key' in (project / '.env').read_text()


def test_the_renamed_mind_is_validated_and_started_from_a_file_that_names_no_approver_credential(
        project, monkeypatch):
    from tools import mind_rename
    (project / 'docker-compose.yml').write_text(
        'include:\n  - minds/original/container/compose.yaml\n'
        'services:\n  hive-comms:\n    image: x\n    env_file:\n'
        '      - path: /nowhere/approver.env\n        required: true\n'
        'networks:\n  hivemind:\n    external: true\n')
    state = _engine(project, monkeypatch)
    operation = _authorized(project)

    mind_rename.transition(project, operation)

    compose_calls = [c for c in state['calls'] if c[1] == 'compose']
    files = [c[c.index('-f') + 1] for c in compose_calls if '-f' in c]
    assert files and all(f.endswith('stack.yml') for f in files)
    for name in files:
        text = open(name).read()
        assert 'approver.env' not in text
        document = yaml.safe_load(text)
        assert document['include'] == [{'path': str(project / 'minds' / 'renamed' / 'container' / 'compose.yaml')}]
        assert 'hivemind' in document['networks']
    assert any(c[1:4] == ['compose', '-p', 'hivemind'] for c in compose_calls)
    assert mind_rename.load(project, 'op-b')['stage'] == 'running'


def test_a_rename_that_fails_after_the_renamed_mind_started_leaves_nothing_of_the_new_name_in_the_files_the_mind_reads_at_start(
        project, monkeypatch):
    """Story 892, 10:22 on 5 December: the renamed mind's start wrote its new
    folder into the mind's hook file, the undo left those lines, and the mind
    restarted over and over under its old name. The hook file here is a link,
    and the start also writes a file in a folder nobody listed."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    (mind / '.dsh' / 'shared').mkdir(parents=True)
    real = mind / '.dsh' / 'shared' / 'hooks.json'
    original = json.dumps({'hooks': {'Stop': [{'hooks': [{'type': 'command',
        'command': 'python3 /usr/src/app/minds/original/.dsh/hooks/rotation_check.py'}]}]}}, indent=2) + '\n'
    real.write_text(original)
    (mind / '.dsh' / 'hooks.json').symlink_to('shared/hooks.json')
    (mind / '.claude').mkdir()   # the first start under the new name creates its settings

    def start_under_the_new_name():
        folder = project / 'minds' / 'renamed'
        text = (folder / '.dsh' / 'hooks.json').read_text()
        (folder / '.dsh' / 'hooks.json').write_text(
            text.replace('"Stop": [', '"Stop": [{"hooks": [{"type": "command", "command": '
                         '"python3 /usr/src/app/minds/renamed/.dsh/hooks/rotation_check.py"}]},'))
        (folder / '.claude' / 'settings.json').write_text('{"hooks": "/usr/src/app/minds/renamed/.claude"}')
        (folder / '.dsh' / 'role-hooks' / 'deep').mkdir(parents=True)
        (folder / '.dsh' / 'role-hooks' / 'deep' / 'hook.sh').write_text('. /usr/src/app/minds/renamed/.dsh/x\n')
    state = _engine(project, monkeypatch, up_fails=True, start_writes=start_under_the_new_name)
    operation = _authorized(project)

    with pytest.raises(ValueError):
        mind_rename.transition(project, operation)

    assert (mind / '.dsh' / 'hooks.json').is_symlink()
    assert real.read_text() == original
    assert not (mind / '.claude' / 'settings.json').exists()
    assert not (mind / '.dsh' / 'role-hooks' / 'deep' / 'hook.sh').exists()
    assert not any(b'/minds/renamed/' in p.read_bytes() for p in mind.rglob('*') if p.is_file())
    assert state['original_running'] is True
    assert mind_rename.load(project, 'op-b')['stage'] == 'rolled_back'
    # The copies kept for the undo are gone once it has ended.
    assert not (project / 'updates' / 'mind-renames' / 'op-b' / 'start-files').exists()


def test_a_rename_that_fails_leaves_a_file_outside_the_minds_folder_alone_and_says_so(project, monkeypatch):
    """A link in the start folders that leads out of the mind's folder reaches
    something shared; the undo must not rewrite or delete it."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    (mind / '.dsh').mkdir()
    shared = project / 'shared-hooks.json'
    outside = '{"hook": "/usr/src/app/minds/renamed/.dsh/x"}'
    shared.write_text(outside)
    (mind / '.dsh' / 'hooks.json').symlink_to(shared)

    def start_under_the_new_name():
        (project / 'minds' / 'renamed' / '.dsh' / 'inside.json').write_text('/usr/src/app/minds/renamed/.dsh/')
    state = _engine(project, monkeypatch, up_fails=True, start_writes=start_under_the_new_name)
    operation = _authorized(project)

    with pytest.raises(ValueError):
        mind_rename.transition(project, operation)

    assert shared.read_text() == outside
    assert not (mind / '.dsh' / 'inside.json').exists()
    assert state['original_running'] is True
    assert 'hooks.json' in ' '.join(mind_rename.load(project, 'op-b')['left_alone'])


def test_a_folder_reached_through_one_link_is_said_as_the_link_not_as_every_file_under_it(project):
    """Finding 3 of story 1046: a start folder that is itself a link out of the
    mind's folder reaches a shared folder. The record names the link once, never
    each file under it."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    shared = project / 'shared-claude'
    shared.mkdir()
    for name in ('one.md', 'two.md', 'three.md'):
        (shared / name).write_text('/usr/src/app/minds/renamed/.claude\n')
    (mind / '.claude').symlink_to(shared)

    record = {'old': 'original', 'new': 'renamed', 'left_alone': []}
    mind_rename._still_names(mind, 'renamed', record)

    assert record['left_alone'] == ['.claude'], record['left_alone']
    assert not any('/' in name for name in record['left_alone']), record['left_alone']


def _compact(value):
    """A record as the harnesses write one: no spaces."""
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False)


def _dsh_log(old_cwd, line_text):
    import zstandard
    body = (_compact({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1, 'cwd': old_cwd,
                        'delegationDepth': 0}) + '\n'
            + _compact({'type': 'tool/result', 'data': {'message': {'text': line_text}}}) + '\n').encode()
    return body, zstandard.ZstdCompressor(write_checksum=True).compress(body)


def _plain(raw):
    import io
    import zstandard
    return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw), read_across_frames=True).read()


def test_a_rename_that_fails_puts_every_conversation_back_where_the_old_name_finds_it(project):
    """Story 892, protected behaviour 2: after the undo the mind under its old name finds each
    conversation it had, with its history; and the carry the undo reverses was done (the first
    line named the new folder and the conversation sat where the new name finds it), so an undo
    that has nothing to put back cannot pass."""
    from tools import mind_rename
    old_cwd = '/usr/src/app/minds/original/data'
    session = project / 'minds' / 'original' / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    body, packed = _dsh_log(old_cwd, 'it printed /usr/src/app/minds/original/data/x')
    (session / 'session.jsonl.zstd').write_bytes(packed)
    operation = mind_rename.reserve(project, 'op-c', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    moved = project / 'minds' / 'renamed' / '.dsh' / 'sessions' / '--usr-src-app-minds-renamed-data--' / 'abc'
    carried = _plain((moved / 'session.jsonl.zstd').read_bytes())
    assert json.loads(carried.split(b'\n')[0])['cwd'] == '/usr/src/app/minds/renamed/data'
    assert b'it printed /usr/src/app/minds/original/data/x' in carried      # history is not altered
    assert oct(moved.parent.stat().st_mode & 0o777) == '0o700'
    assert 'original' not in (project / 'minds' / 'renamed' / 'container' / 'compose.yaml.before-x').read_text()
    mind_rename.rollback_files(project, operation)
    assert (project / 'minds' / 'original' / 'container' / 'compose.yaml.before-x').read_text() == '/usr/src/app/minds/original\n'
    assert _plain((session / 'session.jsonl.zstd').read_bytes()) == body
    assert not (project / 'minds' / 'renamed').exists()


def test_a_rename_that_fails_puts_back_the_claude_and_codex_conversations_it_carried(project):
    """Story 892, protected behaviour 2: after the undo the old name finds each Claude and codex
    conversation exactly as it was. The carry is shown to have happened first: every place field
    named the new folder and none of the words did."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    cwd = '/usr/src/app/minds/original/data'
    claude = mind / '.claude' / 'projects' / '-usr-src-app-minds-original-data'
    claude.mkdir(parents=True)
    record = (_compact({'type': 'user', 'cwd': cwd, 'sessionId': 's1', 'message': {'content': 'see ' + cwd}}) + '\n'
              + _compact({'type': 'attachment', 'cwd': cwd, 'attachment': {'files': [{'path': cwd + '/a.txt'}]}}) + '\n'
              + '{"type":"assistant"}\n')
    (claude / 's1.jsonl').write_text(record)
    (mind / '.claude' / 'history.jsonl').write_text(_compact({'display': 'say ' + cwd, 'project': cwd}) + '\n')
    codex = mind / '.codex' / 'sessions' / '2026' / '12' / '01'
    codex.mkdir(parents=True)
    header = _compact({'type': 'session_meta', 'payload': {'id': 'c1', 'cwd': cwd}})
    turn = _compact({'type': 'turn_context', 'payload': {'cwd': cwd, 'summary': 'ran in ' + cwd}})
    (codex / 'rollout-c1.jsonl').write_text(header + '\n' + turn + '\n{"type":"event"}\n')
    operation = mind_rename.reserve(project, 'op-d', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    new = project / 'minds' / 'renamed'
    new_claude = [json.loads(l) for l in (new / '.claude' / 'projects' / '-usr-src-app-minds-renamed-data' / 's1.jsonl').read_text().splitlines()]
    assert new_claude[0]['cwd'] == '/usr/src/app/minds/renamed/data'
    assert new_claude[1]['attachment']['files'][0]['path'] == '/usr/src/app/minds/renamed/data/a.txt'
    assert new_claude[0]['message']['content'] == 'see ' + cwd                  # words are history
    assert json.loads((new / '.claude' / 'history.jsonl').read_text())['project'] == '/usr/src/app/minds/renamed/data'
    lines = [json.loads(l) for l in (new / '.codex' / 'sessions' / '2026' / '12' / '01' / 'rollout-c1.jsonl').read_text().splitlines()]
    assert lines[0]['payload']['cwd'] == '/usr/src/app/minds/renamed/data'
    assert lines[1]['payload']['cwd'] == '/usr/src/app/minds/renamed/data'
    assert lines[1]['payload']['summary'] == 'ran in ' + cwd
    mind_rename.rollback_files(project, operation)
    assert (claude / 's1.jsonl').read_text() == record
    assert (codex / 'rollout-c1.jsonl').read_text() == header + '\n' + turn + '\n{"type":"event"}\n'
    assert not (project / 'minds' / 'renamed').exists()


def test_a_conversation_that_cannot_be_carried_refuses_the_rename_before_the_mind_is_stopped(project, monkeypatch):
    """Story 892, protected behaviour 2: a rename that cannot be carried out leaves the mind running
    under its old name. Here nothing is stopped, nothing is moved, and the record says why."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    claude = mind / '.claude' / 'projects' / '-usr-src-app-minds-original-data'
    claude.mkdir(parents=True)
    (claude / 's1.jsonl').write_text('{"type":"user","cwd":"/usr/src/app/minds/original/data"}\nnot json /usr/src/app/minds/original\n')
    state = _engine(project, monkeypatch)
    operation = _authorized(project)

    with pytest.raises(ValueError, match='s1.jsonl, line 2'):
        mind_rename.transition(project, operation)

    assert not any(call[1] in ('stop', 'start') for call in state['calls'])
    assert state['original_running'] is True
    assert mind.is_dir() and not (project / 'minds' / 'renamed').exists()
    assert 'line 2' in mind_rename.load(project, 'op-b')['failure']


def test_a_rename_to_a_name_of_the_same_length_carries_every_claude_and_codex_record(project):
    """Story 892, protected behaviour 2: the carry the undo reverses is done whatever the length of
    the new name, so an undo has something to put back. 'relocate' has the letters 'original' has:
    every record is the same size after the carry, and every place field must still change."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    cwd = '/usr/src/app/minds/original/data'
    claude = mind / '.claude' / 'projects' / '-usr-src-app-minds-original-data'
    claude.mkdir(parents=True)
    record = _compact({'type': 'user', 'cwd': cwd, 'sessionId': 's1'}) + '\n'
    (claude / 's1.jsonl').write_text(record)
    codex = mind / '.codex' / 'sessions' / '2026' / '12' / '01'
    codex.mkdir(parents=True)
    rollout = _compact({'type': 'session_meta', 'payload': {'id': 'c1', 'cwd': cwd}}) + '\n'
    (codex / 'rollout-c1.jsonl').write_text(rollout)
    operation = mind_rename.reserve(project, 'op-e', 'uuid-kept', 'original', 'relocate', 'hive-site')
    mind_rename.rename_files(project, operation)
    new = project / 'minds' / 'relocate'
    moved = json.loads((new / '.claude' / 'projects' / '-usr-src-app-minds-relocate-data' / 's1.jsonl').read_text())
    assert moved['cwd'] == '/usr/src/app/minds/relocate/data'
    moved = json.loads((new / '.codex' / 'sessions' / '2026' / '12' / '01' / 'rollout-c1.jsonl').read_text())
    assert moved['payload']['cwd'] == '/usr/src/app/minds/relocate/data'
    mind_rename.rollback_files(project, operation)
    assert (claude / 's1.jsonl').read_text() == record
    assert (codex / 'rollout-c1.jsonl').read_text() == rollout


def test_a_failed_rename_gives_a_compressed_dsh_log_back_byte_for_byte(project):
    """Story 892, protected behaviour 2: after the undo the log is the file dsh wrote, its first
    compressed frame included, not one this program made again. The frame is written by a
    different compressor setting than the program's own, so a re-made frame cannot match."""
    import zstandard
    from tools import mind_rename
    old_cwd = '/usr/src/app/minds/original/data'
    session = project / 'minds' / 'original' / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    header = (_compact({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1, 'cwd': old_cwd,
                        'delegationDepth': 0}) + '\n').encode()
    rest = (_compact({'type': 'tool/result', 'data': {'message': {'text': 'x'}}}) + '\n').encode()
    packed = (zstandard.ZstdCompressor(level=19, write_checksum=False).compress(header)
              + zstandard.ZstdCompressor(level=1, write_checksum=True).compress(rest))
    (session / 'session.jsonl.zstd').write_bytes(packed)
    operation = mind_rename.reserve(project, 'op-f', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    mind_rename.rollback_files(project, operation)
    assert (session / 'session.jsonl.zstd').read_bytes() == packed
    assert sorted(p.name for p in session.iterdir()) == ['session.jsonl.zstd']


def test_confirming_a_rename_removes_the_saved_first_frames_naming_the_old_folder(project, monkeypatch):
    """Story 892: when a rename is confirmed, nothing beside a dsh log is left that names the old folder.
    Driven through the confirm step itself; only the registry and docker are stood in for."""
    import asyncio
    import zstandard
    from tools import mind_rename
    old_cwd = '/usr/src/app/minds/original/data'
    session = project / 'minds' / 'original' / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    header = (_compact({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1, 'cwd': old_cwd,
                        'delegationDepth': 0}) + '\n').encode()
    (session / 'session.jsonl.zstd').write_bytes(zstandard.ZstdCompressor(level=19).compress(header))
    operation = mind_rename.reserve(project, 'op-g', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    operation['stage'] = 'running'
    mind_rename.save(project, operation)
    moved = project / 'minds' / 'renamed' / '.dsh' / 'sessions'
    assert any(p.name.startswith('.first-frame-') for p in moved.rglob('*'))   # kept for an undo until confirmed

    async def registry(mind_id):
        return {'name': 'renamed'}
    monkeypatch.setattr(mind_rename.core, 'get_mind', registry)
    monkeypatch.setattr(subprocess, 'run', lambda command, **kw: subprocess.CompletedProcess(command, 0, '', ''))
    monkeypatch.setenv('HIVE_RENAME_PROJECT_DIR', str(project))
    asyncio.run(mind_rename.action_route('op-g', 'confirm', str(project), 'hive-site'))
    assert [p.name for p in moved.rglob('*') if p.is_file()] == ['session.jsonl.zstd']


def test_putting_right_a_mind_whose_first_frame_cannot_be_removed_says_what_it_already_changed(project, monkeypatch):
    """Story 892: the put-right step's failure carries the list of what it changed, not only the error."""
    import zstandard
    from pathlib import Path
    from tools import rename_names
    folder = project / 'minds' / 'original'
    session = folder / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    header = (_compact({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1,
                        'cwd': '/usr/src/app/minds/original/data', 'delegationDepth': 0}) + '\n').encode()
    (session / 'session.jsonl.zstd').write_bytes(zstandard.ZstdCompressor(level=19).compress(header))
    (session / '.first-frame-stuck').write_bytes(b'x')
    real_unlink = Path.unlink

    def stuck(self, *a, **kw):
        if self.name == '.first-frame-stuck':
            raise PermissionError('held')
        return real_unlink(self, *a, **kw)
    monkeypatch.setattr(Path, 'unlink', stuck)
    with pytest.raises(ValueError) as failure:
        rename_names.put_right(folder, 'original', 'renamed', confirm_stopped=True)
    message = str(failure.value)
    assert '.first-frame-stuck' in message
    assert 'runtime.yaml' in message and 'dsh conversation abc' in message


def test_putting_right_a_mind_whose_second_conversation_cannot_be_carried_says_what_it_already_changed(project, monkeypatch):
    """Story 892: when carrying stops part way, the failure names the settings files and conversations already changed."""
    import zstandard
    from tools import rename_names
    folder = project / 'minds' / 'original'
    for name in ('aaa', 'zzz'):
        session = folder / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / name
        session.mkdir(parents=True)
        header = (_compact({'type': 'session', 'version': 0, 'id': name, 'createdAt': 1,
                            'cwd': '/usr/src/app/minds/original/data', 'delegationDepth': 0}) + '\n').encode()
        (session / 'session.jsonl.zstd').write_bytes(zstandard.ZstdCompressor(level=19).compress(header))
    real_replace = os.replace

    def stuck(source, target, *a, **kw):
        if Path(target).parent.name == 'zzz':
            raise PermissionError('held')
        return real_replace(source, target, *a, **kw)
    monkeypatch.setattr(os, 'replace', stuck)
    with pytest.raises(ValueError) as failure:
        rename_names.put_right(folder, 'original', 'renamed', confirm_stopped=True)
    message = str(failure.value)
    assert 'zzz' in message
    assert 'runtime.yaml' in message and 'dsh conversation aaa' in message
    assert 'dsh conversation zzz' not in message.split('Already changed before this')[1]


def test_a_dsh_conversation_that_cannot_be_moved_says_which_conversation_and_why(project, monkeypatch):
    """Story 1060: when moving a dsh conversation's folder fails during a carry, the failure names
    the conversation and the reason, not only the operating system's words."""
    import zstandard
    from tools import rename_names
    folder = project / 'minds' / 'original'
    session = folder / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    header = (_compact({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1,
                        'cwd': '/usr/src/app/minds/original/data', 'delegationDepth': 0}) + '\n').encode()
    (session / 'session.jsonl.zstd').write_bytes(zstandard.ZstdCompressor(level=19).compress(header))
    real_rename = os.rename

    def stuck(source, target, *a, **kw):
        if Path(source).name == 'abc':
            raise PermissionError(13, 'Permission denied')
        return real_rename(source, target, *a, **kw)
    monkeypatch.setattr(os, 'rename', stuck)
    with pytest.raises(ValueError) as failure:
        rename_names.carry_dsh(folder, 'original', 'renamed')
    message = str(failure.value)
    assert 'abc' in message
    assert 'Permission denied' in message


def test_a_claude_conversation_folder_that_cannot_be_moved_says_which_and_why(project, monkeypatch):
    """Story 1060: when moving a Claude conversation's project folder fails during a carry, the
    failure names the conversation folder and the reason, not only the operating system's words."""
    from tools import rename_names
    folder = project / 'minds' / 'original'
    cwd = '/usr/src/app/minds/original'
    project_folder = folder / '.claude' / 'projects' / rename_names._claude_slug(cwd)
    project_folder.mkdir(parents=True)
    record = _compact({'type': 'user', 'cwd': cwd, 'sessionId': 's1'}) + '\n'
    (project_folder / 's1.jsonl').write_text(record)
    real_rename = os.rename

    def stuck(source, target, *a, **kw):
        if Path(source).parent.name == 'projects':
            raise PermissionError(13, 'Permission denied')
        return real_rename(source, target, *a, **kw)
    monkeypatch.setattr(os, 'rename', stuck)
    with pytest.raises(ValueError) as failure:
        rename_names.carry_claude(folder, 'original', 'renamed')
    message = str(failure.value)
    assert rename_names._claude_slug(cwd) in message
    assert 'Permission denied' in message


def test_putting_right_a_mind_whose_codex_database_is_locked_says_one_plain_sentence_and_changes_nothing(project, monkeypatch):
    """Story 1061: when the read-first check meets a codex database already locked against
    reading, the failure is one plain sentence naming the database, and nothing is written."""
    import sqlite3
    import subprocess
    import time
    from tools import rename_names
    folder = project / 'minds' / 'original'
    # The suite's docker guard makes the real _running raise, which is not the behaviour under
    # test here. None is _running's own word for "this machine cannot say", and confirm_stopped
    # already says the operator stopped the mind.
    monkeypatch.setattr(rename_names, '_running', lambda compose_path, name: None)
    code = folder / '.codex'
    db = code / 'state_5.sqlite'
    connection = sqlite3.connect(str(db))
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute("insert into threads values ('t1', '/usr/src/app/minds/original', NULL)")
    connection.commit()
    connection.close()
    blocker = subprocess.Popen(['python3', '-c',
                                'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); '
                                'c.execute("BEGIN EXCLUSIVE"); print("locked",flush=True); time.sleep(30)', str(db)],
                               stdout=subprocess.PIPE)
    assert blocker.stdout.readline().strip() == b'locked'
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    before = db.read_bytes()
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.put_right(folder, 'original', 'renamed', confirm_stopped=True)
        message = str(failure.value)
        assert str(db) in message
        assert 'could not be read' in message
        assert message.startswith(f'the codex database {db} could not be read')
    finally:
        blocker.terminate()
    assert db.read_bytes() == before     # nothing changed
    assert not (project / 'minds' / 'renamed').exists()


def test_putting_right_a_mind_whose_codex_database_is_write_locked_says_one_plain_sentence_and_changes_nothing(project, monkeypatch):
    """Story 1061: a WAL database lets reads through another process's write lock, so the
    read-first check takes the write lock itself. The refusal is one plain sentence naming the
    database, it comes before anything is written, and runtime.yaml is untouched."""
    import sqlite3
    import subprocess
    from tools import rename_names
    folder = project / 'minds' / 'original'
    # The suite's docker guard makes the real _running raise, which is not the behaviour under
    # test here. None is _running's own word for "this machine cannot say", and confirm_stopped
    # already says the operator stopped the mind.
    monkeypatch.setattr(rename_names, '_running', lambda compose_path, name: None)
    code = folder / '.codex'
    db = code / 'state_5.sqlite'
    connection = sqlite3.connect(str(db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute("insert into threads values ('t1', '/usr/src/app/minds/original', NULL)")
    connection.commit()
    connection.close()
    blocker = subprocess.Popen(['python3', '-c',
                                'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); '
                                'c.execute("BEGIN IMMEDIATE"); print("locked",flush=True); time.sleep(30)', str(db)],
                               stdout=subprocess.PIPE)
    assert blocker.stdout.readline().strip() == b'locked'
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    before_runtime = (folder / 'runtime.yaml').read_bytes()
    before_compose = (folder / 'container' / 'compose.yaml').read_bytes()
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.put_right(folder, 'original', 'renamed', confirm_stopped=True)
        message = str(failure.value)
        assert str(db) in message
        assert message.startswith(f'the codex database {db} could not be locked')
    finally:
        blocker.terminate()
    assert (folder / 'runtime.yaml').read_bytes() == before_runtime   # nothing changed
    assert (folder / 'container' / 'compose.yaml').read_bytes() == before_compose
    assert not (project / 'minds' / 'renamed').exists()


def test_the_check_before_the_stop_does_not_refuse_a_write_locked_codex_database(project, monkeypatch):
    """Story 1046 re-review, nit 1: the check a rename runs before it stops the mind is a pure
    read. A codex database another process holds the write lock on is read, not refused: the
    stop frees the lock, and the lock check belongs to the step that runs after it."""
    import sqlite3
    import subprocess
    from tools import rename_names
    folder = project / 'minds' / 'original'
    code = folder / '.codex'
    db = code / 'state_5.sqlite'
    connection = sqlite3.connect(str(db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute("insert into threads values ('t1', '/usr/src/app/minds/original', NULL)")
    connection.commit()
    connection.close()
    blocker = subprocess.Popen(['python3', '-c',
                                'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); '
                                'c.execute("BEGIN IMMEDIATE"); print("locked",flush=True); time.sleep(30)', str(db)],
                               stdout=subprocess.PIPE)
    assert blocker.stdout.readline().strip() == b'locked'
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    before = db.read_bytes()
    try:
        carried = rename_names.check(folder, 'original', 'renamed')
    finally:
        blocker.terminate()
    assert 'codex thread t1' in carried      # the database was read, as a check reads
    assert db.read_bytes() == before         # and nothing was written


def test_a_write_that_meets_a_lock_taken_after_the_check_says_the_same_plain_sentence(project, monkeypatch):
    """Story 1046 re-review, nit 2: the lock is taken and given back during the check, and the
    writes come later. A process that takes the write lock in that gap meets the write, which
    refuses with the same plain sentence naming the database, not the raw database error."""
    import sqlite3
    import subprocess
    from tools import rename_names
    folder = project / 'minds' / 'original'
    code = folder / '.codex'
    db = code / 'state_5.sqlite'
    connection = sqlite3.connect(str(db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute("insert into threads values ('t1', '/usr/src/app/minds/original', NULL)")
    connection.commit()
    connection.close()
    blocker = subprocess.Popen(['python3', '-c',
                                'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); '
                                'c.execute("BEGIN IMMEDIATE"); print("locked",flush=True); time.sleep(30)', str(db)],
                               stdout=subprocess.PIPE)
    assert blocker.stdout.readline().strip() == b'locked'
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    # The check found the database free; the lock was taken in the gap, before the write.
    monkeypatch.setattr(rename_names, '_take_write_lock', lambda connection, path: None)
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.carry_all(folder, 'original', 'renamed')
        message = str(failure.value)
    finally:
        blocker.terminate()
    assert str(db) in message
    assert message.startswith(f'the codex database {db} could not be locked')


def _hold_write_lock(db):
    """Another process holding the write lock on a database, as a live codex does, until the
    holder is terminated. The blocker says "locked" once it holds, so the test knows the lock is
    there before it drives the code."""
    blocker = subprocess.Popen(['python3', '-c',
                                'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); '
                                'c.execute("BEGIN IMMEDIATE"); print("locked",flush=True); time.sleep(30)', str(db)],
                               stdout=subprocess.PIPE)
    assert blocker.stdout.readline().strip() == b'locked'
    return blocker


def test_a_thread_offset_write_that_meets_a_lock_taken_after_the_check_says_the_same_plain_sentence(project, monkeypatch):
    """Story 1046 re-review, nit 1: the carry writes the byte offsets of a carried record into the
    thread history database. A write that meets a lock taken in the gap after the check refuses with
    the same plain sentence naming the database, not the raw database error. The stub stands in for
    the earlier check finding the database free, as the nit 2 test's does; the write under test is
    the carry's own."""
    import sqlite3
    from tools import rename_names
    folder = project / 'minds' / 'original'
    code = folder / '.codex'
    state_db, history_db = code / 'state_5.sqlite', code / 'thread_history_1.sqlite'
    cwd = '/usr/src/app/minds/original'
    rollout = code / 'sessions' / '2026-12-29' / 'rollout-t1.jsonl'
    rollout.parent.mkdir(parents=True)
    lines = (_compact({'type': 'session_meta', 'payload': {'id': 't1', 'cwd': cwd}}),
             _compact({'type': 'turn_context', 'payload': {'cwd': cwd, 'summary': 'ran in ' + cwd}}),
             '{"type":"event"}')
    raws = [line + '\n' for line in lines]
    rollout.write_bytes(''.join(raws).encode('utf-8'))
    starts, position = [], 0
    for raw in raws:
        starts.append(position)
        position += len(raw.encode('utf-8'))
    connection = sqlite3.connect(str(state_db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute('insert into threads values (?, ?, ?)',
                       ('t1', cwd, '/usr/src/app/minds/original/.codex/sessions/2026-12-29/rollout-t1.jsonl'))
    connection.commit()
    connection.close()
    connection = sqlite3.connect(str(history_db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table thread_turns (thread_id text, rollout_byte_offset integer, rollout_end_byte_offset integer);
        create table thread_history_projection_state (thread_id text, next_rollout_byte_offset integer, updated_at text);
        create table thread_items (rowid integer primary key, item_json text);
        create table thread_realtime_items (rowid integer primary key, item_json text);
    ''')
    connection.execute('insert into thread_turns values (?, ?, ?)', ('t1', starts[0], starts[1]))
    connection.execute('insert into thread_history_projection_state values (?, ?, ?)', ('t1', starts[2], None))
    connection.commit()
    connection.close()
    blocker = _hold_write_lock(history_db)
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    # The check found the database free; the lock was taken in the gap, before the write.
    monkeypatch.setattr(rename_names, '_take_write_lock', lambda connection, path: None)
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.carry_all(folder, 'original', 'renamed')
        message = str(failure.value)
    finally:
        blocker.terminate()
    assert str(history_db) in message
    assert message.startswith(f'the codex database {history_db} could not be locked')


def test_a_thread_history_item_write_that_meets_a_lock_taken_after_the_check_says_the_same_plain_sentence(project, monkeypatch):
    """Story 1046 re-review, nit 1: the carry rewrites the place fields of the items of the thread
    history. A write that meets a lock taken in the gap after the check refuses with the same plain
    sentence naming the database, not the raw database error."""
    import sqlite3
    from tools import rename_names
    folder = project / 'minds' / 'original'
    history_db = folder / '.codex' / 'thread_history_1.sqlite'
    connection = sqlite3.connect(str(history_db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table thread_turns (thread_id text, rollout_byte_offset integer, rollout_end_byte_offset integer);
        create table thread_history_projection_state (thread_id text, next_rollout_byte_offset integer, updated_at text);
        create table thread_items (rowid integer primary key, item_json text);
        create table thread_realtime_items (rowid integer primary key, item_json text);
    ''')
    connection.execute('insert into thread_items (item_json) values (?)',
                       (_compact({'type': 'function_call', 'name': 'shell',
                                  'cwd': '/usr/src/app/minds/original/data',
                                  'arguments': '{"command":"ls"}'}),))
    connection.commit()
    connection.close()
    blocker = _hold_write_lock(history_db)
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    # The check found the database free; the lock was taken in the gap, before the write.
    monkeypatch.setattr(rename_names, '_take_write_lock', lambda connection, path: None)
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.carry_all(folder, 'original', 'renamed')
        message = str(failure.value)
    finally:
        blocker.terminate()
    assert str(history_db) in message
    assert message.startswith(f'the codex database {history_db} could not be locked')


def test_the_carry_after_the_stop_refuses_a_locked_database_before_rewriting_any_record(project, monkeypatch):
    """Story 1046 re-review, nit 2: the carry that runs after the stop takes the write lock on every
    codex database before it rewrites anything — the dry run takes no lock, as its own test says. A
    database another process holds is refused with the same plain sentence naming it, and no record
    file is rewritten: without the check the carry would rewrite a record first and meet the lock
    only at the write that follows."""
    import sqlite3
    from tools import rename_names
    folder = project / 'minds' / 'original'
    code = folder / '.codex'
    state_db = code / 'state_5.sqlite'
    cwd = '/usr/src/app/minds/original'
    rollout = code / 'sessions' / '2026-12-29' / 'rollout-t1.jsonl'
    rollout.parent.mkdir(parents=True)
    rollout.write_bytes(_compact({'type': 'session_meta', 'payload': {'id': 't1', 'cwd': cwd}}).encode('utf-8') + b'\n')
    connection = sqlite3.connect(str(state_db))
    assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    connection.executescript('''
        create table threads (id text, cwd text, rollout_path text);
        create table project_roots (rowid integer primary key, path text);
        create table rollout_migration_skipped_rollouts (rowid integer primary key, rollout_path text);
    ''')
    connection.execute('insert into threads values (?, ?, ?)',
                       ('t1', cwd, '/usr/src/app/minds/original/.codex/sessions/2026-12-29/rollout-t1.jsonl'))
    connection.commit()
    connection.close()
    blocker = _hold_write_lock(state_db)
    monkeypatch.setattr(rename_names, '_DB_BUSY_TIMEOUT_MS', 200)
    before_record = rollout.read_bytes()
    before_db = state_db.read_bytes()
    try:
        with pytest.raises(ValueError) as failure:
            rename_names.carry_all(folder, 'original', 'renamed')
        message = str(failure.value)
    finally:
        blocker.terminate()
    assert message.startswith(f'the codex database {state_db} could not be locked')
    assert rollout.read_bytes() == before_record     # the check refuses before any record is rewritten
    assert state_db.read_bytes() == before_db        # and the database is untouched
