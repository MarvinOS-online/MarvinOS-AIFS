"""PID liveness for the MarvinOS Voice dictation flag."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "common"))
sys.path.insert(0, str(ROOT / "desktop" / "gnome"))

from marvinos_common.dictation_flag import (  # noqa: E402
    clear_flag,
    dictation_active,
    flag_path,
    parse_flag,
    proc_starttime,
    write_flag,
)
import dictation_flag as desktop_flag  # noqa: E402


def test_missing_and_empty_flags_are_inactive(tmp_path):
    assert dictation_active(home=tmp_path) is False
    path = flag_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("", encoding="utf-8")
    assert dictation_active(home=tmp_path) is False
    assert desktop_flag.dictation_active(home=tmp_path) is False


def test_live_pid_is_active_and_dead_pid_is_not(tmp_path):
    write_flag(home=tmp_path)
    assert dictation_active(home=tmp_path, uid=os.getuid()) is True
    assert desktop_flag.dictation_active(home=tmp_path, uid=os.getuid()) is True

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        write_flag(home=tmp_path, pid=child.pid, starttime=proc_starttime(child.pid))
        assert dictation_active(home=tmp_path) is True
    finally:
        child.kill()
        child.wait(timeout=5)
    deadline = time.time() + 2
    while time.time() < deadline and dictation_active(home=tmp_path):
        time.sleep(0.05)
    assert dictation_active(home=tmp_path) is False


def test_pid_reuse_starttime_mismatch_is_inactive(tmp_path):
    live = proc_starttime(os.getpid())
    assert live is not None
    path = flag_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"pid": os.getpid(), "starttime": live + 1}) + "\n",
        encoding="utf-8",
    )
    assert dictation_active(home=tmp_path) is False


def test_parse_flag_accepts_json_and_key_value():
    assert parse_flag('{"pid": 42, "starttime": 9}') == (42, 9)
    assert parse_flag("pid=42\nstarttime=9\n") == (42, 9)
    assert parse_flag("42") == (42, None)
    assert parse_flag("") is None
    assert parse_flag('{"pid": 1}') is None


def test_clear_flag_removes_file(tmp_path):
    write_flag(home=tmp_path)
    assert flag_path(home=tmp_path).is_file()
    clear_flag(home=tmp_path)
    assert not flag_path(home=tmp_path).exists()
    clear_flag(home=tmp_path)
