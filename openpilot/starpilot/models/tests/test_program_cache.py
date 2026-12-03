"""Persistent tinygrad program cache; host CPU kernels stand in for Chestnut submissions."""
import itertools
import os
import pickle
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from tinygrad import Tensor
from tinygrad.codegen import to_program_cache
from tinygrad.uop.ops import Ops, UOp

from openpilot.starpilot.models.runtime_bridge import runtime
from openpilot.starpilot.models.runtime_bridge.program_cache import FILENAME, FORMAT, ProgramCache

REPO = Path(__file__).resolve().parents[4]


@pytest.fixture
def isolated_programs():
  saved = dict(to_program_cache)
  to_program_cache.clear()
  yield to_program_cache
  to_program_cache.clear()
  to_program_cache.update(saved)


_unique_scales = itertools.count(2)


def lower_one_kernel() -> None:
  (Tensor(np.arange(16, dtype=np.float32), device="CPU") * next(_unique_scales) + 1).realize()


def test_restored_programs_skip_lowering_in_a_new_process(tmp_path):
  script = textwrap.dedent("""
    import sys
    from pathlib import Path
    from unittest.mock import patch
    import numpy as np
    from tinygrad import Tensor
    from openpilot.starpilot.models.runtime_bridge.program_cache import ProgramCache

    cache = ProgramCache(Path(sys.argv[1]))
    if sys.argv[2] == "warm":
      assert cache.restore() > 0
      with patch("tinygrad.codegen.do_to_program", side_effect=AssertionError("lowered a cached program")):
        result = (Tensor(np.arange(16, dtype=np.float32), device="CPU") * 3 + 1).numpy()
    else:
      result = (Tensor(np.arange(16, dtype=np.float32), device="CPU") * 3 + 1).numpy()
      assert cache.persist() > 0
    assert result[-1] == 46.0
  """)
  env = os.environ | {"DEV": "CPU", "CACHEDB": str(tmp_path / "tinygrad.db")}
  for phase in ("cold", "warm"):
    subprocess.run([sys.executable, "-c", script, str(tmp_path), phase], check=True, env=env, cwd=REPO)


def test_persist_writes_only_when_new_programs_were_lowered(tmp_path, isolated_programs):
  lower_one_kernel()
  cache = ProgramCache(tmp_path)
  assert cache.persist() == len(isolated_programs) > 0
  written = (tmp_path / FILENAME).stat().st_mtime_ns

  reloaded = ProgramCache(tmp_path)
  assert reloaded.restore() == len(isolated_programs)
  assert reloaded.persist() == 0
  assert (tmp_path / FILENAME).stat().st_mtime_ns == written

  lower_one_kernel()
  assert reloaded.persist() == len(isolated_programs)


def test_persisted_file_is_owner_only(tmp_path, isolated_programs):
  lower_one_kernel()
  ProgramCache(tmp_path).persist()
  assert (tmp_path / FILENAME).stat().st_mode & 0o777 == 0o600
  assert [p.name for p in tmp_path.iterdir()] == [FILENAME]


def test_uncompiled_programs_are_not_persisted(tmp_path, isolated_programs):
  isolated_programs[("uncompiled",)] = UOp(Ops.SINK)
  assert ProgramCache(tmp_path).persist() == 0
  assert not (tmp_path / FILENAME).exists()


@pytest.mark.parametrize("content", [b"", b"not a pickle", pickle.dumps({"format": FORMAT + 1, "entries": []}),
                                     pickle.dumps({"format": FORMAT, "entries": [pickle.dumps((("k",), UOp(Ops.SINK)))]})])
def test_unreadable_cache_is_discarded_without_failing_startup(tmp_path, isolated_programs, content):
  path = tmp_path / FILENAME
  path.write_bytes(content)
  path.chmod(0o600)
  assert ProgramCache(tmp_path).restore() == 0
  assert not path.exists()
  assert not isolated_programs


def test_writable_by_others_is_refused(tmp_path, isolated_programs):
  lower_one_kernel()
  ProgramCache(tmp_path).persist()
  isolated_programs.clear()
  (tmp_path / FILENAME).chmod(0o622)
  assert ProgramCache(tmp_path).restore() == 0
  assert not isolated_programs


def test_symlinked_cache_is_not_followed(tmp_path, isolated_programs):
  lower_one_kernel()
  target = tmp_path / "elsewhere"
  target.mkdir()
  ProgramCache(target).persist()
  isolated_programs.clear()
  (tmp_path / FILENAME).symlink_to(target / FILENAME)
  assert ProgramCache(tmp_path).restore() == 0
  assert not isolated_programs
  assert (tmp_path / FILENAME).is_symlink()


def test_missing_cache_restores_nothing(tmp_path, isolated_programs):
  assert ProgramCache(tmp_path).restore() == 0


@pytest.mark.parametrize("selection", [None, {"role": "monitoring", "cache": "/data/x"},
                                       {"role": "driving", "cache": "/data/x", "purpose": "compiler"}])
def test_only_driving_inference_gets_a_program_cache(selection):
  with patch.object(runtime, "_selection", selection):
    assert runtime.driving_program_cache() is None


def test_driving_program_cache_lives_in_the_runtime_cache():
  with patch.object(runtime, "_selection", {"role": "driving", "cache": "/data/starpilot-model-runtime/r/driving/m"}):
    cache = runtime.driving_program_cache()
  assert cache is not None
  assert cache.path == Path("/data/starpilot-model-runtime/r/driving/m") / FILENAME


def _raise_unexpected():
  raise RuntimeError("unexpected unpickling failure")


class RaisesWhenLoaded:
  def __reduce__(self):
    return _raise_unexpected, ()


def test_any_unpickling_failure_discards_the_cache_without_failing_startup(tmp_path, isolated_programs):
  path = tmp_path / FILENAME
  path.write_bytes(pickle.dumps({"format": FORMAT, "entries": [pickle.dumps(RaisesWhenLoaded())]}))
  path.chmod(0o600)
  assert ProgramCache(tmp_path).restore() == 0
  assert not path.exists()
  assert not isolated_programs


def test_failed_persist_never_fails_the_loaded_model(tmp_path, isolated_programs):
  lower_one_kernel()
  with patch("openpilot.starpilot.models.runtime_bridge.program_cache._write_private", side_effect=OSError("disk full")):
    assert ProgramCache(tmp_path).persist() == 0
  with patch("openpilot.starpilot.models.runtime_bridge.program_cache.pickle.dumps", side_effect=RecursionError):
    assert ProgramCache(tmp_path).persist() == 0
  assert not (tmp_path / FILENAME).exists()
