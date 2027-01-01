"""One approved, recoverable host transition; no whole-stack Docker commands."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import yaml
from hive_data import access, core

import store
from auth_api import bearer_value
from auth_api import require_api_token_or_person as require_api_token
from tools.docker_ops import docker_mutate_gate
from tools import rename_names

router = APIRouter(prefix='/docker/mind-renames', tags=['docker'])


async def _calls_the_mind_their_own(request: Request, mind: str) -> bool:
    """Whether this caller owns the Mind whose rename is being reserved:
    the person it belongs to, or an administrator; a mind's key, a mind of
    the same owner or an administrator's. Any valid key used to reserve any
    Mind's rename (review 887, minor), and a Mind with no owner in the
    registry is nobody's to reserve."""
    owner = await store.mind_owner(mind)
    if not owner:
        return False
    header = request.headers.get("Authorization", "")
    key = (await access.key_for(bearer_value(header))
           if header.startswith("Bearer ") else None)
    if key is None or not key.holder:
        return False
    if key.role == access.USER_KEY:
        return (str(key.username).strip().lower() == owner
                or await access.person_is_administrator(key.username))
    caller_owner = await store.mind_owner(str(key.holder))
    return (caller_owner == owner
            or await access.person_is_administrator(str(caller_owner or "")))


def _name(value):
    if not re.fullmatch(r'[a-z][a-z0-9-]{1,31}', value):
        raise ValueError('Invalid Mind name')
    return value


def _directory(root: Path, operation_id: str) -> Path:
    if not re.fullmatch(r'[A-Za-z0-9-]{1,100}', operation_id):
        raise ValueError('Invalid operation ID')
    result = root / 'updates' / 'mind-renames' / operation_id
    if not result.resolve().is_relative_to(root.resolve()) or result.is_symlink():
        raise ValueError('Invalid operation directory')
    return result


def save(root, operation):
    directory = _directory(root, operation['operation_id'])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / 'operation.json'
    temporary = directory / 'operation.tmp'
    with temporary.open('w') as stream:
        json.dump(operation, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def load(root, operation_id):
    return json.loads((_directory(root, operation_id) / 'operation.json').read_text())


def _variables(old, new):
    """Every variable a mind's compose names by the mind: its one key, the
    bot's own credential, the older per-service spellings and the
    `<NAME>_PROXY_KEY` one some hand-kept minds use."""
    stem_old, stem_new = old.replace('-', '_').upper(), new.replace('-', '_').upper()
    names = {f'{prefix}_TOKEN_{stem_old}': f'{prefix}_TOKEN_{stem_new}'
             for prefix in ('COMMS', 'LUCENT', 'PROXY', 'TOOLS')}
    names[f'MIND_KEY_{stem_old}'] = f'MIND_KEY_{stem_new}'
    names[f'PROACTIVE_TOKEN_{stem_old}'] = f'PROACTIVE_TOKEN_{stem_new}'
    if stem_old not in ('MIND', 'SERVICE'):  # those spellings are the install's own keys
        names[f'{stem_old}_PROXY_KEY'] = f'{stem_new}_PROXY_KEY'
    return names


def reserve(root, operation_id, mind_id, old, new, caller):
    root = Path(root)
    _name(old), _name(new)
    directory = _directory(root, operation_id)
    if (directory / 'operation.json').exists():
        existing = load(root, operation_id)
        if any(existing[key] != value for key, value in
               (('old', old), ('new', new), ('mind_id', mind_id), ('caller', caller))):
            raise ValueError('This operation belongs to another rename')
        return existing
    source, target = root / 'minds' / old, root / 'minds' / new
    if source.is_symlink() or not source.is_dir() or not source.resolve().is_relative_to(root.resolve()):
        raise ValueError('This Mind has no supported local runtime')
    if os.path.lexists(target):
        raise ValueError('The destination folder already exists')
    for relative in ('runtime.yaml', 'container/compose.yaml'):
        if not (source / relative).resolve().is_relative_to(source.resolve()):
            raise ValueError('The runtime configuration leaves this Mind’s folder')
    runtime = yaml.safe_load((source / 'runtime.yaml').read_text())
    if runtime.get('mind_id') != mind_id or runtime.get('name') != old:
        raise ValueError('The local runtime does not match this Mind')
    document = yaml.safe_load((source / 'container' / 'compose.yaml').read_text())
    if set(document.get('services', {})) != {old}:
        raise ValueError('This Mind does not have its own Compose fragment')
    env = (root / '.env').read_text()
    for key in _variables(old, new).values():
        if re.search(r'^\s*(?:export\s+)?' + re.escape(key) + r'\s*=', env, re.M):
            raise ValueError('The destination credential variable is occupied')
    stack = (root / 'docker-compose.yml').read_text()
    if f'minds/{old}/container/compose.yaml' not in stack:
        raise ValueError('This Mind is not included in this host’s stack')
    for path in (root / 'updates' / 'mind-renames').glob('*/operation.json'):
        existing = json.loads(path.read_text())
        if existing.get('stage') not in ('committed', 'rolled_back', 'cancelled') and {old, new} & {existing['old'], existing['new']}:
            raise ValueError('A pending rename already reserves this name')
    operation = {'operation_id': operation_id, 'mind_id': mind_id, 'old': old,
                 'new': new, 'caller': caller, 'stage': 'reserved'}
    save(root, operation)
    return operation


@contextlib.contextmanager
def locked(root, operation_id):
    directory = _directory(root, operation_id)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / 'lock').open('w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _patch_environment(root, old, new):
    path = root / '.env'
    mapping = _variables(old, new)
    text = path.read_text()
    for source, target in mapping.items():
        text = re.sub(r'^(\s*(?:export\s+)?)' + re.escape(source) + r'(\s*=)',
                      lambda match: match[1] + target + match[2], text, flags=re.M)
    # This file is individually bind-mounted into Hive. Keep its inode.
    with path.open('r+') as stream:
        stream.write(text)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def _patch_stack(root, old, new):
    path = root / 'docker-compose.yml'
    text = path.read_text().replace(f'minds/{old}/container/compose.yaml', f'minds/{new}/container/compose.yaml')
    with path.open('r+') as stream:
        stream.write(text)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def _write_compose(root, name, content):
    """Keep root-owned deployment files protected from the Mind itself.

    A scaffold's Compose directory is root-owned. Tools' app user must not
    chown it to the Mind's UID to edit it. A short-lived helper uses this
    Tools image, no network/socket, and one exact file mount. The content
    goes over stdin, never command-line arguments or container metadata.
    """
    path = root / 'minds' / _name(name) / 'container' / 'compose.yaml'
    if not path.resolve().is_relative_to((root / 'minds' / name).resolve()):
        raise ValueError('The deployment file leaves this Mind’s folder')
    try:
        path.write_text(content)
    except PermissionError:
        image = os.environ.get('HIVE_RENAME_HELPER_IMAGE') or json.loads(_docker(root, ['inspect', 'hive-tools']))[0]['Image']
        script = 'import sys; p="/target"; f=open(p,"r+"); f.write(sys.stdin.read()); f.truncate(); f.flush(); import os; os.fsync(f.fileno()); f.close()'
        result = subprocess.run(['docker', 'run', '--rm', '-i', '--user', '0', '--network', 'none',
                                 '--entrypoint', '/opt/venv/bin/python', '--mount', f'type=bind,source={path},target=/target',
                                 image, '-c', script], cwd=root, input=content, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise ValueError('The protected deployment file could not be updated')


KEY_MOUNT = '/run/mind-key'

#: The files a start of the mind merges its own entries into (the hook file
#: and the Claude and Codex settings). Their contents are kept before the
#: rename moves anything and put back by the undo, or the file is removed
#: again when the start made it. A link is followed while it leads inside
#: the mind's folder, as the role code does: what is kept and put back is
#: the file the link leads to. A link that leads out reaches something
#: shared and is left as it is, not copied and not touched (review 887,
#: minor).
START_FILES = ('.dsh/hooks.json', '.claude/settings.json', '.codex/config.toml')
#: Where the undo looks, after putting those back, for any other file a start wrote that still
#: names the new folder: every folder of the mind that holds files it reads or runs (see
#: rename_names.START_FOLDERS), at any depth, except the places that hold only conversations.
START_FOLDERS = rename_names.START_FOLDERS


def _start_tree(source):
    """Every file under the start folders (links followed), by its path under the mind's folder."""
    return rename_names.start_tree(source)


def _keep_start_files(source, directory, operation):
    """Before the rename: copy each of START_FILES that is a file inside the
    mind's folder (or a link leading to one), and note which files of the
    start folders are there, so the undo can tell a file the start made from
    one that was always there. A link leading out of the folder is left as
    it is: nothing of what it reaches is copied or changed (review 887,
    minor). The copies are removed when the rename ends."""
    present, absent = [], []
    for relative in START_FILES:
        original = source / relative
        backup = directory / 'start-files' / relative
        if original.is_file() and _inside(source, original, operation):
            if not backup.exists():
                backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copyfile(original, backup)
                os.chmod(backup, 0o600)
            present.append(relative)
        elif not os.path.lexists(original):
            absent.append(relative)
        # a link that leads nowhere, or out of the folder, is left as it is
    seen = {}
    for path in _start_tree(source):
        try:
            seen[str(path.relative_to(source))] = path.stat().st_size
        except (OSError, ValueError):
            continue
    operation['start_files'] = {'present': present, 'absent': absent, 'seen': seen}


def _the_link(source, path):
    """The link that leads out of the mind's folder, named as its own path under
    it: the first path under the folder, walking down from the folder, that
    resolves outside it — which is the link itself (finding 3 of story 1046, so
    a folder reached through one link is said once as the link and never as
    every file under it). A path that is not under the folder at all is said by
    its own path."""
    try:
        relative = path.relative_to(source)
    except ValueError:
        return str(path)
    resolved = source.resolve()
    for depth in range(1, len(relative.parts) + 1):
        ancestor = source.joinpath(*relative.parts[:depth])
        try:
            ancestor.resolve().relative_to(resolved)
        except (ValueError, OSError):
            return str(Path(*relative.parts[:depth]))
    return str(relative)


def _inside(source, path, operation):
    """Whether this file is the mind's own: a link that leads out of the mind's
    folder reaches something shared, which the undo does not change. The link
    itself is said in the record, once, when it is met."""
    try:
        path.resolve().relative_to(source.resolve())
        return True
    except ValueError:
        pass
    named = _the_link(source, path)
    left = operation.setdefault('left_alone', [])
    if named not in left:
        left.append(named)
    return False


def _put_back_start_files(source, directory, operation):
    kept = operation.get('start_files')
    if not kept:
        return
    for relative in kept['present']:
        backup = directory / 'start-files' / relative
        target = source / relative
        if not _inside(source, target, operation):
            continue
        wanted = backup.read_bytes()
        if not target.is_file() or target.read_bytes() != wanted:
            # Written through a link and in place, so the file's own ownership
            # and mode stay the mind's.
            target.write_bytes(wanted)
    for relative in kept['absent']:
        target = source / relative
        # The same line the put-back above holds: a path reached through a
        # link that leaves the folder is not the mind's own to remove, and
        # the undo does not touch it (review 887, minor).
        if not _inside(source, target, operation):
            continue
        if target.is_file() or target.is_symlink():
            target.unlink()


def _names_the_new_folder(path, name):
    """True when this text file spells the folder of `name` (at the end of a string as well as
    before a slash); None when it cannot be read."""
    try:
        data = path.read_bytes() if path.suffix == '.pyc' else rename_names.read_text_file(path, name)
    except (OSError, ValueError):
        return None
    return data is not None and rename_names.names_folder(data, name)


def _remove_what_the_start_made(source, new, operation):
    """The files a start under the new name wrote under the start folders.
    A file that was not there before and names the new folder was made by that
    start: removed. A file that was there and now names the new folder was
    rewritten by it (or by this rename): the new folder's name in it is put back
    to the old one, which is what a start under the old name writes."""
    kept = operation.get('start_files') or {}
    seen = kept.get('seen')
    if seen is None:
        return
    old = operation['old']
    for path in _start_tree(source):
        relative = str(path.relative_to(source))
        if not _names_the_new_folder(path, new):
            continue
        if not _inside(source, path, operation):
            continue
        if relative not in seen:
            path.unlink()
        else:
            rename_names.write_in_place(path, rename_names.swap_bytes(path.read_bytes(), new, old))


def _still_names(source, new, operation):
    """The files a start reads that still carry the new name's folder."""
    found = []
    for path in _start_tree(source):
        if not _inside(source, path, operation):
            continue
        named = _names_the_new_folder(path, new)
        if named is None:
            found.append(str(path.relative_to(source)) + ' (could not be read)')
        elif named:
            found.append(str(path.relative_to(source)))
    return found


def _drop_start_file_copies(root, operation):
    """The copies of the start files are only for the undo. Removed when the
    rename has ended, done or undone; said in the record when they cannot be."""
    directory = _directory(root, operation['operation_id']) / 'start-files'
    if not directory.exists():
        return
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        operation['leftover'] = f'The copies of the start files could not be removed from {directory}: {_why(exc)}'
        save(root, operation)


def _drop_first_frames(root, operation, name):
    """The first frames saved beside dsh's logs are only for the undo: removed when the rename is
    done; said in the record when they cannot be."""
    try:
        rename_names.drop_first_frames(root / 'minds' / name)
    except ValueError as exc:
        operation['leftover'] = (operation.get('leftover', '') + ' ' + str(exc)).strip()
        save(root, operation)


def preflight(root, operation):
    """Everything that could make the rename refuse, found before the mind is stopped or anything
    moves: a conversation record that cannot be read or written back as it is, a file too large to
    rewrite, a place that already names the new folder (the undo could not tell it from what the
    rename carried). Reads and writes nothing. Raises, in plain words, saying what and why."""
    old, new = operation['old'], operation['new']
    source = root / 'minds' / old
    rename_names.check(source, old, new)
    already = rename_names.names_new_already(source, new)
    for path in _start_tree(source):
        if rename_names._within(source, path) and _names_the_new_folder(path, new):
            already.append(str(path.relative_to(source)))
    if already:
        raise ValueError(f'{new} cannot be the new name: {", ".join(already[:5])} already name the folder '
                         f'/minds/{new}, and an undo could not tell that from what the rename carries')


def rename_files(root, operation):
    """Called only with a stopped Mind. User-authored files are moved intact."""
    old, new = operation['old'], operation['new']
    source, target = root / 'minds' / old, root / 'minds' / new
    directory = _directory(root, operation['operation_id'])
    for relative, backup in (('runtime.yaml', 'runtime.backup'), ('container/compose.yaml', 'compose.backup')):
        if not (directory / backup).exists():
            shutil.copy2(source / relative, directory / backup)
            os.chmod(directory / backup, 0o600)
    _keep_start_files(source, directory, operation)
    operation['stage'] = 'moving'
    save(root, operation)
    if source.exists():
        if os.path.lexists(target):
            raise ValueError('The destination folder already exists')
        source.rename(target)
    runtime = yaml.safe_load((directory / 'runtime.backup').read_text())
    runtime = rename_names.swap_everywhere(runtime, old, new)
    runtime.update(name=new, gateway_url=f'http://{new}:8420')
    (target / 'runtime.yaml').write_text(yaml.safe_dump(runtime, sort_keys=False))
    document = yaml.safe_load((directory / 'compose.backup').read_text())
    service = document['services'].pop(old)
    document['services'][new] = service
    service['container_name'] = 'hive-mind-' + new
    labels = service.get('labels') or {}
    labels = dict(item.split('=', 1) for item in labels if '=' in item) if isinstance(labels, list) else dict(labels)
    labels['hive.rename.operation'] = operation['operation_id']
    service['labels'] = labels
    env = service.get('environment', [])
    as_list = isinstance(env, list)
    env = dict(item.split('=', 1) for item in env if '=' in item) if as_list else dict(env)
    env['MIND_NAME'] = new
    for key, value in env.items():
        for before, after in _variables(old, new).items():
            value = str(value).replace('${' + before + '}', '${' + after + '}')
        env[key] = rename_names.swap(value, old, new)
    service['environment'] = [f'{key}={value}' for key, value in env.items()] if as_list else env
    volumes = []
    for volume in service.get('volumes', []):
        if isinstance(volume, str):
            source_mount, separator, destination = volume.partition(':/')
            source_mount = rename_names.swap(source_mount, old, new)
            if separator and destination.startswith(KEY_MOUNT[1:]):
                # The mind's key folder, mounted by the mind's name.
                source_mount = re.sub(r'/' + re.escape(old) + r'$', '/' + new, source_mount)
            if separator:
                destination = rename_names.swap('/' + destination, old, new)[1:]
            volumes.append(source_mount + separator + destination)
        elif isinstance(volume, dict):
            migrated = dict(volume)
            migrated['source'] = rename_names.swap(str(volume.get('source', '')), old, new)
            if str(volume.get('target', '')) == KEY_MOUNT:
                migrated['source'] = re.sub(r'/' + re.escape(old) + r'$', '/' + new, migrated['source'])
            migrated['target'] = rename_names.swap(str(volume.get('target', '')), old, new)
            volumes.append(migrated)
        else:
            volumes.append(volume)
    volumes = rename_names.one_of_each(volumes)
    service['volumes'] = volumes
    networks = service.get('networks', {})
    networks = {name: {} for name in networks} if isinstance(networks, list) else dict(networks)
    for name, options in networks.items():
        options = dict(options or {})
        options['aliases'] = [alias for alias in options.get('aliases', []) if alias != old]
        networks[name] = options
    service['networks'] = networks
    command = service.get('command')
    if isinstance(command, list):
        service['command'] = [item.replace('--mind ' + old + ' ', '--mind ' + new + ' ') if isinstance(item, str) else item for item in command]
    # Whatever else of the service spells the mind's folder (a working folder, a tmpfs, a
    # label) is moved too: nothing of the container file names the old place.
    service.update({k: rename_names.swap_everywhere(v, old, new) for k, v in service.items()
                    if k not in ('image', 'build')})
    _write_compose(root, new, yaml.safe_dump(document, sort_keys=False))
    operation['stage'] = 'moved_files'
    save(root, operation)
    # The files the mind reads at start, and every field of its conversation records that a harness
    # reads as a place, are carried to the new name. What cannot be carried was refused before
    # anything moved (see `preflight`), so a refusal here is a change since then and fails the rename.
    operation['carry'] = 'started'
    save(root, operation)
    try:
        rename_names.rewrite_files(target, old, new, lambda path: _inside(target, path, operation))
        operation['carried'] = rename_names.carry_all(target, old, new)
        left = rename_names.places_still_naming(target, old)
        if left:
            raise ValueError('after the carry these still name the old folder in a place field, so the rename '
                             'is undone: ' + ', '.join(left[:10]))
        # What still names the old folder and is not text (the harness's diagnostic logs): said on
        # the page of the finished rename, never skipped quietly.
        operation['old_name_left'] = rename_names.binary_still_named(target, old)
    finally:
        save(root, operation)
    _patch_environment(root, old, new)
    _patch_stack(root, old, new)
    operation['stage'] = 'moved'
    save(root, operation)


def rollback_files(root, operation):
    """Put back what the rename moved. Each part is tried whatever became of the
    one before it, so one write that cannot be made does not leave the rest
    undone; what failed is raised together at the end."""
    old, new = operation['old'], operation['new']
    source, target = root / 'minds' / old, root / 'minds' / new
    directory = _directory(root, operation['operation_id'])
    problems = []

    def attempt(what, step):
        try:
            step()
        except (ValueError, OSError) as exc:
            problems.append(f'{what}: {exc}')

    def move_folder_back():
        if target.exists():
            if source.exists():
                raise ValueError('Both folders exist; recovery needs inspection')
            target.rename(source)

    def restore_file(relative, backup):
        if (directory / backup).exists():
            # Write in place so runtime ownership/mode are preserved.
            if relative == 'container/compose.yaml':
                _write_compose(root, old, (directory / backup).read_text())
            else:
                (source / relative).write_bytes((directory / backup).read_bytes())

    attempt('the mind\'s folder', move_folder_back)

    def conversations_back():
        if operation.get('carry'):
            # The same carry the other way round: it reads the fields, so it puts back a carry that
            # stopped half way as well as a whole one.
            rename_names.carry_all(source, new, old)
            rename_names.drop_first_frames(source)
    attempt('the conversations', conversations_back)
    for relative, backup in (('runtime.yaml', 'runtime.backup'), ('container/compose.yaml', 'compose.backup')):
        attempt(relative, lambda r=relative, b=backup: restore_file(r, b))
    attempt('the files a start under the new name writes', lambda: _put_back_start_files(source, directory, operation))
    attempt('the files the start made', lambda: _remove_what_the_start_made(source, new, operation))
    attempt('the install\'s settings file', lambda: _patch_environment(root, new, old))
    attempt('the stack file', lambda: _patch_stack(root, new, old))

    def nothing_of_the_new_name_left():
        left = _still_names(source, new, operation)
        if left:
            raise ValueError('still name the new folder: ' + ', '.join(left))
    attempt('the files the mind reads at start', nothing_of_the_new_name_left)
    if problems:
        raise ValueError('; '.join(problems))


def _docker(root, arguments):
    result = subprocess.run(['docker', *arguments], cwd=root, capture_output=True, text=True, timeout=120)
    if result.returncode:
        # Docker output may contain resolved environment. Never relay it.
        raise ValueError('The Mind’s container operation failed; recovery is required')
    return result.stdout.strip()


def _wrapper(root, operation):
    """A small stack file of this operation's own that holds this one mind.

    The hive's stack file names the approver credential file, which this
    service is deliberately not given, so `docker compose` against the whole
    stack cannot load here: validating it, or bringing a service up from it,
    fails with "env file ... approver.env not found". The renamed mind needs
    none of that. This file includes only the renamed mind's own fragment and
    carries the stack's networks and volumes, which the fragment refers to.
    Nothing is added to what this service holds."""
    new = operation['new']
    stack = yaml.safe_load((root / 'docker-compose.yml').read_text()) or {}
    document = {'include': [{'path': str(root / 'minds' / new / 'container' / 'compose.yaml')}]}
    for key in ('networks', 'volumes'):
        if stack.get(key):
            document[key] = stack[key]
    path = _directory(root, operation['operation_id']) / 'stack.yml'
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    os.chmod(path, 0o600)
    return path


def _compose_base(root, operation, wrapper):
    """The `docker compose` words that load this mind alone, in the project the
    original container belongs to (read from it, never assumed)."""
    base = ['compose', '--project-directory', str(root), '--env-file', str(root / '.env'),
            '-f', str(wrapper)]
    project = operation.get('compose_project')
    return (['compose', '-p', project, *base[1:]]) if project else base


def _compose(root, operation, wrapper):
    return [*_compose_base(root, operation, wrapper), 'up', '-d', '--no-deps', '--no-build',
            '--pull', 'never', operation['new']]


def _why(exc):
    """The reason, in plain words, that goes in the record. Only sentences this
    module wrote or the system's own error text for a file; Docker's output may
    carry resolved environment and is never relayed (see `_docker`)."""
    text = str(exc).strip()
    return text[:400] if text else type(exc).__name__


def _keep_evidence(root, operation):
    """Before the renamed container is removed, note what Docker records of why
    it did not come up (status, exit code, Docker's own error, times), in the
    operation's record, which already exists. Its log is not kept anywhere: a
    mind's output is not under this service's control and could carry a key.
    When the state cannot be read, that is said in the record."""
    name = 'hive-mind-' + operation['new']
    inspected = subprocess.run(['docker', 'inspect', name], cwd=root, capture_output=True, text=True, timeout=120)
    if inspected.returncode:
        return None   # there is no renamed container: nothing to keep
    note = {}
    try:
        state = json.loads(inspected.stdout)[0].get('State', {})
        note['state'] = {key: state.get(key) for key in ('Status', 'ExitCode', 'OOMKilled', 'Error', 'StartedAt', 'FinishedAt')}
    except (ValueError, IndexError, AttributeError) as exc:
        note['problem'] = f'the renamed container\'s state could not be read: {_why(exc)}'
    return note


def transition(root, operation):
    old, new = operation['old'], operation['new']
    if operation['stage'] == 'running':
        return operation
    if operation['stage'] != 'authorized':
        raise ValueError('This rename must be authorized before it can run')
    names = _docker(root, ['ps', '-a', '--format', '{{.Names}}']).splitlines()
    if 'hive-mind-' + new in names:
        raise ValueError('The destination container already exists')
    # Check the actual container and retain the exact image, not a mutable tag.
    original = json.loads(_docker(root, ['inspect', 'hive-mind-' + old]))[0]
    if original['Config'].get('Labels', {}).get('com.docker.compose.service') != old:
        raise ValueError('The running container does not belong to this Mind')
    operation['image_id'] = original['Image']
    operation['compose_project'] = original['Config'].get('Labels', {}).get('com.docker.compose.project', '')
    operation['was_running'] = bool(original['State']['Running'])
    if not operation['was_running']:
        raise ValueError('Start this Mind before requesting its rename')
    try:
        preflight(root, operation)
    except (ValueError, OSError) as exc:
        # Nothing has been stopped or moved: the mind is running under its old name and stays so.
        operation['failure'] = _why(exc)
        operation['stage'] = 'cancelled'
        save(root, operation)
        raise
    operation['stage'] = 'stopping'
    save(root, operation)
    try:
        _docker(root, ['stop', 'hive-mind-' + old])
        operation['stage'] = 'stopped'
        save(root, operation)
        rename_files(root, operation)
        # Bind the renamed service to the exact running image. Its build
        # configuration is retained for subsequent intentional upgrades.
        compose_path = root / 'minds' / new / 'container' / 'compose.yaml'
        document = yaml.safe_load(compose_path.read_text())
        document['services'][new]['image'] = operation['image_id']
        _write_compose(root, new, yaml.safe_dump(document, sort_keys=False))
        wrapper = _wrapper(root, operation)
        _docker(root, [*_compose_base(root, operation, wrapper), 'config', '--quiet'])
        _docker(root, _compose(root, operation, wrapper))
        operation['stage'] = 'running'
        save(root, operation)
        return operation
    except BaseException as exc:
        operation['failure'] = _why(exc)
        save(root, operation)
        rollback(root, operation)
        raise


def rollback(root, operation):
    if operation['stage'] in ('reserved', 'authorized', 'cancelled'):
        operation['stage'] = 'cancelled'
        save(root, operation)
        return operation
    operation['stage'] = 'recovering'
    save(root, operation)
    # Every step is tried whatever became of the one before it, and the original
    # mind is started last of all, always. A write that fails (a file that cannot
    # be put back) must never be the reason the mind stays stopped: it is
    # reported at the end, with the mind running, and recovery can be run again.
    problems = []

    def attempt(what, step):
        try:
            step()
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            problems.append(f'{what}: {exc}')

    def remove_new_container():
        # rm -f targets only the new container and keeps every persistent mount.
        inspected = subprocess.run(['docker', 'inspect', 'hive-mind-' + operation['new']], cwd=root, capture_output=True, text=True, timeout=120)
        if inspected.returncode == 0:
            container = json.loads(inspected.stdout)[0]
            if container['Config'].get('Labels', {}).get('hive.rename.operation') != operation['operation_id']:
                raise ValueError('The destination container belongs to another operation')
            _docker(root, ['rm', '-f', 'hive-mind-' + operation['new']])

    def keep_then_remove():
        found = _keep_evidence(root, operation)
        if found:
            operation['evidence'] = found
            save(root, operation)
            state = found.get('state') or {}
            if state.get('Status') and 'failure' not in operation:
                operation['failure'] = (f"the renamed Mind's container was {state['Status']}"
                                        + (f", exit code {state['ExitCode']}" if state.get('ExitCode') else ''))
        remove_new_container()
    attempt('removing the renamed container', keep_then_remove)
    attempt('putting the mind\'s files back', lambda: rollback_files(root, operation))
    if operation.get('was_running'):
        # Keep the original stopped container until commit. Recovery starts
        # its exact image/configuration, even if a mutable tag changed.
        attempt('starting the original mind', lambda: _docker(root, ['start', 'hive-mind-' + operation['old']]))
    if problems:
        # Not rolled back: the stage stays `recovering`, so the page offers
        # recovery again, and what failed is named for the operator.
        operation['problems'] = problems
        save(root, operation)
        raise ValueError('Rollback did not finish: ' + '; '.join(problems))
    operation.pop('problems', None)
    operation['stage'] = 'rolled_back'
    save(root, operation)
    _drop_start_file_copies(root, operation)
    return operation


def project(path):
    configured = os.environ.get('HIVE_RENAME_PROJECT_DIR', '')
    root = Path(path).resolve()
    if not configured or root != Path(configured).resolve():
        raise HTTPException(400, 'Mind rename is not configured for this host path')
    return root


def owned(root, operation_id, caller):
    try:
        operation = load(root, operation_id)
    except (OSError, ValueError):
        raise HTTPException(404, 'Rename not found') from None
    if operation['caller'] != caller:
        raise HTTPException(404, 'Rename not found')
    return operation


@router.post('/reserve')
async def reserve_route(request: Request, path: str = Query(...), caller=Depends(require_api_token)):
    body = await request.json()
    root = project(path)
    if not await _calls_the_mind_their_own(request, str(body.get('old') or '')):
        raise HTTPException(
            403, 'Only the owner of the Mind, or an administrator, may '
                 'reserve its rename')
    try:
        with locked(root, 'reservations'):
            return reserve(root, str(body['operation_id']), str(body['mind_id']), str(body['old']), str(body['new']), caller)
    except (ValueError, KeyError, OSError):
        raise HTTPException(409, 'The destination is unavailable or the local runtime cannot be renamed') from None


@router.post('/{operation_id}/authorize')
async def authorize_route(operation_id: str, path: str = Query(...), caller=Depends(docker_mutate_gate('docker_mind_rename'))):
    root = project(path)
    with locked(root, operation_id):
        operation = owned(root, operation_id, caller)
        if operation['stage'] == 'reserved':
            operation['stage'] = 'authorized'
            save(root, operation)
        if operation['stage'] == 'cancelled':
            raise HTTPException(409, 'This rename was cancelled')
        return operation


@router.get('/{operation_id}')
async def status_route(operation_id: str, path: str = Query(...), caller=Depends(require_api_token)):
    return owned(project(path), operation_id, caller)


@router.post('/{operation_id}/{action}')
async def action_route(operation_id: str, action: str, path: str = Query(...), caller=Depends(require_api_token)):
    root = project(path)
    pending = owned(root, operation_id, caller)
    if action == 'continue':
        gate = await core.get_setting('mind.rename.' + pending['mind_id'])
        if not gate or json.loads(gate['value'] or '{}').get('operation_id') != operation_id:
            raise HTTPException(409, 'This Mind has not reached its safe rename boundary')
    if action == 'confirm':
        mind = await core.get_mind(pending['mind_id'])
        if not mind or mind['name'] != pending['new']:
            raise HTTPException(409, 'The registry has not committed this rename')
    def run():
        with locked(root, operation_id):
            operation = owned(root, operation_id, caller)
            if action == 'continue':
                return transition(root, operation)
            if action == 'rollback':
                if operation['stage'] == 'committed':
                    raise ValueError('A committed rename cannot be rolled back by this operation')
                return rollback(root, operation)
            if action == 'confirm' and operation['stage'] in ('running', 'committed'):
                operation['stage'] = 'committed'
                save(root, operation)
                _drop_start_file_copies(root, operation)
                _drop_first_frames(root, operation, operation['new'])
                subprocess.run(['docker', 'rm', 'hive-mind-' + operation['old']], cwd=root, capture_output=True, timeout=120)
                return operation
            raise ValueError('Invalid rename transition')
    try:
        return await asyncio.to_thread(run)
    except (ValueError, OSError):
        raise HTTPException(409, 'The rename could not complete. Its recovery status is available') from None
