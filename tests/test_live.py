"""Live job (SMOKE S3-1 with the real CLI): `opencode run` end to end.

Skipped by default; run with `uv run pytest -q -m live`. Needs the opencode CLI
and network access (CI has neither), so it is excluded from the normal suite.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from device_gateway.config import Config
from device_gateway.providers.jobs import JobManager


@pytest.mark.live
@pytest.mark.skipif(shutil.which("opencode") is None, reason="opencode CLI not installed")
def test_opencode_real_job(dg_home: Path, tmp_path: Path):
    m = JobManager(Config())  # built-in opencode template
    m.start_worker()
    try:
        r = m.start("opencode", "reply with exactly: DG_OK", cwd=str(tmp_path))
        assert r["ok"], r
        deadline = time.time() + 180
        cursor, out = 0, ""
        while time.time() < deadline:
            st = m.status(r["job_id"], cursor=cursor)
            cursor = st["next_cursor"]
            out += st["new_output"]
            if st["state"] == "done":
                assert st["exit_code"] == 0
                assert "DG_OK" in out, f"agent output: {out[-2000:]!r}"
                return
            if st["state"] in ("failed", "cancelled"):
                pytest.fail(f"job {st['state']} (exit {st.get('exit_code')}): {out[-2000:]!r}")
            time.sleep(2)
        m.cancel(r["job_id"])
        pytest.fail(f"opencode job did not finish in 180s; output so far: {out[-2000:]!r}")
    finally:
        m.close()
