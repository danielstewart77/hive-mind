"""What a rename must change so that nothing of a mind is left under its old name:
every place inside the mind's container and files that spells the mind's folder, and
every field of a conversation record that a harness reads as a place (a working folder,
a path the record uses to find a file). What a person and a mind said, and what a tool
printed, is history and is never altered. Plain file work, no web service, so the rename
and the step that puts right a mind an older rename left half-named use the same code."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess

import zstandard

#: Every folder of a mind that holds files it reads at start or runs: the harness folders,
#: the hook programs of a mind that keeps them beside its harness folders, the rendered
#: skill copies and the workspace notes.
START_FOLDERS = ('.dsh', '.claude', '.codex', 'hooks', 'reference', 'workspace')
#: Folders under a start folder that hold conversation records, which are carried field by field
#: and never searched as text, and folders that hold nothing of the mind's.
RECORD_FOLDERS = ('.dsh/sessions', '.claude/projects', '.codex/sessions', '.codex/archived_sessions')
NOT_SCANNED = ('attachments', 'terminal-context', 'node_modules')
#: Files of what a person typed, kept by the harness: words, never altered here (the one field of
#: Claude's that is a place is carried on its own).
HISTORY_FILES = ('history.jsonl', 'session_index.jsonl')
#: A text file above this is not read whole. One that names the old folder is a refusal.
BIG = 64_000_000
LOGS = ('session.jsonl.zstd', 'session.jsonl')


def folder_pattern(name: str) -> re.Pattern:
    """A mind's folder spelled with `name`, whatever follows it: a slash, a quote, the end of
    the text. A longer name that begins with it is another folder."""
    return re.compile(rb'/minds/' + re.escape(name.encode()) + rb'(?![A-Za-z0-9_.-])')


def names_folder(data: bytes, name: str) -> bool:
    return folder_pattern(name).search(data) is not None


def swap_bytes(data: bytes, old: str, new: str) -> bytes:
    return folder_pattern(old).sub(b'/minds/' + new.encode(), data)


def swap(text: str, old: str, new: str) -> str:
    """The mind's folder spelled with the new name wherever it is spelled with the old, whether
    a slash, a quote or the end of the text follows it."""
    return re.sub(r'/minds/' + re.escape(old) + r'(?![A-Za-z0-9_.-])', '/minds/' + new, text)


def swap_everywhere(value, old: str, new: str):
    if isinstance(value, str):
        return swap(value, old, new)
    if isinstance(value, list):
        return [swap_everywhere(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: swap_everywhere(item, old, new) for key, item in value.items()}
    return value


def one_of_each(volumes: list) -> list:
    """A mount named twice once, in order."""
    seen, out = set(), []
    for volume in volumes:
        key = json.dumps(volume, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(volume)
    return out


def project_key(cwd: str) -> str:
    """The folder name dsh files conversations run in `cwd` under (its own rule)."""
    if not cwd:
        raise ValueError('cannot encode an empty project path')
    readable, run = [], False
    encoded = cwd.encode('utf-16-le', errors='surrogatepass')
    for i in range(0, len(encoded), 2):
        unit = encoded[i] | (encoded[i + 1] << 8)
        ch = chr(unit) if unit < 0xD800 or unit > 0xDFFF else None
        if ch in ('/', '\\', ':'):
            if not run:
                readable.append('-')
            run = True
        elif ch is not None and ch != '~' and re.fullmatch(r'[A-Za-z0-9._-]', ch):
            readable.append(ch)
            run = False
        else:
            readable.append('~%04X' % unit)
            run = False
    slug = ''.join(readable).lstrip('-') or 'root'
    return f'--{slug[:251]}--'


def _within(folder: Path, path: Path) -> bool:
    """A link that leads out of the mind's folder reaches something shared (the harness's
    tree, say): never walked."""
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except (ValueError, OSError):
        return False


def _relative(folder: Path, path: Path) -> str:
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        return ''


def start_tree(folder: Path) -> list[Path]:
    found = [p for p in sorted(folder.glob('runtime.yaml*')) if p.is_file() and not p.is_symlink()]
    # copies kept beside the container file (compose.yaml.before-..., .compose.yaml.pre-...): the file
    # itself is written by the rename on its own, its copies are text like any other
    found += [p for p in sorted((folder / 'container').glob('*compose.yaml*'))
              if p.name != 'compose.yaml' and p.is_file() and not p.is_symlink()]
    for name in START_FOLDERS:
        base = folder / name
        if not base.is_dir():
            continue
        for current, directories, names in os.walk(base, followlinks=True):
            directories[:] = [d for d in directories if d not in NOT_SCANNED
                              and _relative(folder, Path(current) / d) not in RECORD_FOLDERS
                              and _within(folder, Path(current) / d)]
            for file in names:
                if file in HISTORY_FILES:
                    continue
                path = Path(current) / file
                try:
                    if path.is_file():
                        found.append(path)
                except OSError:
                    continue
    return sorted(found)


def read_text_file(path: Path, old: str) -> bytes | None:
    """The bytes of a text file, or None when it is not one to rewrite: a binary (the first
    8 KB holds a zero byte, as a database or a program does) or a compiled copy is handled
    elsewhere or not at all. A text file too big to read whole that names the old folder
    raises, saying so: it is never skipped quietly."""
    try:
        with path.open('rb') as stream:
            head = stream.read(8192)
            if b'\0' in head:
                return None
            size = path.stat().st_size
            if size < BIG:
                return head + stream.read()
            pattern, kept = folder_pattern(old), b''
            while True:
                chunk = stream.read(1 << 20)
                if not chunk:
                    break
                if pattern.search(kept + chunk) or pattern.search(head):
                    raise ValueError(f'{path.name} names the old folder and is too large to rewrite')
                kept = chunk[-512:]
            return None
    except OSError as exc:
        raise ValueError(f'{path.name} could not be read: {exc}') from exc


def rewrite_files(folder: Path, old: str, new: str, allowed, dry_run: bool = False) -> list[str]:
    """Every file the mind reads at start that spells its folder with the old name now
    spells it with the new, at the end of a string as well as before a slash. `allowed(path)`
    says whether a file is the mind's own (a link that leads outside it is not touched). A
    compiled copy that carries the old name is removed; it is made again. A file that cannot
    be read or is too large raises. Returns the files changed, under the mind's folder;
    with `dry_run` nothing is written, and the same refusals are raised."""
    changed = []
    for path in start_tree(folder):
        if path.suffix == '.pyc':
            try:
                named = names_folder(path.read_bytes(), old)
            except OSError as exc:
                raise ValueError(f'{path.name} could not be read: {exc}') from exc
            data = b'x' if named else None
        else:
            data = read_text_file(path, old)
        if data is None or not allowed(path):
            continue
        if path.suffix == '.pyc':
            if not dry_run:
                path.unlink()
        elif names_folder(data, old):
            if not dry_run:
                write_in_place(path, swap_bytes(data, old, new))
        else:
            continue
        changed.append(str(path.relative_to(folder)))
    return changed


def write_in_place(path: Path, data: bytes) -> None:
    """Written through the file itself, so its owner and mode stay the mind's."""
    with path.open('r+b') as stream:
        stream.write(data)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


#: Files that are databases the harness keeps and this rename carries field by field.
CARRIED_DATABASES = ('.codex/state_5.sqlite', '.codex/thread_history_1.sqlite')


def binary_still_named(folder: Path, old: str) -> list[str]:
    """Files under the start folders that are not text, are not carried field by field, and still
    hold the old folder's name: the harness's diagnostic logs, say. They cannot be rewritten without
    corrupting them, so they are named, to the person at the page, and never skipped quietly."""
    out = []
    for path in start_tree(folder):
        relative = str(path.relative_to(folder))
        if path.suffix == '.pyc' or any(relative.startswith(db) for db in CARRIED_DATABASES):
            continue
        try:
            with path.open('rb') as stream:
                if b'\0' not in stream.read(8192):
                    continue
            if path.stat().st_size > 2_000_000_000:
                out.append(relative + ' (too large to search)')
                continue
            pattern, tail = folder_pattern(old), b''
            with path.open('rb') as stream:
                while True:
                    chunk = stream.read(1 << 22)
                    if not chunk:
                        break
                    if pattern.search(tail + chunk):
                        out.append(relative)
                        break
                    tail = chunk[-256:]
        except OSError:
            out.append(relative + ' (could not be read)')
    return out


def still_named(folder: Path, old: str) -> list[str]:
    out = []
    for path in start_tree(folder):
        try:
            data = path.read_bytes() if path.suffix == '.pyc' else read_text_file(path, old)
        except (ValueError, OSError):
            out.append(str(path.relative_to(folder)) + ' (could not be read)')
            continue
        if data is not None and names_folder(data, old):
            out.append(str(path.relative_to(folder)))
    return out



# --------------------------------------------------------------------------------------------
# Who owns what a rename writes. The put-right step may be run as root (the container file is
# root's); a file it writes keeps the owner and mode the mind had, never root's.

def _keep_owner(path: Path, like: os.stat_result) -> None:
    os.chmod(path, like.st_mode & 0o7777)
    if os.geteuid() == 0:
        os.chown(path, like.st_uid, like.st_gid)


def replace_file(path: Path, data: bytes | None = None, source: Path | None = None) -> None:
    """The file made again in one step, with the owner and mode of the one it replaces."""
    like = path.stat()
    temporary = path.with_name(path.name + '.moving')
    if source is not None:
        shutil.copyfile(source, temporary)
    else:
        temporary.write_bytes(data)
    _keep_owner(temporary, like)
    os.replace(temporary, path)


def make_folder(path: Path, mode: int, like: Path) -> None:
    """A folder made with the mode the harness itself makes it with, owned as its parent is."""
    path.mkdir(parents=False, exist_ok=True)
    os.chmod(path, mode)
    if os.geteuid() == 0:
        parent = like.stat()
        os.chown(path, parent.st_uid, parent.st_gid)


# --------------------------------------------------------------------------------------------
# Conversation records. A field is rewritten only where the harness reads it as a place; what
# was said and what a tool printed is history and is never altered.

JSON = dict(separators=(',', ':'), ensure_ascii=False)


def _dump(value) -> str:
    return json.dumps(value, **JSON)


def _swapped(old: str, new: str, claude: bool = False):
    """The function that turns a place with the old name into one with the new. For Claude a path
    into a conversation's own folder also spells the folder's name (`-minds-<name>-` in
    `.claude/projects`), which moves with it."""
    slug_old, slug_new = re.sub(r'[^A-Za-z0-9]', '-', old), re.sub(r'[^A-Za-z0-9]', '-', new)
    slug = re.compile(r'-minds-' + re.escape(slug_old) + r'(?![A-Za-z0-9])')

    def change(value: str) -> str:
        if not names_folder(value.encode(), old):
            return value
        value = swap(value, old, new)
        return slug.sub('-minds-' + slug_new, value) if claude and '/.claude/projects/' in value else value
    return change


#: Claude: keys whose string is a place wherever they stand in a record (the working folder of
#: a record, a file a tool was handed, the file a long output was kept in).
CLAUDE_PLACES = ('cwd', 'workingDirectory', 'originalCwd', 'projectPath', 'filePath', 'file_path',
                 'notebook_path', 'persistedOutputPath', 'filename')


def _place_keys(node, keys, change) -> bool:
    """`change` applied to the string of each of `keys` in a record, however deep. Words (text,
    content, output) are strings under other keys and are never visited."""
    done = False
    if isinstance(node, dict):
        for key, value in node.items():
            if key in keys and isinstance(value, str):
                new_value = change(value)
                if new_value != value:
                    node[key] = new_value
                    done = True
            elif isinstance(value, (dict, list)):
                done = _place_keys(value, keys, change) or done
    elif isinstance(node, list):
        for item in node:
            done = _place_keys(item, keys, change) or done
    return done


def fix_claude(record, change) -> bool:
    done = _place_keys(record, CLAUDE_PLACES, change)
    attachment = record.get('attachment') if isinstance(record, dict) else None
    if isinstance(attachment, dict):
        for item in attachment.get('files') or []:       # the files a record says were in context
            if isinstance(item, dict) and isinstance(item.get('path'), str):
                value = change(item['path'])
                if value != item['path']:
                    item['path'], done = value, True
        for item in attachment.get('changes') or []:     # a change of working folder
            if isinstance(item, dict) and item.get('field') == 'workingDirectory':
                for key in ('from', 'to'):
                    if isinstance(item.get(key), str) and change(item[key]) != item[key]:
                        item[key], done = change(item[key]), True
    return done


def fix_claude_history(record, change) -> bool:
    return _place_keys(record, ('project',), change)


def fix_codex(record, change) -> bool:
    done = _place_keys(record, ('cwd',), change)

    def walk(node):
        nonlocal done
        if isinstance(node, dict):
            if node.get('type') == 'path' and isinstance(node.get('path'), str):
                value = change(node['path'])
                if value != node['path']:
                    node['path'], done = value, True
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    payload = record.get('payload') if isinstance(record, dict) else None
    if isinstance(payload, dict):
        for key in ('permission_profile', 'file_system_sandbox_policy'):
            walk(payload.get(key))
    return done


class Shifts:
    """How the bytes of a record file moved when some lines were made again: a byte offset at the
    start of a line follows the lines before it."""

    def __init__(self):
        self.lines = []  # (old start, old length, new length)
        self.changed = False  # some line was made again, whatever its length

    def add(self, start, before, after):
        self.changed = True
        if before != after:
            self.lines.append((start, before, after))

    def __bool__(self):
        return self.changed

    def to_new(self, offset: int) -> int:
        delta = 0
        for start, before, after in self.lines:
            if start + before <= offset:
                delta += after - before
            elif start < offset:
                raise ValueError(f'the offset {offset} is inside a line that was made again')
        return offset + delta


def rewrite_records(path: Path, old: str, new: str, fix, dry_run: bool = False,
                    offsets=()) -> Shifts:
    """Each line of a record file that names the old folder is read as JSON, has its place fields
    rewritten and is written back. A line that cannot be read, or whose text would not come back
    exactly as it was, raises, naming the file and the line: nothing is lost quietly. Every offset
    of `offsets` must fall on the start of a line. Returns how the bytes moved."""
    change = _swapped(old, new, claude=fix is fix_claude)
    shifts, wanted = Shifts(), set(offsets)
    temporary = None if dry_run else path.with_name(path.name + '.moving')
    position = 0
    try:
        with path.open('rb') as source:
            sink = temporary.open('wb') if temporary else None
            try:
                for number, raw in enumerate(source, 1):
                    wanted.discard(position)
                    out = raw
                    if names_folder(raw, old):
                        body = raw.rstrip(b'\n')
                        try:
                            record = json.loads(body.decode('utf-8'))
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise ValueError(f'{path.name}, line {number}, names the old folder and cannot be '
                                             f'read as a record ({exc})') from exc
                        exact = _dump(record) == body.decode('utf-8')
                        if fix(record, change):
                            if not exact:
                                raise ValueError(f'{path.name}, line {number}, would not be written back exactly '
                                                 f'as it is, so it cannot be carried')
                            out = _dump(record).encode('utf-8') + raw[len(body):]
                            shifts.add(position, len(raw), len(out))
                    if sink:
                        sink.write(out)
                    position += len(raw)
            finally:
                if sink:
                    sink.close()
        wanted.discard(position)
        if wanted:
            raise ValueError(f'{path.name}: its saved positions {sorted(wanted)[:3]} do not fall on the start of a line')
        if temporary and shifts:
            _keep_owner(temporary, path.stat())
            os.replace(temporary, path)
        return shifts
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


# ---- dsh

def _header_cwd(path: Path):
    if path.name.endswith('.zstd'):
        with path.open('rb') as stream:
            reader = zstandard.ZstdDecompressor().stream_reader(stream, read_across_frames=True)
            line = b''
            while b'\n' not in line:
                chunk = reader.read(4096)
                if not chunk:
                    break
                line += chunk
    else:
        with path.open('rb') as stream:
            line = stream.readline()
    header = json.loads(line.partition(b'\n')[0])
    if header.get('type') != 'session':
        raise ValueError('its first line is not a session header')
    return header.get('cwd')


def _frame_keep(path: Path, cwd) -> Path:
    """Where the first compressed frame of a log is kept while the log names another folder: beside
    the log, named for the folder the frame names."""
    import hashlib
    return path.with_name('.first-frame-' + hashlib.sha256(str(cwd).encode()).hexdigest()[:16])


def _keep_new(keep: Path, data: bytes, like: Path) -> None:
    keep.write_bytes(data)
    _keep_owner(keep, like.stat())


def drop_first_frames(folder: Path) -> list[str]:
    """The saved first frames are only for an undo. Removed from beside every dsh log when a rename
    has ended (done or undone) and when the put-right step has finished, so nothing of the mind
    names the old folder. Raises, naming what could not be removed, never skips quietly."""
    root = folder / '.dsh' / 'sessions'
    removed, failed = [], []
    for keep in sorted(root.glob('*/*/.first-frame-*')) if root.is_dir() else []:
        try:
            keep.unlink()
            removed.append(str(keep.relative_to(folder)))
        except OSError as exc:
            failed.append(f'{keep.relative_to(folder)}: {exc}')
    if failed:
        raise ValueError('these saved first frames of dsh conversations could not be removed: ' + '; '.join(failed))
    return removed


def _rewrite_header(path: Path, new_cwd: str) -> None:
    """The first line of the log names the folder. A compressed log keeps its first frame to
    that line alone (dsh refuses it otherwise), so only the first frame is made again and
    every frame after it is carried byte for byte. The frame it replaces is kept beside the log,
    and when a later carry puts the log back to the folder that frame names, that very frame is
    put back, so an undo gives the log back byte for byte."""
    raw = path.read_bytes()
    if path.name.endswith('.zstd'):
        decompressor = zstandard.ZstdDecompressor().decompressobj()
        first_frame = decompressor.decompress(raw)
        rest = decompressor.unused_data
        original = raw[:len(raw) - len(rest)]
        first, newline, tail = first_frame.partition(b'\n')
        header = json.loads(first)
        keep = _frame_keep(path, new_cwd)
        if keep.is_file() and not tail:
            kept = keep.read_bytes()
            try:
                check = zstandard.ZstdDecompressor().decompressobj()
                kept_header = json.loads(check.decompress(kept).partition(b'\n')[0])
                whole = not check.unused_data
            except (ValueError, zstandard.ZstdError):
                whole = False
            if whole and kept_header.get('cwd') == new_cwd:
                replace_file(path, kept + rest)       # dsh's own first frame, as it wrote it
                keep.unlink()
                return
        if tail:  # dsh reads the first frame as the header alone: the rest becomes its own frame
            rest = zstandard.ZstdCompressor(write_checksum=True).compress(tail) + rest
        else:     # dsh's own frame is kept so that an undo can give it back exactly
            _keep_new(_frame_keep(path, header.get('cwd')), original, path)
        header['cwd'] = new_cwd
        line = _dump(header).encode() + newline
        replace_file(path, zstandard.ZstdCompressor(write_checksum=True).compress(line) + rest)
        return
    first, newline, rest = raw.partition(b'\n')
    header = json.loads(first)
    header['cwd'] = new_cwd
    replace_file(path, _dump(header).encode() + newline + rest)


def carry_dsh(folder: Path, old: str, new: str, dry_run: bool = False) -> list[str]:
    """dsh files each conversation under the folder it ran in and names that folder in the
    conversation's first line (`cwd`), and a conversation is found again only where both agree.
    So each conversation that ran under the old name is moved to the place its new folder names
    and its first line says so. The only field dsh reads as a place is that one; its history
    (what a tool printed, the paths in a tool's result) is not altered, and dsh does not read a
    place out of it to resume (its read-before-write record is kept in memory per session)."""
    done = []
    root = folder / '.dsh' / 'sessions'
    if not root.is_dir():
        return done
    for project in sorted(p for p in root.iterdir() if p.is_dir()):
        for session in sorted(p for p in project.iterdir() if p.is_dir()):
            log = next((session / n for n in LOGS if (session / n).is_file()), None)
            if log is None:
                continue
            try:
                cwd = _header_cwd(log)
            except (ValueError, OSError, zstandard.ZstdError) as exc:
                raise ValueError(f'the conversation {session.name} could not be read, so it cannot be '
                                 f'carried to the new name: {exc}') from exc
            if not isinstance(cwd, str):
                continue
            if swap(cwd, old, new) == cwd:
                continue
            new_cwd = swap(cwd, old, new)
            target = root / project_key(new_cwd) / session.name
            if target != session and target.exists():
                raise ValueError(f'the conversation {session.name} already exists under the new name')
            done.append(f'dsh conversation {session.name}')
            if dry_run:
                continue
            try:
                _rewrite_header(log, new_cwd)       # in place first: a stop here leaves it where it was
            except (ValueError, OSError, zstandard.ZstdError) as exc:
                raise ValueError(f'the conversation {session.name} could not be rewritten: {exc}') from exc
            if target != session:
                try:
                    make_folder(target.parent, 0o700, root)   # dsh makes its own project folders 0700
                    os.rename(session, target)
                except OSError as exc:
                    raise ValueError(f'the conversation {session.name} could not be moved to {target} under the '
                                     f'new name: {exc}') from exc
        if not dry_run:
            try:
                project.rmdir()
            except OSError:
                pass
    return done


# ---- Claude

def _claude_cwd(project: Path):
    """The folder a Claude conversation ran in, read from the first record that names it."""
    for log in sorted(project.glob('*.jsonl')):
        with log.open('rb') as stream:
            for _, line in zip(range(200), stream):
                try:
                    cwd = json.loads(line).get('cwd')
                except (ValueError, AttributeError):
                    continue
                if isinstance(cwd, str):
                    return cwd
    return None


def _claude_slug(path: str) -> str:
    return re.sub(r'[^A-Za-z0-9]', '-', path)


def carry_claude(folder: Path, old: str, new: str, dry_run: bool = False) -> list[str]:
    """Claude keeps a conversation under `.claude/projects/<working folder spelled as a name>`.
    The fields it reads as a place are rewritten in every record of every conversation: the
    working folder of each record (`cwd`, `workingDirectory`, `originalCwd`, `projectPath`), a file
    a tool was handed (`file_path`, `filePath`, `notebook_path`, which Claude reads on resume to
    know what the conversation has read), the file a long output was kept in
    (`persistedOutputPath`), the files named as in context, and the working folder of the person's
    typed-line history (`project`). Where the working folder is the mind's own, the project folder
    is moved to the name Claude looks for. What was said and what a tool printed is not altered."""
    done = []
    root = folder / '.claude' / 'projects'
    slug_old, slug_new = _claude_slug(old), _claude_slug(new)
    own = re.compile(r'-minds-' + re.escape(slug_old) + r'(?![A-Za-z0-9])')
    if root.is_dir():
        for project in sorted(p for p in root.iterdir() if p.is_dir()):
            try:
                cwd = _claude_cwd(project)
            except OSError as exc:
                raise ValueError(f'the Claude conversations in {project.name} could not be read, so they '
                                 f'cannot be carried to the new name: {exc}') from exc
            moves = bool(own.search(project.name))
            target = root / own.sub('-minds-' + slug_new, project.name) if moves else None
            if moves and cwd is not None and names_folder(cwd.encode(), old) and project.name != _claude_slug(cwd):
                raise ValueError(f'the Claude conversations in {project.name} ran in {cwd}, which is not the '
                                 f'folder name Claude files them under, so they cannot be carried')
            if moves and target.exists():
                raise ValueError(f'the Claude conversations for {target.name} already exist under the new name')
            for log in sorted(project.rglob('*.jsonl')):
                try:
                    shifts = rewrite_records(log, old, new, fix_claude, dry_run)
                except (OSError, ValueError) as exc:
                    raise ValueError(f'the Claude conversation {log.name} could not be carried to the new '
                                     f'name: {exc}') from exc
                if shifts:
                    done.append(f'Claude conversation {log.name}')
            if moves:
                done.append(f'Claude project folder {project.name}')
                if not dry_run:
                    try:
                        os.rename(project, target)
                    except OSError as exc:
                        raise ValueError(f'the Claude conversations in {project.name} could not be moved to '
                                         f'{target} under the new name: {exc}') from exc
    history = folder / '.claude' / 'history.jsonl'
    if history.is_file():
        try:
            if rewrite_records(history, old, new, fix_claude_history, dry_run):
                done.append('Claude typed-line history (its project field)')
        except (OSError, ValueError) as exc:
            raise ValueError(f'the Claude typed-line history could not be carried to the new name: {exc}') from exc
    return done


# ---- codex

#: How long a database read waits for a lock before it refuses, in milliseconds.
_DB_BUSY_TIMEOUT_MS = 30000


def _connect(path: Path) -> sqlite3.Connection:
    """The database opened for a carry. A database this cannot even open is said as a plain
    sentence naming it, never left as a raw database error (story 1061)."""
    try:
        connection = sqlite3.connect(str(path), timeout=_DB_BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        connection.execute(f'PRAGMA busy_timeout={_DB_BUSY_TIMEOUT_MS}')
    except sqlite3.Error as exc:
        raise ValueError(f'the codex database {path} could not be opened: {exc}') from exc
    return connection


def _read(connection: sqlite3.Connection, path: Path, sql: str, args=()) -> list:
    """One read of a codex database. A database that cannot be read is said as a plain sentence
    naming it, never left as a raw database error (story 1061)."""
    try:
        return connection.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f'the codex database {path} could not be read: {exc}') from exc


def _keep_database_owner(path: Path, like: os.stat_result) -> None:
    """A database opened by root makes its -wal and -shm files root's; the mind could not
    write them. Made the database's own."""
    if os.geteuid() != 0:
        return
    for suffix in ('', '-wal', '-shm'):
        part = Path(str(path) + suffix)
        if part.exists():
            os.chown(part, like.st_uid, like.st_gid)


def _begin_write(connection: sqlite3.Connection, path: Path) -> None:
    """The write lock taken for a write. A database another process holds is refused as one
    plain sentence naming it, the sentence the lock check raises (story 1061)."""
    try:
        connection.execute('BEGIN IMMEDIATE')
    except sqlite3.Error as exc:
        raise ValueError(f'the codex database {path} could not be locked: {exc}') from exc


def _take_write_lock(connection: sqlite3.Connection, path: Path) -> None:
    """The write lock taken the way a live codex takes it, and given back at once, to say
    whether the database is free to carry: a database another process holds is refused as
    the same plain sentence naming it (story 1061)."""
    try:
        _begin_write(connection, path)
        connection.execute('ROLLBACK')
    except sqlite3.Error as exc:
        raise ValueError(f'the codex database {path} could not be locked: {exc}') from exc


def _probe_locks(folder: Path) -> None:
    """Every codex database that is there, locked and unlocked again: what a dry run no
    longer does, done once the mind is stopped and before put_right writes anything. A
    database another process holds is refused as one plain sentence naming it (story 1061)."""
    for rel in CARRIED_DATABASES:
        path = folder / rel
        if path.is_file():
            like = path.stat()
            connection = _connect(path)
            try:
                _take_write_lock(connection, path)
            finally:
                connection.close()
                _keep_database_owner(path, like)


def _rollout_file(folder: Path, value: str):
    """Where on this machine a rollout path as the mind's container wrote it is: the part
    under the mind's own `.codex`, whichever name the folder had when it was written."""
    index = value.find('/.codex/')
    return (folder / value[index + 1:]) if index >= 0 else None


def _json_cell(text, change, fix):
    """A cell holding JSON: its place fields rewritten; the text must come back exactly."""
    record = json.loads(text)
    if _dump(record) != text:
        raise ValueError('a stored item would not be written back exactly as it is')
    return _dump(record) if fix(record, change) else None


def carry_codex(folder: Path, old: str, new: str, dry_run: bool = False) -> list[str]:
    """Codex names the folder a conversation ran in in its record files (`cwd` on the first line,
    on each turn, on a world-state line and a thread-settings line, and the folders its sandbox
    policy lists), in its thread database (`threads.cwd`, `threads.rollout_path`, which is how it
    finds the record file, `project_roots.path`, and the rollout path of a skipped one) and in
    the items of its thread history (the `cwd` of a command). It also keeps byte positions into the
    record files, which are moved with the lines. What was said and what a tool ran or printed
    is not altered."""
    done = []
    code = folder / '.codex'
    state_path, history_path = code / 'state_5.sqlite', code / 'thread_history_1.sqlite'
    change = _swapped(old, new)
    like = {p: p.stat() for p in (state_path, history_path) if p.is_file()}
    state = _connect(state_path) if state_path in like else None
    history = _connect(history_path) if history_path in like else None
    try:
        thread_file = {}
        if state is not None:
            for thread_id, rollout in _read(state, state_path, 'select id, rollout_path from threads'):
                found = _rollout_file(folder, rollout) if isinstance(rollout, str) else None
                if found is not None:
                    thread_file[thread_id] = found
        offsets_by_file = {}
        if history is not None:
            for thread_id, a, b in _read(history, history_path, 'select thread_id, rollout_byte_offset, rollout_end_byte_offset from thread_turns'):
                if thread_id in thread_file:
                    offsets_by_file.setdefault(thread_file[thread_id], set()).update(x for x in (a, b) if x is not None)
            for thread_id, next_offset, _ in _read(history, history_path, 'select * from thread_history_projection_state'):
                if thread_id in thread_file and next_offset is not None:
                    offsets_by_file.setdefault(thread_file[thread_id], set()).add(next_offset)
        # A WAL database lets reads through another process's write lock, and every codex
        # database is WAL, so a read that succeeded does not say the database is free to
        # carry. The carry, which runs once the mind is stopped, takes the write lock the
        # way a live codex does, before anything is written; a database another process
        # holds is refused as a plain sentence naming it. A dry run takes no lock: the
        # check that runs before the mind is stopped reads only, and a live codex holds
        # the lock until the stop frees it.
        if not dry_run:
            for connection, path in ((state, state_path), (history, history_path)):
                if connection is not None:
                    _take_write_lock(connection, path)
        records = [p for sub in ('sessions', 'archived_sessions') if (code / sub).is_dir()
                   for p in sorted((code / sub).rglob('*.jsonl'))]
        for log in records:
            try:
                shifts = rewrite_records(log, old, new, fix_codex, dry_run, offsets_by_file.get(log, ()))
            except (OSError, ValueError) as exc:
                raise ValueError(f'the codex conversation {log.name} could not be carried to the new name: {exc}') from exc
            if not shifts:
                continue
            done.append(f'codex conversation {log.name}')
            if dry_run or history is None:
                continue
            ids = [t for t, f in thread_file.items() if f == log]
            try:
                _begin_write(history, history_path)
                for thread_id in ids:
                    for row, a, b in history.execute(
                            'select rowid, rollout_byte_offset, rollout_end_byte_offset from thread_turns where thread_id=?',
                            (thread_id,)).fetchall():
                        history.execute('update thread_turns set rollout_byte_offset=?, rollout_end_byte_offset=? where rowid=?',
                                        (shifts.to_new(a) if a is not None else None,
                                         shifts.to_new(b) if b is not None else None, row))
                    held = _read(history, history_path, 'select next_rollout_byte_offset from thread_history_projection_state '
                                                         'where thread_id=?', (thread_id,))
                    if held and held[0][0] is not None:
                        history.execute('update thread_history_projection_state set next_rollout_byte_offset=? '
                                        'where thread_id=?', (shifts.to_new(held[0][0]), thread_id))
                history.execute('COMMIT')
            except Exception:
                try:
                    history.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                rewrite_records(log, new, old, fix_codex)   # this one file back as it was
                raise
        if state is not None:
            rows = _read(state, state_path, 'select id, cwd, rollout_path from threads')
            roots = _read(state, state_path, 'select rowid, path from project_roots')
            skipped = _read(state, state_path, 'select rowid, rollout_path from rollout_migration_skipped_rollouts')
            if not dry_run:
                _begin_write(state, state_path)
            try:
                for thread_id, cwd, rollout in rows:
                    a, b = change(cwd or ''), change(rollout or '')
                    if (a, b) != (cwd or '', rollout or ''):
                        done.append(f'codex thread {thread_id}')
                        if not dry_run:
                            state.execute('update threads set cwd=?, rollout_path=? where id=?', (a, b, thread_id))
                for table, column, items in (('project_roots', 'path', roots), ('rollout_migration_skipped_rollouts', 'rollout_path', skipped)):
                    for row, value in items:
                        if isinstance(value, str) and change(value) != value and not dry_run:
                            state.execute(f'update {table} set {column}=? where rowid=?', (change(value), row))
                if not dry_run:
                    state.execute('COMMIT')
            except Exception:
                if not dry_run:
                    state.execute('ROLLBACK')
                raise
        if history is not None:
            for table in ('thread_items', 'thread_realtime_items'):
                rows = _read(history, history_path, f'select rowid, item_json from {table} where item_json like ?', (f'%/minds/{old}%',))
                changes = []
                for row, text in rows:
                    try:
                        fixed = _json_cell(text, change, fix_codex)
                    except ValueError as exc:
                        raise ValueError(f'the codex thread history ({table}, row {row}): {exc}') from exc
                    if fixed is not None:
                        changes.append((fixed, row))
                if changes:
                    done.append(f'codex thread history ({len(changes)} items of {table})')
                    if not dry_run:
                        _begin_write(history, history_path)
                        history.executemany(f'update {table} set item_json=? where rowid=?', changes)
                        history.execute('COMMIT')
    finally:
        for connection in (state, history):
            if connection is not None:
                connection.close()
        for path, stat in like.items():
            _keep_database_owner(path, stat)
    return done


def carry_all(folder: Path, old: str, new: str, dry_run: bool = False) -> list[str]:
    """Every conversation the mind has, on every harness, carried; raises, naming what and
    why, when one cannot be. Carrying back is this with the two names the other way round: it
    reads the fields, so it undoes a carry that stopped half way as well as a whole one.
    With `dry_run` nothing is written and every refusal is raised."""
    done = carry_dsh(folder, old, new, dry_run)
    done += carry_claude(folder, old, new, dry_run)
    done += carry_codex(folder, old, new, dry_run)
    return done


def places_still_naming(folder: Path, old: str) -> list[str]:
    """What of the mind's conversations still names the old folder in a field a harness reads as a
    place, found by the same reading the carry does. After a carry this is empty."""
    return carry_all(folder, old, old + '-x', dry_run=True)


def names_new_already(folder: Path, new: str) -> list[str]:
    """What under the mind's folder already names the new folder in a field a rename rewrites. A
    rename could not tell that from what it carried, and its undo would change it, so such a
    rename is refused before anything moves."""
    return carry_all(folder, new, new + '-x', dry_run=True)


def check(folder: Path, old: str, new: str) -> list[str]:
    """Everything a rename would change under the mind's folder, found without writing anything,
    and every reason it cannot be done raised before anything moves: a record that cannot be
    read or written back exactly, a position that is not the start of a line, a file too large to
    rewrite, a name already taken. Returns what would be carried."""
    rewrite_files(folder, old, new, lambda path: True, dry_run=True)
    return carry_all(folder, old, new, dry_run=True)


# --------------------------------------------------------------------------------------------

def _running(compose_path: Path, name: str):
    """Whether the mind's container is running: True, False, or None when this machine cannot
    say (no docker)."""
    container = f'hive-mind-{name}'
    try:
        container = (yaml_load(compose_path)['services'][name].get('container_name')) or container
    except Exception:  # noqa: BLE001 - the container is then named as every mind's is
        pass
    try:
        result = subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}}', container],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return False if 'No such' in (result.stderr + result.stdout) else None
    return result.stdout.strip() == 'true'


def yaml_load(path: Path):
    import yaml
    return yaml.safe_load(path.read_text())


def put_right(folder: Path, old: str, new: str, confirm_stopped: bool = False) -> dict:
    """Put right a stopped mind an older rename left half-named: its container file, its
    settings file, the files it reads at start and its conversations all come to spell the
    new name, and a mount that was written twice is written once. Run again on a mind
    already right, it changes nothing. It refuses a mind that is running, or that this machine
    cannot say is stopped (then `confirm_stopped` says the operator stopped it). Everything that
    can be refused is checked before anything is written. Files keep their owner and mode, so
    it may be run as root, which the container file needs."""
    import yaml
    compose_path = folder / 'container' / 'compose.yaml'
    if not (folder / 'runtime.yaml').is_file():
        raise ValueError(f'{folder} holds no runtime.yaml, so it is not a mind\'s folder on this machine (the '
                         f'path is wrong, or this program cannot see the minds folder): nothing was changed')
    if compose_path.is_file():
        running = _running(compose_path, new)
        if running is True:
            raise ValueError(f'{new} is running: stop it first, or its later turns would be written to a log '
                             f'nobody can see')
        if running is None and not confirm_stopped:
            raise ValueError(f'this machine cannot say whether {new} is running (no docker): stop it, then run '
                             f'this again with --confirm-stopped')
    report = {'files': [], 'conversations': []}
    runtime_path = folder / 'runtime.yaml'
    for path in (compose_path, runtime_path):
        if path.is_file() and os.geteuid() != 0 and not os.access(path, os.W_OK):
            raise ValueError(f'{path.relative_to(folder)} is owned by {path.stat().st_uid} and this account '
                             f'cannot write it: run this as root (the files it writes keep their owners)')
    planned = check(folder, old, new)
    # The check read the databases and, being a dry run, took no lock; this whole run is once
    # the mind is stopped, so the write lock is taken here, before anything is written.
    _probe_locks(folder)
    if compose_path.is_file():
        raw = compose_path.read_bytes()
        swapped = swap_bytes(raw, old, new)         # as text, so its comments stay
        fixed = yaml.safe_load(swapped.decode())
        doubled = False
        for service in (fixed.get('services') or {}).values():
            if isinstance(service.get('volumes'), list):
                one = one_of_each(service['volumes'])
                doubled = doubled or one != service['volumes']
                service['volumes'] = one
        if doubled:        # a mount written twice is taken out by writing the file again: comments are lost
            swapped = yaml.safe_dump(fixed, sort_keys=False).encode()
        if swapped != raw:
            replace_file(compose_path, swapped)
            report['files'].append('container/compose.yaml')
    if runtime_path.is_file():
        text = runtime_path.read_bytes()      # swapped as text, so its comments stay
        if names_folder(text, old):
            replace_file(runtime_path, swap_bytes(text, old, new))
            report['files'].append('runtime.yaml')
    report['files'] += rewrite_files(folder, old, new, lambda p: True)
    try:
        report['conversations'] = carry_all(folder, old, new)
    except (ValueError, OSError, sqlite3.Error) as exc:
        try:       # what is still to carry says which of the planned ones were carried before it stopped
            left = places_still_naming(folder, old)
            carried = [c for c in planned if c not in left]
        except (ValueError, OSError, sqlite3.Error):
            carried = 'could not be told'
        raise ValueError(f'{exc}. Already changed before this: files {report["files"] or "none"}; '
                         f'conversations {carried or "none"}') from exc
    try:
        drop_first_frames(folder)
    except ValueError as exc:
        raise ValueError(f'{exc}. Already changed before this: files {report["files"] or "none"}; '
                         f'conversations {report["conversations"] or "none"}') from exc
    report['still_name_the_old_folder'] = binary_still_named(folder, old)
    return report


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=put_right.__doc__)
    parser.add_argument('--folder', required=True, type=Path, help="the mind's folder, e.g. minds/torq")
    parser.add_argument('--old', required=True)
    parser.add_argument('--new', required=True)
    parser.add_argument('--confirm-stopped', action='store_true',
                        help='this machine cannot ask docker: the mind has been stopped')
    parser.add_argument('--check', action='store_true', help='change nothing; say what would be changed')
    args = parser.parse_args()
    try:
        if args.check:
            if not (args.folder / 'runtime.yaml').is_file():
                raise ValueError(f'{args.folder} holds no runtime.yaml, so it is not a mind\'s folder on this '
                                 f'machine: the path is wrong, or this program cannot see the minds folder')
            print(json.dumps({'files': rewrite_files(args.folder, args.old, args.new, lambda p: True, dry_run=True),
                              'conversations': check(args.folder, args.old, args.new)}, indent=1))
        else:
            print(json.dumps(put_right(args.folder, args.old, args.new, args.confirm_stopped), indent=1))
    except ValueError as exc:
        print(f'ERROR: {exc}')
        raise SystemExit(1)
