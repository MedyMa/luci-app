#!/usr/bin/env python3
"""Verify the installed Traffic cache protocol without a live NPU or router."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile

package = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as name:
    work = Path(name)
    cli = work / "npu-cache"
    provider = work / "provider"
    tick = work / "uptime"
    count = work / "reads"
    cache = work / "npu.json"
    env = dict(os.environ, TRAFFIC_PROC_UPTIME=str(tick))
    subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    package / "src/npu-cache.c", "-ljson-c", "-o", cli], check=True)
    good = dict(schema=4, npu={}, tunnels={}, accounting={})
    raw = json.dumps(good)

    def fake(body):
        provider.write_text("#!/bin/sh\necho ok >> reads\n" + body + "\n")
        provider.chmod(0o700)

    def call(mode="rpc"):
        out = subprocess.check_output([cli, work, provider, mode], cwd=work, env=env, timeout=4)
        if mode == "rpc":
            return json.loads(out)
        assert not out

    tick.write_text("4500000.12 0\n")
    assert call()["coverage"] == "collector_pending"
    fake(f"sleep .1\necho '{raw}'")
    with ThreadPoolExecutor(4) as readers:
        batch = list(readers.map(lambda _: call(), range(4)))
    assert all(row["age_ms"] == 0 and row["sample_mono_ms"] == 4500000120 for row in batch)
    assert count.read_text() == "ok\n"
    tick.write_text("4500015.11999 0\n")
    assert call()["age_ms"] == 14999 and count.read_text() == "ok\n"
    tick.write_text("4500015.12 0\n")
    fake(f"echo '4500027.12 0' > uptime\necho '{raw}'")
    assert call()["age_ms"] == 12000
    saved = cache.read_bytes()
    tick.write_text("4500035.12 0\n")
    for body in ["echo '{}'", f"echo '{raw}'\nexit 1", f"echo '{raw} garbage'",
                 "head -c 131073 /dev/zero", "echo '" + raw[:-1] + ",\"bad\":NaN}'",
                 "exec 1>&-\nsleep 6",
                 *(f"echo '{json.dumps({**good, key: 1})}'" for key in
                   ("sample_mono_ms", "sampled_at", "age_ms"))]:
        fake(body)
        assert call()["age_ms"] == 20000 and cache.read_bytes() == saved
    fake(f"echo '{raw}'")
    with (work / "npu.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        call("collect")
        assert cache.read_bytes() == saved
    call("collect")
    assert call()["age_ms"] == 0
    assert "age_ms" not in json.loads(cache.read_bytes())
    provider.unlink()
    tick.write_text("0.1 0\n")
    assert call()["coverage"] == "collector_invalid"
    for version in [2, 3, 4]:
        cache.write_text(json.dumps({**good, "schema": version}))
        assert call() == {**good, "schema": version}
    for wrong in [dict(schema=True), dict(sample_mono_ms=True), dict(tunnels=[]), dict(age_ms=0)]:
        cache.write_text(json.dumps({**good, **wrong}))
        assert call()["coverage"] == "collector_invalid"
    cache.unlink()
    cache.symlink_to(tick)
    assert call()["coverage"] == "collector_invalid"
    print("Native NPU cache fixtures passed")
