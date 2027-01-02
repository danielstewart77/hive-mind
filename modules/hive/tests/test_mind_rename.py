"""Owner-authorized rename runs the real identity transaction and recovery."""
import uuid

import httpx
import pytest
import yaml
from hive_data import core, broker_ops
from hive_site import testing
import configuration_data
import credentials_data
import holder_credentials


@pytest.fixture
def rename_setup(tmp_path, monkeypatch, builtin_console):
    admin = builtin_console.admin()
    ident = str(uuid.uuid4())
    import multiuser_support
    listing = {'id': ident, 'name': 'original', 'owner': 'daniel'}
    monkeypatch.setattr(multiuser_support, 'MINDS', [listing])
    testing.run(core.upsert_mind(mind_id=ident, name='original', gateway_url='http://original:8420',
                                model='kept-model', harness='dsh', registered_at=1, last_seen=1, owner='daniel'))
    minds = tmp_path / 'minds'
    (minds / 'original' / 'container').mkdir(parents=True)
    (minds / 'original' / 'runtime.yaml').write_text(yaml.safe_dump({'name': 'original', 'mind_id': ident, 'harness': 'dsh'}))
    monkeypatch.setattr(configuration_data, 'HIVE_MIND_MINDS_CONFIG_DIR', minds)
    monkeypatch.setenv('HIVE_MIND_PROJECT_PATH', str(tmp_path))
    monkeypatch.setenv('COMMS_ADMIN_BEARER_TOKEN', 'test-admin')
    monkeypatch.setattr(configuration_data, 'key_held_for', lambda name: 'the-minds-own-key')
    monkeypatch.setenv('HIVE_TOOLS_TOKEN', 'test-tools-token')
    env = tmp_path / '.env'
    env.write_text('COMMS_TOKEN_ORIGINAL=kept-secret\nCOMMS_TOKEN_RENAMED=kept-secret\n')
    monkeypatch.setattr(holder_credentials, 'ENV_FILES', {'hive_mind': env})
    monkeypatch.setattr(credentials_data, 'ENV_FILES', {'hive_mind': env})
    state = {'stage': 'reserved', 'reject_runtime': False, 'gate_status': 'prepared'}
    def respond(request):
        path = request.url.path
        if path.endswith('/capabilities'):
            return httpx.Response(200, json={'version': 1})
        if path.endswith('/prepare'):
            return httpx.Response(200, json={'status': state['gate_status']})
        if path.endswith('/release'):
            return httpx.Response(200, json={'status': 'released'})
        if path.endswith('/reserve'):
            return httpx.Response(200, json={'stage': 'reserved'})
        if path.endswith('/authorize'):
            state['stage'] = 'authorized'
        elif path.endswith('/continue'):
            state['stage'] = 'running'
        elif path.endswith('/confirm'):
            state['stage'] = 'committed'
        elif path.endswith('/rollback'):
            state['stage'] = 'rolled_back'
        if path == '/runtime':
            name = 'original' if request.url.host == 'original' else ('wrong' if state['reject_runtime'] else 'renamed')
            return httpx.Response(200, json={'configuration': {'name': name, 'mind_id': ident}})
        return httpx.Response(200, json={'stage': state['stage']})
    state['listing'] = listing
    return admin, ident, tmp_path, httpx.MockTransport(respond), state, builtin_console


def test_owner_rename_preserves_the_registered_mind(rename_setup, monkeypatch):
    import mind_rename
    admin, ident, root, transport, state, console = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)  # scheduler boundary
    # A different person cannot start this rename.
    other = console.settled_user(admin, 'other-user', 'test-password-123')
    refused = other.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert refused.status_code == 404
    owner = console.settled_user(admin, 'mind-owner', 'test-password-123')
    testing.run(broker_ops.update_mind(ident, owner='mind-owner'))
    state['listing']['owner'] = 'mind-owner'
    response = owner.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    operation = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))
    assert operation['status'] == 'success'
    row = testing.run(core.get_mind(ident))
    assert (row['name'], row['model'], row['registered_at'], row['owner']) == ('renamed', 'kept-model', 1, 'mind-owner')
    assert testing.run(core.get_mind_by_name('original')) is None
    assert 'kept-secret' not in response.text


def test_wrong_runtime_identity_recovers_the_original_mind(rename_setup, monkeypatch):
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    state['reject_runtime'] = True
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    operation = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))
    assert operation['status'] == 'failed'
    assert testing.run(core.get_mind(ident))['name'] == 'original'
    assert testing.run(core.get_mind_by_name('renamed')) is None


def test_waiting_rename_can_be_cancelled_without_changing_the_mind(rename_setup, monkeypatch):
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    state['gate_status'] = 'waiting'
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    operation = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))
    assert operation['status'] == 'waiting_idle'
    assert admin.patch('/api/minds/original/settings', json={}).status_code == 409
    cancelled = admin.post(f'/api/minds/{ident}/rename/cancel')
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()['status'] == 'cancelled'
    assert testing.run(core.get_mind(ident))['name'] == 'original'
    assert not mind_rename.reserved('renamed')


def test_mind_page_can_continue_an_approved_rename_after_the_terminal_is_suspended(
    rename_setup, monkeypatch,
):
    import mind_rename
    from browser_page import browser
    from playwright.sync_api import expect

    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    operation_id = str(uuid.uuid4())
    mind_rename.save({
        'operation_id': operation_id, 'mind_id': ident,
        'old': 'original', 'new': 'renamed', 'requester': 'daniel',
        'project_path': str(root), 'created_at': 1, 'status': 'waiting_idle',
        'detail': 'Release or suspend this Mind’s terminal before renaming',
    })
    state.update(stage='authorized', gate_status='waiting')
    origin = str(admin.base_url).rstrip("/")
    endpoint = f'/api/minds/{ident}/rename/recover'
    with browser(admin) as context:
        page = context(1366, 900).new_page()
        page.goto(f'{origin}/minds/{ident}')
        expect(page.locator('#mind-rename-status')).to_contain_text('Waiting for this Mind to become idle')
        button = page.get_by_role('button', name='Continue rename')
        expect(button).to_be_visible()

        def terminal_suspended(route):
            state['gate_status'] = 'prepared'
            route.fallback()

        page.route('**' + endpoint, terminal_suspended)
        with page.expect_request(
            lambda request: request.method == 'POST' and request.url == origin + endpoint,
        ):
            button.click()
        page.wait_for_function(
            """async (id) => {
                const response = await fetch('/api/minds/' + id + '/rename');
                return response.ok && (await response.json()).status === 'success';
            }""",
            arg=ident,
        )

    assert testing.run(core.get_mind(ident))['name'] == 'renamed'


def test_invalid_or_occupied_name_creates_no_rename(rename_setup, monkeypatch):
    import mind_rename
    admin, ident, root, transport, _, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    for name in ('../escape', 'original'):
        refused = admin.post(f'/api/minds/{ident}/rename', json={'name': name})
        assert refused.status_code == 409
        assert mind_rename.latest(ident) is None
        assert testing.run(core.get_mind(ident))['name'] == 'original'


def test_the_identity_check_of_a_renamed_mind_uses_its_own_key_found_by_its_old_name_before_the_registry_changes(
        rename_setup, monkeypatch):
    """The registry still holds the old address while the renamed runtime is
    checked. The key must be found by the names the mind is known by, and sent
    only to the mind's own new address."""
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    seen = []

    def respond(request):
        seen.append((str(request.url), request.headers.get('authorization')))
        return httpx.Response(200, json={'configuration': {'name': 'renamed', 'mind_id': ident}})
    monkeypatch.setattr(mind_rename, 'TRANSPORT', httpx.MockTransport(respond))
    asked = []
    monkeypatch.setattr(configuration_data, 'key_held_for',
                        lambda name: asked.append(name) or ('the-key' if name == 'original' else None))
    operation = {'old': 'original', 'new': 'renamed', 'mind_id': ident}

    configuration = testing.run(mind_rename._runtime(operation, 'renamed'))

    assert configuration['name'] == 'renamed'
    assert asked == ['original']                 # found by the old name, no registry lookup
    assert seen == [('http://renamed:8420/runtime', 'Bearer the-key')]


def test_a_mind_made_in_the_console_is_renamed_with_its_key_under_the_new_name_and_the_old_folder_is_gone_after(
        rename_setup, monkeypatch):
    """The tools cannot see the key root, so the console gives the renamed mind
    its key before the tools start it; without it the renamed mind starts
    keyless and the rename is undone."""
    import mind_key_files
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    mind_key_files.write('original', 'the-minds-key-0123456789')
    seen = {}

    def respond(request):
        if request.url.path.endswith('/continue'):
            seen['key_at_start'] = mind_key_files.read('renamed')
        return transport.handler(request)
    monkeypatch.setattr(mind_rename, 'TRANSPORT', httpx.MockTransport(respond))
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text

    operation = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))

    assert operation['status'] == 'success'
    assert seen['key_at_start'] == 'the-minds-key-0123456789'
    assert mind_key_files.read('renamed') == 'the-minds-key-0123456789'
    assert not mind_key_files.folder('original').exists()


def test_an_old_key_folder_that_cannot_be_removed_is_said_on_the_renamed_minds_page_record(
        rename_setup, monkeypatch):
    import mind_key_files
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    mind_key_files.write('original', 'the-minds-key-0123456789')
    real = mind_key_files.remove

    def stuck(name):
        if name == 'original':
            raise PermissionError('Permission denied')
        return real(name)
    monkeypatch.setattr(mind_key_files, 'remove', stuck)
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})

    result = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))

    assert result['status'] == 'success'
    assert 'could not be removed' in result['key_folder_note'] and 'Permission denied' in result['key_folder_note']
    assert result['key_folder_note'] in result['detail']
    assert admin.get(f'/api/minds/{ident}/rename').json()['detail'] == result['detail']


def test_a_rename_the_site_resumes_after_the_confirm_lands_still_says_a_copy_it_could_not_remove(
        rename_setup, monkeypatch):
    """Finding 1 of story 1046: the site stopped after the confirm landed, so
    `advance` reads the tools' stage as `committed` without sending the confirm
    itself. A copy the tools could not remove is said on that path too, never
    silent."""
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    confirms = []

    leftover = 'The copies of the start files could not be removed from /x/start-files: Permission denied'

    def respond(request):
        answer = transport.handler(request)
        if request.url.path.endswith('/confirm'):
            confirms.append(request.url.path)
            return answer
        # The leftover rides on the committed stage read — the tools' status
        # read, which is what this resumed path actually asks for. A leftover
        # on a confirm reply would never be read here, because this path never
        # sends the confirm (finding A of story 1046).
        data = answer.json()
        if isinstance(data, dict) and data.get('stage') == 'committed':
            data['leftover'] = leftover
            return httpx.Response(200, json=data)
        return answer
    monkeypatch.setattr(mind_rename, 'TRANSPORT', httpx.MockTransport(respond))
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)

    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    operation_id = response.json()['operation_id']
    # The site stopped after the confirm landed: the tools hold `committed` and
    # the registry already carries the new name, so the next `advance` goes
    # straight to the committed branch without sending a confirm of its own.
    state['stage'] = 'committed'
    testing.run(core.rename_mind(ident, 'original', 'renamed'))

    result = testing.run(mind_rename.advance(operation_id, 'a-sign-in-key'))

    assert confirms == [], confirms          # this advance never sent the confirm
    assert result['status'] == 'success'
    assert 'Permission denied' in result['detail']
    assert '/x/start-files' in result['detail']
    assert admin.get(f'/api/minds/{ident}/rename').json()['detail'] == result['detail']


def test_the_undo_says_a_file_reached_through_a_link_may_carry_the_new_folder_name(
        rename_setup, monkeypatch):
    """Finding 2 of story 1046: the record of a failed rename must not say the
    files reached through a link were left as they were. It says they may carry
    the new folder's name and must be put right by hand."""
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    # The rename must actually fail and roll back for the undo record to exist:
    # the runtime identity comes back wrong, so the rename undoes itself
    # (finding B of story 1046 — a gate that stops before ready never reaches
    # the rollback).
    state['reject_runtime'] = True

    def respond(request):
        answer = transport.handler(request)
        if request.url.path.endswith('/rollback'):
            return httpx.Response(200, json={'stage': 'rolled_back',
                                             'left_alone': ['.claude', '.dsh/hooks.json']})
        return answer
    monkeypatch.setattr(mind_rename, 'TRANSPORT', httpx.MockTransport(respond))
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})

    result = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))

    detail = result['detail']
    assert '.claude' in detail and '.dsh/hooks.json' in detail, detail
    assert 'may carry' in detail and 'by hand' in detail, detail
    assert 'Left as they were' not in detail, detail


def _mid_rename(rename_setup, monkeypatch):
    """A rename that has started and whose mind the registry no longer holds
    under its old name (it is being moved), owned by 'mind-owner'."""
    import mind_rename
    import multiuser_support
    admin, ident, root, transport, state, console = rename_setup
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    owner = console.settled_user(admin, 'mind-owner', 'test-password-123')
    stranger = console.settled_user(admin, 'other-user', 'test-password-123')
    testing.run(broker_ops.update_mind(ident, owner='mind-owner'))
    state['listing']['owner'] = 'mind-owner'
    response = owner.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    testing.run(core.rename_mind(ident, 'original', 'renamed'))
    monkeypatch.setattr(multiuser_support, 'MINDS', [])
    return owner, stranger, ident, response.json()['operation_id']


def test_the_owner_opens_the_page_and_the_rename_of_a_mind_mid_rename_by_its_old_name_and_by_its_id(
        rename_setup, monkeypatch):
    owner, stranger, ident, operation_id = _mid_rename(rename_setup, monkeypatch)

    for address in ('original', ident):
        status = owner.get(f'/api/minds/{address}/rename')
        assert status.status_code == 200, (address, status.text)
        assert status.json()['operation_id'] == operation_id
        assert owner.get(f'/minds/{address}').status_code == 200


def test_a_person_who_does_not_own_a_mind_mid_rename_is_answered_not_found_by_its_old_name_and_by_its_id(
        rename_setup, monkeypatch):
    owner, stranger, ident, operation_id = _mid_rename(rename_setup, monkeypatch)

    for address in ('original', ident):
        assert stranger.get(f'/api/minds/{address}/rename').status_code == 404
        assert stranger.post(f'/api/minds/{address}/rename/recover').status_code == 404
        assert stranger.post(f'/api/minds/{address}/rename/cancel').status_code == 404
        assert stranger.get(f'/minds/{address}').status_code == 404


def test_a_rename_is_never_shown_under_a_name_that_another_mind_now_holds(rename_setup, monkeypatch):
    import mind_rename
    import multiuser_support
    admin, ident, root, transport, state, console = rename_setup
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    # A stranger the test creates and signs in as, rather than a plain
    # dictionary (finding 4 of story 1046): the gate below is what answers for
    # a real sign-in.
    stranger = console.settled_user(admin, 'other-user', 'test-password-123')
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    # the first mind is renamed, and another person's mind takes the name it had
    testing.run(core.rename_mind(ident, 'original', 'renamed'))
    other_id = str(uuid.uuid4())
    testing.run(core.upsert_mind(mind_id=other_id, name='original', gateway_url='http://x:8420',
                                 model='m', harness='dsh', registered_at=1, last_seen=1, owner='daniel'))

    # The case this test decides (finding C of story 1046): the mind now named
    # "original" belongs to daniel, not to the stranger, so neither address is
    # the stranger's to ask about. The gate refuses both with "No such mind."
    # and no rename record is read or leaked under a name another mind holds.
    for address in ('original', other_id):
        refused = stranger.get(f'/api/minds/{address}/rename')
        assert refused.status_code == 404, (address, refused.text)
        assert refused.json()['detail'] == 'No such mind.'
    # The owner's own id still reaches the record.
    assert admin.get(f'/api/minds/{ident}/rename').json()['operation_id'] == response.json()['operation_id']


def test_an_administrator_opens_a_mind_mid_rename_by_its_old_name(rename_setup, monkeypatch):
    """Finding 4 of story 1046: the case Daniel was in — an administrator opening
    a mind by its old name while its rename is under way and the registry holds
    it under neither name. The gate lets an administrator through and the status
    answers with the record."""
    import mind_rename
    import multiuser_support
    admin, ident, root, transport, state, console = rename_setup
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    owner = console.settled_user(admin, 'mind-owner', 'test-password-123')
    testing.run(broker_ops.update_mind(ident, owner='mind-owner'))
    state['listing']['owner'] = 'mind-owner'
    response = owner.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    testing.run(core.rename_mind(ident, 'original', 'renamed'))
    monkeypatch.setattr(multiuser_support, 'MINDS', [])

    for address in ('original', ident):
        status = admin.get(f'/api/minds/{address}/rename')
        assert status.status_code == 200, (address, status.text)
        assert status.json()['operation_id'] == response.json()['operation_id']
        assert admin.get(f'/minds/{address}').status_code == 200


def test_a_redone_edge_list_step_leaves_the_page_text_saying_what_the_step_now_says(
        rename_setup, monkeypatch):
    """Major 3 of the second re-review: the redo of a finished rename's edge
    list step saved the new state and note but never recomputed `detail`,
    which is the text the page shows, so a retry that put the list right left
    the page still saying the list was not updated, and a retry that failed
    for a new reason kept showing the old reason. The step is replaced at its
    own boundary — the edge module writes into the working copy the running
    check reads, so no git repository is made — and both outcomes are read
    off the record the page reads, and off the door that carries the record
    on."""
    import edge_check_list
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup
    monkeypatch.setattr(mind_rename, 'RENAME_DIR', root / 'rename-operations')
    monkeypatch.setattr(mind_rename, 'TRANSPORT', transport)
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    refused = ("The edge check's list was not updated: the edge working copy is on branch "
               "feat/something, but the check reads its list from branch master")
    monkeypatch.setattr(edge_check_list, 'update',
                        lambda old, new, operation_id='': ('not-updated', refused))
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})
    assert response.status_code == 202, response.text
    operation = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))
    assert operation['status'] == 'success'
    assert 'on branch feat/something' in operation['detail']

    # A redo that fails for a new reason carries the new reason and never the
    # old one: the page says what the step now says.
    monkeypatch.setattr(edge_check_list, 'update',
                        lambda old, new, operation_id='': ('not-updated',
                                                           "The edge check's list was not updated: the list carries changes of its own"))
    failed = testing.run(mind_rename.advance(operation['operation_id'], 'a-sign-in-key'))
    assert 'carries changes of its own' in failed['detail']
    assert 'on branch feat/something' not in failed['detail']

    # The door: asking for the rename the Mind already carries — while its
    # record still says the list was not updated — kicks the record, so the
    # redo is reachable from the page's own form.
    kicked = []
    monkeypatch.setattr(mind_rename, 'kick', lambda operation_id, key: kicked.append(operation_id))
    carried = testing.run(mind_rename.request_rename(ident, 'renamed', {'username': 'daniel'},
                                                     'a-sign-in-key'))
    assert carried['operation_id'] == operation['operation_id']
    assert kicked == [operation['operation_id']]

    # The cause is put right and the record is carried on again: the redo
    # puts the list right, and the page's text no longer says it was not
    # updated — the reason is off the record and off the page's text.
    monkeypatch.setattr(edge_check_list, 'update', lambda old, new, operation_id='': ('updated', ''))
    redone = testing.run(mind_rename.advance(operation['operation_id'], 'a-sign-in-key'))
    record = mind_rename.load(operation['operation_id'])
    assert record['edge_list'] == 'updated'
    assert 'edge_list_note' not in record
    assert 'edge_list_note' not in redone
    assert 'was not updated' not in redone['detail']
    assert mind_rename.load(operation['operation_id'])['detail'] == redone['detail']


def test_a_start_file_copy_the_tools_could_not_remove_after_a_rename_is_said_on_the_page_record(
        rename_setup, monkeypatch):
    import mind_rename
    admin, ident, root, transport, state, _ = rename_setup

    def respond(request):
        answer = transport.handler(request)
        if request.url.path.endswith('/confirm'):
            return httpx.Response(200, json={'stage': 'committed',
                                             'leftover': 'The copies of the start files could not be removed from /x/start-files: Permission denied'})
        return answer
    monkeypatch.setattr(mind_rename, 'TRANSPORT', httpx.MockTransport(respond))
    monkeypatch.setattr(mind_rename, 'kick', lambda *args: None)
    response = admin.post(f'/api/minds/{ident}/rename', json={'name': 'renamed'})

    result = testing.run(mind_rename.advance(response.json()['operation_id'], 'a-sign-in-key'))

    assert result['status'] == 'success'
    assert 'Permission denied' in result['detail'] and '/x/start-files' in result['detail']
    assert admin.get(f'/api/minds/{ident}/rename').json()['detail'] == result['detail']
