"""Keep tinygrad's lowered programs across model process starts.

tinygrad memoises lowering in `to_program_cache` for one process only, keyed by the AST content hash,
renderer and codegen config. A Chestnut start lowers the same host submissions on every boot.

Trust: the file lives in the runtime's private cache directory beside tinygrad.db, which tinygrad already
unpickles compiled binaries from; reads also require an owner-only regular file.
"""
import contextlib
import os
import pickle
import stat
from pathlib import Path

from openpilot.common.swaglog import cloudlog

FILENAME = 'programs.pkl'
FORMAT = 1
MAX_BYTES = 64 << 20


def _compiled(key, program) -> bool:
  from tinygrad.uop.ops import Ops, ProgramInfo, UOp
  return (isinstance(key, tuple) and isinstance(program, UOp) and program.op is Ops.PROGRAM and
          isinstance(program.arg, ProgramInfo) and bool(program.src) and program.src[-1].op is Ops.BINARY)


def _read_private(path: Path) -> bytes:
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
  with os.fdopen(fd, 'rb') as source:
    status = os.fstat(source.fileno())
    if (not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid() or stat.S_IMODE(status.st_mode) & 0o022 or
        status.st_size > MAX_BYTES):
      raise ValueError('Program cache must be a private regular file within the size bound')
    return source.read(MAX_BYTES + 1)


def _write_private(path: Path, data: bytes) -> None:
  temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
  fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
  try:
    with os.fdopen(fd, 'wb') as target:
      target.write(data)
      target.flush()
      os.fsync(target.fileno())
    os.replace(temporary, path)
  except BaseException:
    temporary.unlink(missing_ok=True)
    raise
  directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
  try:
    os.fsync(directory)
  finally:
    os.close(directory)


class ProgramCache:
  def __init__(self, directory: Path):
    self.path = Path(directory) / FILENAME
    self.known: frozenset[tuple] = frozenset()

  def restore(self) -> int:
    """Seed tinygrad's program cache from disk. Returns the number of programs restored."""
    from tinygrad.codegen import to_program_cache
    try:
      entries = self._read_entries()
    except FileNotFoundError:
      return 0
    except OSError:
      cloudlog.exception("program cache unavailable")
      return 0
    # The cache only saves time: unreadable contents of any kind fall back to normal lowering, never a failed start.
    except Exception:
      cloudlog.exception("discarding unreadable program cache")
      with contextlib.suppress(OSError):
        self.path.unlink(missing_ok=True)
      return 0
    for key, program in entries.items():
      to_program_cache.setdefault(key, program)
    self.known = frozenset(entries)
    return len(entries)

  def persist(self) -> int:
    """Write every compiled program when this process lowered new ones. Returns the number written."""
    try:
      return self._write_entries()
    # A loaded model must still start when its cache cannot be saved.
    except Exception:
      cloudlog.exception("program cache persist failed")
      return 0

  def _read_entries(self) -> dict:
    envelope = pickle.loads(_read_private(self.path))
    if not isinstance(envelope, dict) or envelope.get('format') != FORMAT or not isinstance(envelope.get('entries'), list):
      raise ValueError('Unknown program cache format')
    entries = dict(pickle.loads(blob) for blob in envelope['entries'])
    if not all(_compiled(key, program) for key, program in entries.items()):
      raise ValueError('Program cache holds an uncompiled entry')
    return entries

  def _write_entries(self) -> int:
    from tinygrad.codegen import to_program_cache
    compiled = {key: program for key, program in to_program_cache.items() if _compiled(key, program)}
    if compiled.keys() <= self.known:
      return 0
    blobs = []
    for key, program in compiled.items():
      try:
        blobs.append(pickle.dumps((key, program), protocol=pickle.HIGHEST_PROTOCOL))
      except (pickle.PicklingError, TypeError, AttributeError) as e:
        cloudlog.warning("program cache skipped an unpicklable program: %s", e)
    data = pickle.dumps({'format': FORMAT, 'entries': blobs}, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > MAX_BYTES:
      cloudlog.warning("program cache of %d bytes exceeds its bound; not persisted", len(data))
      return 0
    _write_private(self.path, data)
    self.known = frozenset(compiled)
    return len(blobs)
