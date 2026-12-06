"""P1/P2: physical rename and recovery preserve opaque Mind state."""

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


def test_a_rename_that_fails_puts_every_conversation_back_where_the_old_name_finds_it(project):
    """Story 892, protected behaviour 2: after the undo the mind under its old name
    finds each conversation it had, with its history, and nothing is left under the new."""
    import io
    import zstandard
    from tools import mind_rename
    old_cwd = '/usr/src/app/minds/original/data'
    session = project / 'minds' / 'original' / '.dsh' / 'sessions' / '--usr-src-app-minds-original-data--' / 'abc'
    session.mkdir(parents=True)
    body = (json.dumps({'type': 'session', 'version': 0, 'id': 'abc', 'createdAt': 1, 'cwd': old_cwd,
                        'delegationDepth': 0}) + '\n{"type":"turn/start","seq":0}\n').encode()
    (session / 'session.jsonl.zstd').write_bytes(zstandard.ZstdCompressor(write_checksum=True).compress(body))
    operation = mind_rename.reserve(project, 'op-c', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    moved = project / 'minds' / 'renamed' / '.dsh' / 'sessions' / '--usr-src-app-minds-renamed-data--' / 'abc'
    assert moved.is_dir()
    mind_rename.rollback_files(project, operation)
    assert session.is_dir()
    raw = (session / 'session.jsonl.zstd').read_bytes()
    text = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw), read_across_frames=True).read()
    assert json.loads(text.split(b'\n')[0])['cwd'] == old_cwd
    assert text.endswith(b'{"type":"turn/start","seq":0}\n')
    assert not (project / 'minds' / 'renamed').exists()


def test_a_rename_that_fails_puts_back_the_claude_and_codex_conversations_it_carried(project):
    """Story 892, protected behaviour 2: after the undo the old name finds each Claude and
    codex conversation exactly as it was, and nothing is left under the new name."""
    from tools import mind_rename
    mind = project / 'minds' / 'original'
    cwd = '/usr/src/app/minds/original/data'
    claude = mind / '.claude' / 'projects' / '-usr-src-app-minds-original-data'
    claude.mkdir(parents=True)
    record = json.dumps({'type': 'user', 'cwd': cwd, 'sessionId': 's1'}) + '\n{"type":"assistant"}\n'
    (claude / 's1.jsonl').write_text(record)
    codex = mind / '.codex' / 'sessions' / '2026' / '12' / '01'
    codex.mkdir(parents=True)
    header = json.dumps({'type': 'session_meta', 'payload': {'id': 'c1', 'cwd': cwd}})
    (codex / 'rollout-c1.jsonl').write_text(header + '\n{"type":"event"}\n')
    operation = mind_rename.reserve(project, 'op-d', 'uuid-kept', 'original', 'renamed', 'hive-site')
    mind_rename.rename_files(project, operation)
    new_claude = project / 'minds' / 'renamed' / '.claude' / 'projects' / '-usr-src-app-minds-renamed-data' / 's1.jsonl'
    assert json.loads(new_claude.read_text().split('\n')[0])['sessionId'] == 's1'
    new_codex = project / 'minds' / 'renamed' / '.codex' / 'sessions' / '2026' / '12' / '01' / 'rollout-c1.jsonl'
    assert json.loads(new_codex.read_text().split('\n')[0])['payload']['cwd'] == '/usr/src/app/minds/renamed/data'
    mind_rename.rollback_files(project, operation)
    assert (claude / 's1.jsonl').read_text() == record
    assert (codex / 'rollout-c1.jsonl').read_text() == header + '\n{"type":"event"}\n'
    assert not (project / 'minds' / 'renamed').exists()
