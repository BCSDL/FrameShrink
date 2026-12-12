import subprocess
import sys
import threading
import time

import psutil
import pytest

from compressor.control import TaskControl
from compressor.engine import Cancelled, _lines
from compressor.hardware import ResourceGovernor


def test_pause_resume_and_live_budget_on_real_process(tmp_path):
    counter = tmp_path / "counter.txt"
    script = "import pathlib,sys,time\np=pathlib.Path(sys.argv[1])\ni=0\nwhile True:\n i+=1\n p.write_text(str(i))\n time.sleep(.015)\n"
    process = subprocess.Popen([sys.executable, "-c", script, str(counter)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    control = TaskControl()
    governor = ResourceGovernor(process, 100, control).start()
    try:
        deadline = time.monotonic() + 5
        while not counter.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        control.pause(True)
        time.sleep(.25)
        before = counter.read_text()
        clock = control.active_clock()
        time.sleep(.35)
        assert counter.read_text() == before
        assert control.active_clock() == clock
        control.set_percent(25)
        assert control.percent == 25
        control.pause(False)
        time.sleep(.8)
        assert int(counter.read_text()) > int(before)
        control.pause(True)
        time.sleep(.15)
    finally:
        # Stopping the governor must release an owned suspension even while paused.
        governor.stop()
        assert psutil.Process(process.pid).status() != psutil.STATUS_STOPPED
        process.kill()
        process.wait()


def test_cancelling_paused_stream_terminates_without_deadlock():
    control = TaskControl()
    got_line = threading.Event()
    errors = []
    def run():
        try:
            for _ in _lines([sys.executable, "-u", "-c", "import time\nwhile True:\n print('tick')\n time.sleep(.05)"], control):
                got_line.set()
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    assert got_line.wait(5)
    control.pause(True)
    time.sleep(.2)
    control.set()
    thread.join(5)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], Cancelled)
