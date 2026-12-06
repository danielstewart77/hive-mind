"""What a rename must change so that nothing of a mind is left under its old name:
every place inside the mind's container and files that spells the mind's folder, and
the conversations dsh files by the folder it runs in. Plain file work, no web service,
so the rename and the step that puts right a mind an older rename left half-named
use the same code."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil

import zstandard

START_FOLDERS = ('.dsh', '.claude', '.codex')
NOT_SCANNED = ('sessions', 'attachments', 'terminal-context', 'projects')
BIG = 2_000_000
LOGS = ('session.jsonl.zstd', 'session.jsonl')


def swap(text: str, old: str, new: str) -> str:
    """The mind's folder spelled with the new name wherever it is spelled with the old."""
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


def start_tree(folder: Path) -> list[Path]:
    found = []
    for name in START_FOLDERS:
        base = folder / name
        if not base.is_dir():
            continue
        for current, directories, names in os.walk(base, followlinks=True):
            directories[:] = [d for d in directories if d not in NOT_SCANNED and d != 'node_modules'
                              and _within(folder, Path(current) / d)]
            for file in names:
                path = Path(current) / file
                try:
                    if path.is_file():
                        found.append(path)
                except OSError:
                    continue
    return sorted(found)


def rewrite_files(folder: Path, old: str, new: str, allowed) -> list[str]:
    """Every file the mind reads at start that spells its folder with the old name now
    spells it with the new. `allowed(path)` says whether a file is the mind's own (a link
    that leads outside it is not touched). A compiled copy that carries the old name is
    removed; it is made again. Returns the files changed, under the mind's folder."""
    needle, wanted = f'/minds/{old}/'.encode(), f'/minds/{new}/'.encode()
    changed = []
    for path in start_tree(folder):
        try:
            if path.stat().st_size >= BIG:
                continue
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError(f'{path.relative_to(folder)} could not be read: {exc}') from exc
        if needle not in data or not allowed(path):
            continue
        if path.suffix == '.pyc':
            path.unlink()
        else:
            path.write_bytes(data.replace(needle, wanted))
        changed.append(str(path.relative_to(folder)))
    return changed


def still_named(folder: Path, old: str) -> list[str]:
    needle = f'/minds/{old}/'.encode()
    out = []
    for path in start_tree(folder):
        try:
            if path.stat().st_size < BIG and needle in path.read_bytes():
                out.append(str(path.relative_to(folder)))
        except OSError:
            out.append(str(path.relative_to(folder)) + ' (could not be read)')
    return out


def _read_log(path: Path) -> bytes:
    raw = path.read_bytes()
    if path.name.endswith('.zstd'):
        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw), read_across_frames=True).read()
    return raw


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


def _rewrite_header(path: Path, new_cwd: str) -> None:
    data = _read_log(path)
    first, newline, rest = data.partition(b'\n')
    header = json.loads(first)
    header['cwd'] = new_cwd
    out = json.dumps(header, separators=(',', ':'), ensure_ascii=False).encode() + newline + rest
    if path.name.endswith('.zstd'):
        out = zstandard.ZstdCompressor(write_checksum=True).compress(out)
    mode = path.stat().st_mode & 0o777
    temporary = path.with_name(path.name + '.moving')
    temporary.write_bytes(out)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def carry_conversations(folder: Path, old: str, new: str, moved: list) -> list[dict]:
    """dsh files each conversation under the folder it ran in and names that folder in the
    conversation's first line, and a conversation is found again only where both agree.
    So each conversation that ran under the old name is moved to the place its new folder
    names and its first line says so; its history is carried unchanged. `moved` is added to
    as each one is done, so an undo knows what to put back. Raises, naming the log, when one
    cannot be carried: the rename then fails and nothing is left under the new name."""
    root = folder / '.dsh' / 'sessions'
    if not root.is_dir():
        return moved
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
            if not isinstance(cwd, str) or swap(cwd, old, new) == cwd:
                continue
            new_cwd = swap(cwd, old, new)
            target = root / project_key(new_cwd) / session.name
            if target.exists():
                raise ValueError(f'the conversation {session.name} already exists under the new name')
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(session, target)
            moved.append({'from': str(session.relative_to(folder)), 'to': str(target.relative_to(folder)),
                          'old_cwd': cwd, 'new_cwd': new_cwd})
            try:
                _rewrite_header(target / log.name, new_cwd)
            except (ValueError, OSError, zstandard.ZstdError) as exc:
                raise ValueError(f'the conversation {session.name} could not be rewritten: {exc}') from exc
        try:
            project.rmdir()
        except OSError:
            pass
    return moved


def carry_conversations_back(folder: Path, moved: list) -> list[str]:
    problems = []
    for item in reversed(moved):
        source, target = folder / item['to'], folder / item['from']
        try:
            if source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(source, target)
            log = next((target / n for n in LOGS if (target / n).is_file()), None)
            if log is not None and _header_cwd(log) != item['old_cwd']:
                _rewrite_header(log, item['old_cwd'])
        except (ValueError, OSError, zstandard.ZstdError) as exc:
            problems.append(f"{item['to']}: {exc}")
    root = folder / '.dsh' / 'sessions'
    if root.is_dir():
        for project in root.iterdir():
            try:
                project.rmdir()
            except OSError:
                pass
    return problems


def put_right(folder: Path, old: str, new: str) -> dict:
    """Put right a stopped mind an older rename left half-named: its container file, its
    settings file, the files it reads at start and its conversations all come to spell the
    new name, and a mount that was written twice is written once. Run again on a mind
    already right, it changes nothing."""
    import yaml
    report = {'files': [], 'conversations': []}
    compose_path = folder / 'container' / 'compose.yaml'
    if compose_path.is_file():
        document = yaml.safe_load(compose_path.read_text())
        fixed = swap_everywhere(document, old, new)
        for service in (fixed.get('services') or {}).values():
            if isinstance(service.get('volumes'), list):
                service['volumes'] = one_of_each(service['volumes'])
        if fixed != document:
            compose_path.write_text(yaml.safe_dump(fixed, sort_keys=False))
            report['files'].append('container/compose.yaml')
    runtime_path = folder / 'runtime.yaml'
    if runtime_path.is_file():
        runtime = yaml.safe_load(runtime_path.read_text())
        fixed = swap_everywhere(runtime, old, new)
        if fixed != runtime:
            runtime_path.write_text(yaml.safe_dump(fixed, sort_keys=False))
            report['files'].append('runtime.yaml')
    report['files'] += rewrite_files(folder, old, new, lambda p: True)
    report['conversations'] = carry_conversations(folder, old, new, [])
    return report


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=put_right.__doc__)
    parser.add_argument('--folder', required=True, type=Path, help="the mind's folder, e.g. minds/torq")
    parser.add_argument('--old', required=True)
    parser.add_argument('--new', required=True)
    args = parser.parse_args()
    print(json.dumps(put_right(args.folder, args.old, args.new), indent=1))
