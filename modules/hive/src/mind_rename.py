"""Owner-requested full rename, with durable host/database reconciliation."""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
from pathlib import Path
import re
import time
import uuid

import httpx
from hive_data import core
from starlette.responses import JSONResponse

import configuration_data
import holder_credentials
import mind_mounts
import mind_creation
import mind_key_files
import mind_runtime
from fastapi import HTTPException
import provider_data

RENAME_DIR = Path(os.getenv('HIVE_MIND_RENAMES_DIR', '/data/mind-renames'))
TRANSPORT = None  # HTTP boundary, overridden only by isolated tests
_REQUEST_LOCK = asyncio.Lock()
_TASKS = {}
_STEP_LOCKS = {}
FINAL = {'success', 'failed', 'cancelled'}


class RenameServiceError(ValueError):
    def __init__(self, status, cause=''):
        super().__init__(cause or f'Rename service refused the operation (HTTP {status})')
        self.status = status


class EditGate:
    """After ownership authorization, reserve a pending Mind against edits."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        parts = scope.get('path', '').strip('/').split('/')
        if (scope.get('type') == 'http' and scope.get('method') in ('POST', 'PUT', 'PATCH', 'DELETE')
                and len(parts) > 3 and parts[:2] == ['api', 'minds'] and parts[3] != 'rename'):
            row = await core.get_mind_by_id_or_name(parts[2])
            operation = latest(row['mind_id']) if row else None
            if operation and operation['status'] not in FINAL:
                return await JSONResponse({'detail': 'Wait for this Mind’s rename to finish before editing it'}, status_code=409)(scope, receive, send)
        await self.app(scope, receive, send)


def _path(operation_id):
    return RENAME_DIR / (str(uuid.UUID(operation_id)) + '.json')


def save(operation):
    RENAME_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _path(operation['operation_id'])
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(operation, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def load(operation_id):
    return json.loads(_path(operation_id).read_text())


def latest(mind_id):
    records = [json.loads(path.read_text()) for path in RENAME_DIR.glob('*.json')]
    records = [row for row in records if row['mind_id'] == mind_id]
    return max(records, key=lambda row: row['created_at']) if records else None


def owner_of_record(row):
    """The owner a rename record names, read the one way the gate reads a
    registry owner (finding 6 of story 1046): trimmed and lowercased by
    `auth.normalize_username`, so a record carrying another case still meets the
    same person the gate lets through. None when the record names no owner."""
    import auth
    return auth.normalize_username(str(row.get('owner') or '')) or None


async def lookup(key, user):
    """The newest rename of the mind the page's address names (its id or its
    name). A mind that is in the registry is found there and answers by its id
    only, so a different mind that now carries a name an earlier mind held never
    shows that mind's rename. Only when the registry has nothing under the
    address (it is mid-change) is the record asked, by the names it holds, and
    then only for its owner or an administrator."""
    row = await core.get_mind_by_id_or_name(key)
    if row:
        return latest(row['mind_id'])
    import auth
    records = [json.loads(path.read_text()) for path in RENAME_DIR.glob('*.json')]
    allowed = bool(user.get('is_admin')) if user else False
    # The record's owner is read the way the gate reads the registry's owner, so
    # a record carrying another case cannot let the gate through and then answer
    # "none" here (finding 6 of story 1046).
    person = auth.normalize_username(str(user.get('username') if user else ''))
    records = [r for r in records if key in (r['mind_id'], r.get('old'), r.get('new'))
               and (allowed or (person and owner_of_record(r) == person))]
    return max(records, key=lambda r: r['created_at']) if records else None


def owner_of_pending(key):
    """Who owns the mind whose rename is under way and is addressed by `key` (its
    id, its old name or its new name), or None when no unfinished rename names
    it. The gate asks this only when the registry has nothing under the address,
    which is how a mind looks while it is being moved; it answers with the owner
    and the gate still compares that owner with the person asking."""
    for path in RENAME_DIR.glob('*.json'):
        row = json.loads(path.read_text())
        if row['status'] not in FINAL and key in (row['mind_id'], row.get('old'), row.get('new')):
            return owner_of_record(row)
    return None


def reserved(name):
    return any(row['status'] not in FINAL and name in (row['old'], row['new'])
               for row in (json.loads(path.read_text()) for path in RENAME_DIR.glob('*.json')))


def public(operation):
    return {key: operation[key] for key in ('operation_id', 'mind_id', 'old', 'new', 'status', 'detail', 'hitl_request_id', 'key_folder_note', 'edge_list_note') if key in operation}


def _words(exc):
    """Why something failed, in a sentence a person can read: the text of the
    error, never a credential (nothing here ever puts one in an error). The
    stops and whitespace that end it are taken off whole, so a text of
    "failed. ..." does not leave a stray space and a stop inside the
    parenthesis (PR 508 review, Nit 4)."""
    text = _without_the_stop(exc)
    return text if text else type(exc).__name__


def _without_the_stop(text):
    """`text` with the full stops and whitespace that end it taken off, for a
    join that puts one back (story 1089). The ideographic and fullwidth full
    stops are full stops here too, so a reason of only those says nothing and
    falls back like a reason of ASCII stops (PR 508 re-review, Nit 7). A full
    stop that ends a path is the path's own, not punctuation, and stays with
    it — at most one of them, so a doubled stop after a path or a slash-bearing
    word cannot survive (PR 508 review, Nit 2; re-review, Minor 2)."""
    text = str(text).strip()
    if re.search(r'/\S*[.．。]\Z', text):
        return re.sub(r'[.．。]+\Z', '.', text)
    return re.sub(r'[.．。\s]+\Z', '', text)


def _sentences(*fragments):
    """The fragments as the sentences of one passage: each ends with exactly
    one full stop — a fragment's own are not kept and one is put back — so no
    sentence the undo shows ever ends with two (story 1089). A fragment that
    already ends with a mark that closes the sentence — a question, an
    exclamation, a colon, a semicolon, an ellipsis, or a full stop, in its
    ASCII or fullwidth form — takes no stop after it (PR 508 review, Nit 1;
    re-review, Nit 5). An empty fragment is left out."""
    out = [_without_the_stop(fragment) for fragment in fragments]
    return ' '.join(text + ('' if _closes_the_sentence(text) else '.') for text in out if text)


def _closes_the_sentence(text):
    """Whether `text` already ends with a mark that closes the sentence, in its
    ASCII or fullwidth form, so a join puts no full stop after it (PR 508
    review, Nit 1; re-review, Nit 5)."""
    return re.search(r'[.?!:;…．？！：；。]\Z', text) is not None


def _key_names(name):
    return (('key', False), ('inference-key', True))


def prepare_key_folder(new):
    """The destination's key folder must be clear before a rename is accepted.

    A failed try can leave an empty folder under the new name (Docker makes
    one, owned by root, when a container is started with a mount that is not
    there). An empty one is removed; one with anything in it, or one that
    cannot be removed, refuses the rename with the reason, and nothing has been
    changed. The caller makes no change before this answers."""
    if not mind_key_files.configured():
        return
    folder = mind_key_files.folder(new)
    if not os.path.lexists(folder):
        return
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f'{folder} is in the way of the new name and is not a folder; remove it on the host, then try again')
    try:
        entries = list(folder.iterdir())
    except OSError as exc:
        raise ValueError(f'The key folder {folder} left from an earlier try could not be looked into ({_words(exc)}); remove it on the host, then try again') from None
    if entries:
        raise ValueError(f'A key folder named {new} already exists and is not empty, so this name is taken by something else; choose another name')
    try:
        folder.rmdir()
    except OSError as exc:
        raise ValueError(f'An empty key folder for {new}, left from an earlier try, could not be removed ({_words(exc)}); remove {folder} on the host, then try again') from None


def copy_key_folder(operation):
    """Give the renamed mind its key where its new compose line looks for it.

    This console holds the key root and the tools service does not, so the
    copy is made here, with the key's own owner and modes (`mind_key_files`),
    before the tools stop the original. The original stays where it is until
    the rename is committed, so the original mind can always be started again.
    Returns whether a folder was made."""
    old, new = operation['old'], operation['new']
    if not mind_key_files.configured() or old not in mind_key_files.names():
        return False
    made = False
    try:
        for name, inference in _key_names(old):
            value = mind_key_files.read(old, inference=inference)
            if value:
                mind_key_files.write(new, value, inference=inference)
                made = True
    except mind_key_files.KeyFileError as exc:
        remove_new_key_folder(operation, made_here=True)
        raise ValueError(f'This mind\'s key could not be copied to the new name: {_words(exc)}') from None
    return made


def remove_new_key_folder(operation, made_here=False):
    """Take the copy away again when the rename is undone. Only a folder this
    rename made is removed."""
    if not (made_here or operation.get('key_folder') in ('copying', 'copied')):
        return
    mind_key_files.remove(operation['new'])
    if os.path.lexists(mind_key_files.folder(operation['new'])):
        raise ValueError(f'The new name\'s key folder could not be removed from {mind_key_files.folder(operation["new"])}')


def finish_key_folder(operation):
    """A rename that is committed: the mind runs from its copy, so the old key
    folder is a key nothing mounts. It is removed here, wherever the rename is
    seen to be committed (the step itself, or a later recovery after the site
    stopped), and when it cannot be removed the record says so and where the
    folder is, so the page shows it. Safe to run again."""
    if operation.get('key_folder') not in ('copying', 'copied'):
        return
    old = operation['old']
    try:
        mind_key_files.remove(old)
        leftover = os.path.lexists(mind_key_files.folder(old))
        problem = 'it is still there after the removal' if leftover else ''
    except Exception as exc:  # noqa: BLE001 - said in the record, never fatal to a finished rename
        leftover, problem = True, _words(exc)
    if leftover:
        operation['key_folder_note'] = (f'The old key folder {mind_key_files.folder(old)} could not be removed '
                                        f'({problem}); it holds a copy of this mind\'s key, remove it on the host')
    else:
        operation['key_folder'] = 'moved'
        operation.pop('key_folder_note', None)


def _renamed_detail(operation):
    notes = [operation.get(name) for name in ('key_folder_note', 'edge_list_note', 'start_copies_note', 'old_name_note')
             if operation.get(name)]
    return 'Renamed. Everything else was preserved' + ''.join(f'. {note}' for note in notes)


#: The edge list states that are settled: the list is as true as this install
#: can make it, or the install keeps no working copy at all. A rename whose
#: step settled is never done twice; one whose step could not finish is
#: redone when its record is next carried on (story 1056 review, minor 1).
_EDGE_LIST_SETTLED = ('updated', 'updated-uncommitted', 'off', 'nothing')


def _note_edge_list(operation):
    """The edge check's list follows a committed rename: the rows of the
    edge repository's list that place this Mind's folder under the hive
    folder are rewritten in the edge working copy the install names
    (`HIVE_EDGE_WORKING_COPY`) and committed there, so the check for
    out-of-date copies reads the Mind's files under its new folder with
    nobody editing the list (story 1056). What could not be done is said on
    the record, never silent (feature 1093); a rename whose step settled is
    never done twice, and one whose step recorded `not-updated` is redone
    when its record is next carried on, so a cause put right later — the
    working copy put on the branch the check reads, the list's own changes
    committed or discarded — puts the rows right without a hand edit of the
    list. The note is the step's latest word: a retry that puts the list
    right takes the old note off the record."""
    if operation.get('edge_list') in _EDGE_LIST_SETTLED:
        return
    try:
        # The import is inside the guard: a step whose module cannot even be
        # imported is said on the record like every other failure, never
        # loose an unobserved task that leaves the record at confirming.
        import edge_check_list
        state, note = edge_check_list.update(operation['old'], operation['new'],
                                             operation.get('operation_id', ''))
    except Exception as exc:  # noqa: BLE001 - said in the record, never fatal to a finished rename
        state, note = 'not-updated', f'The edge check\'s list was not updated ({_words(exc)})'
    operation['edge_list'] = state
    if note:
        operation['edge_list_note'] = note
    else:
        operation.pop('edge_list_note', None)


def _note_start_copies(operation, tools):
    """The tools could not remove the copies of the start files they kept for
    the undo (hook and settings files, no key): said on the page of a rename
    that succeeded, where a person sees it."""
    if tools.get('leftover'):
        operation['start_copies_note'] = str(tools['leftover']) + '; remove them on the host'
    if tools.get('old_name_left'):
        operation['old_name_note'] = ('These files still name the old folder and are not text, so they were not '
                                      'rewritten (they are the harness\'s own diagnostic logs): '
                                      + ', '.join(str(p) for p in tools['old_name_left']))


async def _request(method, url, headers, body=None, params=None, timeout=15):
    try:
        async with httpx.AsyncClient(transport=TRANSPORT, timeout=timeout, follow_redirects=False) as client:
            response = await client.request(method, url, headers=headers, json=body, params=params)
        if response.status_code not in (200, 201, 202):
            cause = ''
            if response.status_code == 503:
                # The tools say in plain words why they cannot rename (an image built without
                # what it needs); the person at the page is told that, not a bare number.
                try:
                    cause = str(response.json().get('error') or '')
                except (ValueError, AttributeError):
                    cause = ''
            raise RenameServiceError(response.status_code, cause)
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError('Rename service returned an invalid result')
        return result
    except (httpx.HTTPError, json.JSONDecodeError):
        raise ValueError('A rename service could not be reached; the operation can be recovered') from None


#: The tools hold a call that needs a person's yes open for up to 110
#: seconds (HITL_WAIT_SECONDS), so a call that may be held is waited on a
#: little longer than that.
HELD_CALL_TIMEOUT = 310


async def _tools(operation, method, key, suffix=''):
    import main
    base = main._hive_tools_base_url().rstrip('/')
    url = f'{base}/docker/mind-renames/{operation["operation_id"]}{suffix}'
    return await _request(method, url, _headers(key), params={'path': operation['project_path']},
                          timeout=HELD_CALL_TIMEOUT if suffix == '/authorize' else 180)


def _headers(key):
    """The bearer for a step of a rename: the sign-in key of the person whose
    click is making this step, which is passed down and never kept (feature
    834, story 913). The record of the rename holds the person's name, never
    a key. No key came with the click: the step waits."""
    if not key:
        raise ValueError('A rename is only carried on with the key that comes with a person\'s click')
    return {'Authorization': 'Bearer ' + key}


async def _broker(operation, action, key):
    service = holder_credentials.SERVICES['comms']
    headers = _headers(key)
    return await _request('POST', f'{service.url().rstrip("/")}/broker/minds/{operation["mind_id"]}/rename/{action}',
                          headers, {'operation_id': operation['operation_id']})


async def _runtime(operation, name):
    """Verify actual runtime identity before committing or releasing recovery."""
    target = f'http://{name}:8420'
    # The registry still names the mind by its old name until the rename is
    # committed, so no row claims the new address yet: the mind's own key is
    # looked up by the names it is known by, not by the address.
    key = None
    for known in (operation['old'], operation['new']):
        key = await asyncio.to_thread(configuration_data.key_held_for, known)
        if key:
            break
    if not key:
        raise ValueError('This Mind’s runtime credential could not be read')
    headers = {'Authorization': f'Bearer {key}'}
    for attempt in range(30):
        try:
            result = await _request('GET', target + '/runtime', headers)
        except ValueError:
            if attempt == 29:
                raise
            await asyncio.sleep(0.5)
            continue
        configuration = result.get('configuration', {})
        if configuration.get('mind_id') != operation['mind_id'] or configuration.get('name') != name:
            raise ValueError('The restarted runtime does not have this Mind’s expected identity')
        return configuration


async def request_rename(mind_id, new, user, key):
    new = str(new or '').strip().lower()
    if not re.fullmatch(r'[a-z][a-z0-9-]{1,31}', new):
        raise ValueError('Name must be 2 to 32 lowercase letters, numbers, or hyphens')
    async with _REQUEST_LOCK:
        row = await core.get_mind(mind_id)
        if not row:
            raise ValueError('Mind not found')
        existing = latest(mind_id)
        if existing and existing['status'] == 'success' and existing['new'] == new and row['name'] == new:
            # Asking for the rename this Mind already carries is how its
            # record is carried on again: a finished rename whose edge list
            # step could not finish is redone here when the cause has been
            # put right (story 1056 review, minor 1). The step runs in the
            # background, as every kick does; the record answers now and the
            # note is its latest word on the next ask.
            if existing.get('edge_list') == 'not-updated':
                kick(existing['operation_id'], key)
            return public(existing)
        if existing and existing['status'] not in FINAL:
            if existing['new'] != new:
                raise ValueError('This Mind already has a pending rename')
            kick(existing['operation_id'], key)
            return public(existing)
        if reserved(new) or reserved(row['name']):
            raise ValueError('This name is reserved by another rename')
        if mind_creation.is_open(new) or mind_creation.is_open(row['name']):
            raise ValueError('Finish this name’s pending creation before renaming')
        await core.preflight_mind_rename(mind_id, row['name'], new)
        if not configuration_data.internal_mind_exists(row['name']):
            raise ValueError('Rename is available for Minds running in this Hive’s local stack')
        if os.getenv('MIND_COMPOSE_TARGETS'):
            raise ValueError('Rename requires a Mind managed by this Hive’s local stack')
        if await asyncio.to_thread(configuration_data.name_is_a_host_already, new):
            raise ValueError('That name already addresses another host on the Hive network')
        await asyncio.to_thread(prepare_key_folder, new)
        operation = {'operation_id': str(uuid.uuid4()), 'mind_id': mind_id,
                     'old': row['name'], 'new': new, 'owner': row['owner'],
                     'requester': user['username'], 'created_at': time.time(),
                     'project_path': mind_mounts.hive_mind_project_path(),
                     'status': 'reserving', 'detail': 'Checking the rename prerequisites'}
        # Refuse unsupported gateway versions before touching any live state.
        service = holder_credentials.SERVICES['comms']
        capabilities = await _request('GET', service.url().rstrip('/') + '/broker/minds/rename/capabilities',
                                      _headers(key))
        if capabilities.get('version') != 1:
            raise ValueError('The gateway needs rename support before this Mind can be renamed')
        import main
        save(operation)
        try:
            await _request('POST', main._hive_tools_base_url().rstrip('/') + '/docker/mind-renames/reserve',
                           _headers(key), {name: operation[name] for name in ('operation_id', 'mind_id', 'old', 'new')},
                           {'path': operation['project_path']})
        except ValueError:
            await _recover(operation, 'The rename reservation could not finish', key)
            raise
        kick(operation['operation_id'], key)
        return public(operation)


def _reason(tools):
    """What the tools recorded as the cause of a failed step, in their words
    (a sentence this service wrote or the system's error text; never Docker's
    output, which the tools do not relay)."""
    parts = []
    if tools.get('failure'):
        parts.append(str(tools['failure']))
    if tools.get('leftover'):
        parts.append(str(tools['leftover']))
    if tools.get('left_alone'):
        # Finding 2 of story 1046: these are reached through a link out of the
        # mind's folder, so the undo does not change them and they may still
        # carry the new folder's name. Saying they were left as they were is the
        # opposite of what happened to a file shared between minds. An entry
        # that is empty or nothing but full stops says nothing either, so it is
        # left out rather than leaving the colon dangling over nothing (PR 508
        # review, Minor 1). The join takes the same stripped value the filter
        # kept, so an entry's stops cannot survive into the list the filter
        # never saw (PR 508 re-review, Nit 6).
        alone = [t for t in (_without_the_stop(p) for p in tools['left_alone']) if t]
        if alone:
            parts.append('These are reached through a link out of the mind\'s own folder, so the undo does not '
                         'change them; they may carry the new folder\'s name and must be put right by hand: '
                         + ', '.join(alone))
    if tools.get('problems'):
        # The same rule as the reason itself: an entry that is empty or nothing
        # but full stops says nothing, and is left out rather than leaving
        # "Undoing it:." on the page (PR 508 review, Minor 1).
        undoing = [t for t in (_without_the_stop(p) for p in tools['problems']) if t]
        if undoing:
            parts.append('Undoing it: ' + '; '.join(undoing))
    return _sentences(*parts)


async def _recover(operation, detail, key, why=''):
    """Undo a rename that did not finish and say, in the record the page shows,
    what failed and why. `why` is what the caller knows; the tools' own record
    of the failure is added when it is there. Nothing is dropped quietly: a
    reason that could not be found is said as that."""
    operation.update(status='recovering', detail=_sentences(detail, why))
    save(operation)
    try:
        try:
            tools = await _tools(operation, 'GET', key)
        except RenameServiceError as exc:
            if exc.status == 404 and not operation.get('gate_prepared'):
                operation.update(status='failed', detail=_sentences(detail, why, 'The original Mind was unchanged'))
                save(operation)
                return public(operation)
            raise
        said = _reason(tools)
        if said:
            why = _sentences(why, said)
        if tools['stage'] == 'committed':
            # Confirmation landed before the website lost its response. This
            # is a completed rename, never a reason to undo somebody’s Mind.
            row = await core.get_mind(operation['mind_id'])
            if row['name'] != operation['new']:
                raise ValueError('The confirmed host rename disagrees with the registry')
            await _broker(operation, 'release', key)
            await asyncio.to_thread(finish_key_folder, operation)
            # The list the edge check reads follows the rename wherever it is
            # seen to be committed, the step or a later recovery after the
            # site stopped (story 1056).
            await asyncio.to_thread(_note_edge_list, operation)
            _note_start_copies(operation, tools)
            operation.update(status='success', detail=_renamed_detail(operation))
        else:
            row = await core.get_mind(operation['mind_id'])
            if row['name'] == operation['new']:
                async with provider_data._LOCK:
                    await core.rename_mind(operation['mind_id'], operation['new'], operation['old'])
            undone = await _tools(operation, 'POST', key, '/rollback')
            # What the undo itself found (the renamed container's state, kept
            # before it was removed) is part of the reason.
            more = _reason(undone)
            if more and more not in why:
                why = _sentences(why, more)
            if tools['stage'] not in ('reserved', 'authorized', 'cancelled'):
                await _runtime(operation, operation['old'])
            await asyncio.to_thread(remove_new_key_folder, operation)
            operation.pop('key_folder', None)
            await _broker(operation, 'release', key)
            # The fallback is chosen on the text the record will show: a
            # reason that is nothing but full stops says no reason, and the
            # record says so rather than staying silent (story 1089).
            reason = _without_the_stop(why) or 'No reason was recorded; the tools\' record of this rename has none'
            operation.update(status='failed', detail=_sentences(detail, reason, 'The original Mind was restored and is running'))
    except (ValueError, OSError, KeyError) as exc:
        # The same rule at the join: a reason that is nothing but full stops
        # is no reason, and the text says so rather than leaving the colon
        # dangling over nothing (story 1089).
        reason = _without_the_stop(why)
        operation.update(status='recovery_required',
                         detail=_sentences('Rename recovery is pending (' + _words(exc) + ')',
                                           'It failed because: ' + reason if reason else '',
                                           'The Mind remains protected; retry recovery from this page'))
    save(operation)
    return public(operation)


async def advance(operation_id, key):
    """One resumable step, with the sign-in key of the person whose click it is
    (passed down for this step and kept nowhere). Host status resolves lost
    responses and restarts. A step that cannot finish leaves the rename waiting
    for the next click of the person who asked for it, or of an administrator."""
    async with _STEP_LOCKS.setdefault(operation_id, asyncio.Lock()):
        operation = load(operation_id)
        if operation['status'] in FINAL:
            # A rename whose edge list step could not finish is redone when
            # its record is next carried on — asking for the rename it
            # already carries, or its recovery kick: the cause is put right
            # by hand and the step runs again, rather than the rows staying
            # on the old folder for good (story 1056 review, minor 1).
            if (operation['status'] == 'success'
                    and operation.get('edge_list') == 'not-updated'):
                await asyncio.to_thread(_note_edge_list, operation)
                # The redo's own word is the record's latest, and the page
                # shows `detail`: it is recomputed from the step's new state
                # and note, so a retry that put the list right takes the old
                # reason off the page's text and a retry that failed for a
                # new reason carries the new one (story 1056 re-review,
                # major 3).
                operation['detail'] = _renamed_detail(operation)
                save(operation)
            return public(operation)
        if operation['status'] in ('recovering', 'recovery_required'):
            return await _recover(operation, 'The rename could not finish', key)
        try:
            tools = await _tools(operation, 'GET', key)
            stage = tools['stage']
            if stage == 'reserved':
                if not operation.get('hitl_request_id'):
                    # The tools hold this call open until a person approves it
                    # (or answer no on denial or no answer in time).
                    operation.update(status='waiting_approval',
                                     detail='Approve this Mind’s rename in Hive Tools')
                    save(operation)
                    try:
                        result = await _tools(operation, 'POST', key, '/authorize')
                    except RenameServiceError as exc:
                        if exc.status in (403, 408):
                            return await _recover(operation, 'The rename was not approved', key)
                        raise
                    if result.get('hitl_request_id'):
                        operation.update(hitl_request_id=result['hitl_request_id'], status='waiting_approval',
                                         detail='Approve this Mind’s rename in Hive Tools')
                        import console_access
                        await console_access.record_operation(operation['hitl_request_id'], operation['requester'])
                        save(operation)
                        return public(operation)
                    stage = result.get('stage', stage)
                else:
                    import main
                    result = await _request('GET', main._hive_tools_base_url().rstrip('/') + '/hitl/' + operation['hitl_request_id'], _headers(key))
                    if result.get('status') in ('denied', 'expired'):
                        return await _recover(operation, 'The rename was not approved', key)
                    return public(operation)
            if stage == 'authorized':
                prepared = await _broker(operation, 'prepare', key)
                if prepared.get('status') != 'prepared':
                    operation.update(status='waiting_idle', detail=prepared.get('detail') or 'Waiting for this Mind to become idle')
                    save(operation)
                    return public(operation)
                operation.update(status='transitioning', detail='Moving this Mind and restarting its runtime')
                operation['gate_prepared'] = True
                save(operation)
                if operation.get('key_folder') not in ('copying', 'copied'):
                    # Recorded before the copy is made: a stop in between is
                    # then undone or finished, never forgotten.
                    operation['key_folder'] = 'copying'
                    save(operation)
                    if await asyncio.to_thread(copy_key_folder, operation):
                        operation['key_folder'] = 'copied'
                    else:
                        operation.pop('key_folder')
                    save(operation)
                tools = await _tools(operation, 'POST', key, '/continue')
                stage = tools['stage']
            if stage == 'running':
                await _runtime(operation, operation['new'])
                operation.update(status='committing', detail='Preserving this Mind’s identity and references')
                save(operation)
                async with provider_data._LOCK:
                    await core.rename_mind(operation['mind_id'], operation['old'], operation['new'])
                operation.update(status='confirming', detail='Verifying the completed rename')
                save(operation)
                _note_start_copies(operation, await _tools(operation, 'POST', key, '/confirm'))
                stage = 'committed'
            if stage == 'committed':
                row = await core.get_mind(operation['mind_id'])
                if row['name'] != operation['new']:
                    raise ValueError('The renamed runtime disagrees with the registry')
                await _broker(operation, 'release', key)
                await asyncio.to_thread(finish_key_folder, operation)
                # The edge check's list follows the committed rename too,
                # here or in the recovery that finds it committed (story 1056).
                await asyncio.to_thread(_note_edge_list, operation)
                # The site may have stopped after the confirm landed: a copy
                # the tools could not remove is said here too, never silent
                # (finding 1 of story 1046; the same call the confirm path
                # makes and `_recover` makes).
                _note_start_copies(operation, tools)
                operation.update(status='success', detail=_renamed_detail(operation))
                save(operation)
                return public(operation)
            return await _recover(operation, 'The host transition was interrupted', key)
        except (ValueError, OSError, KeyError) as exc:
            return await _recover(operation, 'The rename could not finish', key, _words(exc))


def waits_for(operation):
    """The person a rename waits for: who asked for it (a name on the record,
    never a key)."""
    return str(operation.get('requester') or '')


def waiting(person, is_admin):
    """The renames not yet finished that wait for this person: the ones they
    asked for, or every one for an administrator."""
    found = []
    for path in sorted(RENAME_DIR.glob('*.json')):
        operation = json.loads(path.read_text())
        if operation['status'] not in FINAL and (is_admin or waits_for(operation) == person):
            found.append(operation)
    return found


def kick(operation_id, key):
    """Carry one step of this rename on, in the background, with the key that
    came with this click. The step holds the key only until it ends; the
    rename is then waiting for the next click. A step already under way is
    left to finish."""
    if operation_id in _TASKS and not _TASKS[operation_id].done():
        return
    task = asyncio.create_task(advance(operation_id, key))
    _TASKS[operation_id] = task
    task.add_done_callback(lambda done: _TASKS.pop(operation_id, None))


async def cancel(operation_id, key):
    async with _STEP_LOCKS.setdefault(operation_id, asyncio.Lock()):
        operation = load(operation_id)
        if operation['status'] not in ('reserving', 'waiting_approval', 'waiting_idle'):
            raise ValueError('This rename has already progressed; use its recovery status')
        result = await _recover(operation, 'The rename was cancelled', key)
        if result['status'] == 'failed':
            operation = load(operation_id)
            operation['status'] = 'cancelled'
            save(operation)
            return public(operation)
        return result


async def stop():
    tasks = list(_TASKS.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
