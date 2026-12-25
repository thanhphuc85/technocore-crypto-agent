"""Job refresh-autolist (agent_cron.yml): tự gọi lần quét miner khi lần gần nhất quá 2 giờ, tách khỏi job giữ seed."""
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

ROOT = os.path.dirname(os.path.abspath(__file__))


def _wf(name):
    with open(os.path.join(ROOT, ".github", "workflows", name), encoding="utf-8") as f:
        return f.read()


def _jobs():
    body = _wf("agent_cron.yml").split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z-]*):\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def _script():
    return textwrap.dedent(_jobs()["refresh-autolist"].split("run: |\n", 1)[1])


def test_write_permission_is_kept_away_from_the_seed():
    jobs = _jobs()
    assert set(jobs) == {"refresh-autolist", "run-agent"}
    job = jobs["refresh-autolist"]
    assert re.search(r"^    permissions:\n      actions: write\n    steps:", job, re.M)
    assert "secrets." not in job and "uses:" not in job
    assert "actions: write" not in jobs["run-agent"] and "AGENT_PRIVATE_KEY" in jobs["run-agent"]
    assert "\npermissions:\n  contents: read\n\njobs:" in _wf("agent_cron.yml")


def test_scan_accepts_the_quiet_input_and_keeps_its_schedule():
    wf = _wf("miner_autolist.yml")
    assert "      quiet:\n" in wf and "!inputs.quiet && secrets.TELEGRAM_BOT_TOKEN" in wf and "cron: '41 2,8,14,20 * * *'" in wf


BASH = shutil.which("bash")


@pytest.mark.skipif(sys.platform != "linux" or not BASH, reason="script chạy trên runner Linux")
@pytest.mark.parametrize("last,read_ok,post_ok,posted,said", [
    (600, True, True, False, "chua can quet"),
    (7100, True, True, False, "chua can quet"),
    (7300, True, True, True, "da goi quet lai"),
    (None, True, True, True, "chua co"),
    (7300, False, True, False, "khong doc duoc"),
    (7300, True, False, True, "khong goi duoc"),
])
def test_refresh_script(tmp_path, last, read_ok, post_ok, posted, said):
    stamp = "" if last is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - last))
    gh = tmp_path / "gh"
    gh.write_text(f"""#!/bin/sh
echo "$@" >> "{tmp_path}/calls"
case "$*" in
  *dispatches*) exit {0 if post_ok else 1} ;;
  *) echo "{stamp}"; exit {0 if read_ok else 1} ;;
esac
""")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "REPO": "o/r", "MAX_AGE_SEC": "7200"}
    r = subprocess.run([BASH, "-eo", "pipefail", "-c", _script()], env=env, capture_output=True, text=True, timeout=30)
    calls = (tmp_path / "calls").read_text()
    assert r.returncode == 0 and said in r.stdout
    assert ("repos/o/r/actions/workflows/miner_autolist.yml/dispatches -f ref=main -f inputs[quiet]=true" in calls) is posted
