"""Regression tests for the replay start-up and shutdown fixes:

- the shared dataset pre-scan (build_snapshot_indexes) matches a per-device scan,
- an SHDR adapter stops promptly (its accept thread used to block until a 5 s join
  timeout on Linux),
- SIGTERM unwinds a busy worker through its teardown (it used to be ignored), and
  a SIGTERMed play worker stops its agent instead of orphaning it.

Datasets here are synthetic (sender="synthetic", placeholder UUIDs), never copied
from a capture.
"""

import json
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from mtconnect_explorer_client.schemas import PlayCreate, PlayDevice

from src.client import MtConnectClientFrame
from src.converter import (
    MtConnectDatasetReader,
    ScanCancelled,
    _DeviceStateFold,
    build_snapshot_indexes,
    dataset_duration,
)
from src.dataset import DataFrame, DatasetWriter

from .conftest import REPO_ROOT, requires_agent

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

_DEVICE_MODEL = """<Device id="{id}" name="{name}" uuid="uuid-{id}">
  <DataItems>
    <DataItem category="EVENT" id="{id}_avail" type="AVAILABILITY"/>
  </DataItems>
  <Components>
    <Axes id="{id}_axes">
      <Components>
        <Linear id="{id}_x" name="X">
          <DataItems>
            <DataItem category="SAMPLE" id="{id}_xpos" type="POSITION" units="MILLIMETER"/>
          </DataItems>
        </Linear>
      </Components>
    </Axes>
  </Components>
</Device>"""


def _probe_xml(devices: List[str]) -> str:
    models = "".join(_DEVICE_MODEL.format(id=d.lower(), name=d) for d in devices)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<MTConnectDevices xmlns="urn:mtconnect.org:MTConnectDevices:2.0">'
        '<Header creationTime="2026-01-01T00:00:00Z" sender="synthetic" instanceId="1" '
        'version="2.0" bufferSize="131072" assetBufferSize="1024" assetCount="0"/>'
        f"<Devices>{models}</Devices></MTConnectDevices>"
    )


def _streams_xml(values: Dict[str, Dict[str, str]], ts: datetime, seq: int) -> str:
    """One sample response; ``values`` maps device -> {"avail"|"xpos": value}."""
    stamp = ts.isoformat().replace("+00:00", "Z")
    streams = []
    for name, items in values.items():
        dev = name.lower()
        events = "".join(
            f'<Availability dataItemId="{dev}_avail" timestamp="{stamp}" '
            f'sequence="{seq}">{v}</Availability>'
            for k, v in items.items() if k == "avail"
        )
        samples = "".join(
            f'<Position dataItemId="{dev}_xpos" name="{dev}_xpos" timestamp="{stamp}" '
            f'sequence="{seq}">{v}</Position>'
            for k, v in items.items() if k == "xpos"
        )
        streams.append(
            f'<DeviceStream name="{name}" uuid="uuid-{dev}">'
            f'<ComponentStream component="Device" componentId="{dev}">'
            f"<Events>{events}</Events><Samples>{samples}</Samples>"
            "</ComponentStream></DeviceStream>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<MTConnectStreams xmlns="urn:mtconnect.org:MTConnectStreams:2.0">'
        f'<Header creationTime="{stamp}" sender="synthetic" instanceId="1" version="2.0" '
        f'bufferSize="131072" nextSequence="{seq + 1}" firstSequence="1" lastSequence="{seq}"/>'
        f"<Streams>{''.join(streams)}</Streams></MTConnectStreams>"
    )


def _write_dataset(path: Path, devices: List[str], seconds: int, step_s: float = 0.5) -> Path:
    """A RawMTConnect-v0.1 dataset: probe, then one sample frame every ``step_s``
    seconds. Devices change at different cadences, so some frames carry only one
    device and the per-device snapshots differ."""
    def frame(ts: datetime, kind: str, response: str) -> DataFrame:
        payload = MtConnectClientFrame(
            timestamp=ts, type=kind, parameters={"device": None},
            url=f"http://127.0.0.1:5000/{kind}", response=response,
        )
        return DataFrame(timestamp=ts, id="MtConnectClientFrame",
                         payload=payload.model_dump(mode="json"))

    writer = DatasetWriter("RawMTConnect-v0.1").open(str(path))
    try:
        writer.write(frame(T0, "probe", _probe_xml(devices)))
        n = int(seconds / step_s)
        for i in range(1, n + 1):
            ts = T0 + timedelta(seconds=i * step_s)
            values: Dict[str, Dict[str, str]] = {}
            for k, dev in enumerate(devices):
                if i % (k + 1):             # device k changes every (k+1)th frame
                    continue
                values[dev] = {"xpos": f"{i * (k + 1)}.5"}
                if i % 20 == 0:
                    values[dev]["avail"] = "AVAILABLE" if (i // 20) % 2 else "UNAVAILABLE"
            writer.write(frame(ts, "sample", _streams_xml(values, ts, i)))
    finally:
        writer.close()
    return path


def _reference_index(path: Path, device: str, interval_s: float):
    """The original single-device pre-scan (MtConnectDatasetReader per device),
    kept here as the oracle the shared scan must reproduce."""
    reader = MtConnectDatasetReader(device).open(str(path))
    try:
        reader.read_probe_device_model()
        fold = _DeviceStateFold()
        snapshots = []
        next_snap = interval_s
        start: Optional[datetime] = None
        while not reader.is_finished:
            offset = reader.next_offset
            ts, obs = reader.read()
            if start is None:
                start = ts
            while (ts - start).total_seconds() >= next_snap:
                snapshots.append((next_snap, offset, fold.snapshot()))
                next_snap += interval_s
            for o in obs:
                fold.apply(o)
    finally:
        reader.close()
    return snapshots, start


def _dump(snapshots):
    return [(t, off, [o.model_dump() for o in obs]) for t, off, obs in snapshots]


# --- shared pre-scan ----------------------------------------------------------
def test_shared_scan_matches_per_device_scan(tmp_path):
    devices = ["Alpha", "Beta", "Gamma"]
    ds = _write_dataset(tmp_path / "multi.jsonl", devices, seconds=60)
    progress: List[float] = []

    shared = build_snapshot_indexes(str(ds), devices, 10.0, progress=progress.append)

    assert set(shared) == set(devices)
    for dev in devices:
        ref_snaps, ref_start = _reference_index(ds, dev, 10.0)
        assert len(ref_snaps) == 5   # 10, 20, ..., 50 s within a 60 s pass
        assert _dump(shared[dev].snapshots) == _dump(ref_snaps), dev
        assert shared[dev].pass_frame_start == ref_start
        assert shared[dev].duration == pytest.approx(dataset_duration(str(ds)))
    # Devices really differ (otherwise the comparison above proves little).
    assert _dump(shared["Alpha"].snapshots) != _dump(shared["Beta"].snapshots)
    assert progress and progress[-1] == 1.0


def test_shared_scan_stops_when_asked(tmp_path):
    ds = _write_dataset(tmp_path / "multi.jsonl", ["Alpha", "Beta"], seconds=20)
    with pytest.raises(ScanCancelled):
        build_snapshot_indexes(str(ds), ["Alpha", "Beta"], 5.0, should_stop=lambda: True)


# --- SHDR adapter shutdown ----------------------------------------------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_shdr_adapter_stops_promptly():
    from src.shdr import ShdrAdapter, ShdrAdapterConfiguration

    adapter = ShdrAdapter(ShdrAdapterConfiguration(
        device="Alpha",
        device_model=_DEVICE_MODEL.format(id="alpha", name="Alpha"),
        host="127.0.0.1",
        port=_free_port(),
    )).start()
    started = time.monotonic()
    adapter.stop()
    assert time.monotonic() - started < 1.0
    assert not adapter._server_thread.is_alive()


# --- worker SIGTERM -----------------------------------------------------------
# A worker kind registered in a child process that busy-loops without polling
# stop_event (like a long dataset parse) and records its teardown in a marker file.
_BUSY_WORKER = """
import sys, time
sys.path.insert(0, {repo!r})
from pydantic import BaseModel
from src.services.hosts import register_worker
from src.services import worker_main

class Cfg(BaseModel):
    marker: str
    teardown_s: float

def busy(cfg, ctx):
    try:
        ctx.set_status("running")
        while True:
            sum(range(10000))
    finally:
        time.sleep(cfg.teardown_s)
        open(cfg.marker, "w").write("teardown complete")

register_worker("busy", busy, Cfg)
sys.exit(worker_main.run_worker("busy"))
"""


def _start_busy_worker(tmp_path: Path, teardown_s: float) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", _BUSY_WORKER.format(repo=str(REPO_ROOT))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        cwd=tmp_path,  # no config.json here, so default logging
    )
    marker = tmp_path / "marker"
    proc.stdin.write(json.dumps({"marker": str(marker), "teardown_s": teardown_s}) + "\n")
    proc.stdin.flush()
    for line in proc.stdout:   # wait until the worker is inside its busy loop
        if json.loads(line).get("status") == "running":
            return proc
    raise AssertionError("busy worker exited before running")


def _exit_record(proc: subprocess.Popen) -> dict:
    records = [json.loads(line) for line in proc.stdout.read().splitlines() if line.strip()]
    exits = [r for r in records if r.get("type") == "exit"]
    assert exits, records
    return exits[-1]


@posix_only
def test_sigterm_unwinds_worker_that_ignores_stop(tmp_path):
    # The parent's escalation: a graceful stop first (which this worker never
    # polls), then SIGTERM. SIGTERM used to only re-set the same stop flag.
    proc = _start_busy_worker(tmp_path, teardown_s=0.0)
    try:
        proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
        proc.stdin.flush()
        time.sleep(0.5)
        assert proc.poll() is None, "worker should still be busy after a graceful stop"

        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert (tmp_path / "marker").read_text() == "teardown complete"
        assert _exit_record(proc)["error"] is None
    finally:
        if proc.poll() is None:
            proc.kill()


@posix_only
def test_repeated_sigterm_does_not_cut_teardown_short(tmp_path):
    proc = _start_busy_worker(tmp_path, teardown_s=1.0)
    try:
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.3)                    # now inside the 1 s teardown
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert (tmp_path / "marker").read_text() == "teardown complete"
    finally:
        if proc.poll() is None:
            proc.kill()


@posix_only
@requires_agent
def test_sigterm_on_running_play_worker_stops_its_agent(client, clean_datasets):
    import psutil

    from src.services import datasets
    from src.services.play import play_manager

    devices = ["Alpha", "Beta"]
    name = "synthetic-two-device.jsonl"
    _write_dataset(datasets.ensure_dir() / name, devices, seconds=120)

    ports = client.ports(shdr_count=len(devices)).suggested
    sess = play_manager.start(PlayCreate(
        dataset=name,
        devices=[PlayDevice(device_name=d, shdr_port=p) for d, p in zip(devices, ports.shdr)],
        agent={"port": ports.agent},
    ))
    try:
        deadline = time.time() + 60
        while play_manager.get(sess.id).status != "running":
            assert play_manager.get(sess.id).status == "starting", play_manager.get(sess.id).error
            assert time.time() < deadline, "playback never reached running"
            time.sleep(0.2)

        worker = psutil.Process(play_manager.get(sess.id).handle._proc.pid)
        agents = [c for c in worker.children(recursive=True) if "agent" in c.name()]
        assert len(agents) == 1

        worker.send_signal(signal.SIGTERM)
        deadline = time.time() + 15
        while play_manager.get(sess.id).status not in ("finished", "error"):
            assert time.time() < deadline, "worker did not exit after SIGTERM"
            time.sleep(0.1)
        assert play_manager.get(sess.id).status == "finished"

        gone, alive = psutil.wait_procs(agents, timeout=5)
        assert not alive, "agent outlived its worker"
    finally:
        play_manager.delete(sess.id)
