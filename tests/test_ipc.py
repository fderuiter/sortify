import asyncio
import json
import os
import re
import sys
import time
from unittest import mock

import pytest

from smart_autosorter.core.daemon import ContinuousWatchdogDaemon, DaemonState
from smart_autosorter.core.ipc import (
    DaemonIPCClient,
    DaemonIPCServer,
    get_daemons_dir,
    get_pid_file_path,
    is_process_alive,
    read_pid_file,
)
from smart_autosorter.main import build_parser, handle_daemon_command

pytestmark = pytest.mark.cross_platform


class DummySettings:
    def __init__(self):
        self.MAX_QUEUE_CAPACITY = 100
        self.MAX_WORKERS = 2
        self.DEDUP_WINDOW = 0.1
        self.RECONCILIATION_INTERVAL = 60.0
        self.LOG_FILE = "test.log"
        self.CONFLICT_POLICY = "rename"
        self.MAX_FOLDERS = 10
        self.STOP_WORDS = set()
        self.AI_CONSENT_GRANTED = False
        self.POLICIES = []

    def load(self):
        pass


def test_is_process_alive():
    current_pid = os.getpid()
    assert is_process_alive(current_pid) is True
    assert is_process_alive(999999) is False
    assert is_process_alive(-1) is False


@pytest.mark.anyio
async def test_ipc_server_lifecycle_and_lockfile(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    server = DaemonIPCServer(daemon)

    await server.start()

    try:
        assert server.is_running is True
        pid_file = get_pid_file_path(str(tmp_path), create_dir=False)
        assert os.path.exists(pid_file)
        # Watched folder must contain zero lockfiles or sockets
        assert not (tmp_path / ".autosorter.pid").exists()
        assert not (tmp_path / ".autosorter.sock").exists()

        pid_info = read_pid_file(str(tmp_path))
        assert pid_info is not None
        assert pid_info["pid"] == os.getpid()
        assert pid_info["base_dir"] == str(tmp_path)
        assert "socket_path" in pid_info

        if sys.platform != "win32":
            daemons_mode = os.stat(get_daemons_dir(create=False)).st_mode & 0o777
            assert daemons_mode == 0o700
            mode = os.stat(server.socket_path).st_mode & 0o777
            assert mode == 0o700
            pid_mode = os.stat(pid_file).st_mode & 0o777
            assert pid_mode == 0o600

        assert "auth_token" in pid_info
        assert isinstance(pid_info["auth_token"], str)
        assert len(pid_info["auth_token"]) == 64
        assert server.auth_token == pid_info["auth_token"]

        # Attempting to start another server for same directory should fail due to lockfile
        daemon2 = ContinuousWatchdogDaemon(settings, str(tmp_path))
        server2 = DaemonIPCServer(daemon2)
        with pytest.raises(RuntimeError, match="Daemon is already running"):
            await server2.start()

    finally:
        server.stop()
        assert not os.path.exists(get_pid_file_path(str(tmp_path), create_dir=False))
        assert not (tmp_path / ".autosorter.pid").exists()
        assert not (tmp_path / ".autosorter.sock").exists()


@pytest.mark.anyio
async def test_ipc_stale_lockfile_cleanup(tmp_path):
    # Write a fake stale lockfile with non-existent PID in centralized daemons dir
    stale_pid = 999999
    daemons_dir = get_daemons_dir(create=True)
    fake_sock = os.path.join(daemons_dir, "stale_test.sock")
    with open(fake_sock, "w", encoding="utf-8") as f:
        f.write("")
    pid_file = get_pid_file_path(str(tmp_path), create_dir=True)
    with open(pid_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "pid": stale_pid,
                "socket_path": fake_sock,
                "base_dir": str(tmp_path),
                "start_time": time.time() - 100,
            },
            f,
        )

    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    server = DaemonIPCServer(daemon)

    # Should clean up stale files and start successfully
    await server.start()
    try:
        pid_info = read_pid_file(str(tmp_path))
        assert pid_info["pid"] == os.getpid()
    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_requests_status_health_metrics_pause_resume(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon._start_time = time.time() - 10.0
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    await server.start()

    client = DaemonIPCClient(str(tmp_path))

    try:
        # Test status endpoint
        status_res = await client.send_command("status")
        assert status_res["status"] == "running"
        assert status_res["is_paused"] is False
        assert status_res["pid"] == os.getpid()
        assert status_res["base_dir"] == str(tmp_path)
        assert status_res["queue_depth"] == 0

        # Test health endpoint
        health_res = await client.send_command("health")
        assert health_res["status"] == "ok"
        assert health_res["queue_full"] is False

        # Test metrics endpoint
        metrics_res = await client.send_command("metrics")
        assert metrics_res["events_enqueued"] == 0
        assert metrics_res["events_processed"] == 0

        # Test pause endpoint
        pause_res = await client.send_command("pause")
        assert pause_res["status"] == "paused"
        assert daemon.is_paused is True

        status_after_pause = await client.send_command("status")
        assert status_after_pause["status"] == "paused"
        assert status_after_pause["is_paused"] is True

        # Test resume endpoint
        resume_res = await client.send_command("resume")
        assert resume_res["status"] == "resumed"
        assert daemon.is_paused is False

    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_stop_endpoint(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    await server.start()

    client = DaemonIPCClient(str(tmp_path))

    with mock.patch.object(daemon, "stop") as mock_stop:
        stop_res = await client.send_command("stop")
        assert stop_res["status"] == "stopping"

        await asyncio.sleep(0.2)
        mock_stop.assert_called_once()

    server.stop()


def test_cli_daemon_control_commands(tmp_path, capsys):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.start()

    try:
        # CLI: python -m smart_autosorter.main daemon status <dir>
        parser = build_parser()
        args = parser.parse_args(["daemon", "status", str(tmp_path)])
        handle_daemon_command(args, settings)

        out, _ = capsys.readouterr()
        assert "Daemon Status" in out
        assert "RUNNING" in out

        # CLI: python -m smart_autosorter.main daemon pause <dir>
        args = parser.parse_args(["daemon", "pause", str(tmp_path)])
        handle_daemon_command(args, settings)
        assert daemon.is_paused is True

        # CLI: python -m smart_autosorter.main daemon resume <dir>
        args = parser.parse_args(["daemon", "resume", str(tmp_path)])
        handle_daemon_command(args, settings)
        assert daemon.is_paused is False

        # CLI: python -m smart_autosorter.main daemon health <dir>
        args = parser.parse_args(["daemon", "health", str(tmp_path)])
        handle_daemon_command(args, settings)
        out, _ = capsys.readouterr()
        assert "Daemon Health Check" in out

        # CLI: python -m smart_autosorter.main daemon metrics <dir>
        args = parser.parse_args(["daemon", "metrics", str(tmp_path)])
        handle_daemon_command(args, settings)
        out, _ = capsys.readouterr()
        assert "Daemon Metrics" in out

    finally:
        daemon.stop()


@pytest.mark.anyio
async def test_ipc_drop_endpoint(tmp_path):
    settings = DummySettings()
    settings.PROTECTED_PATHS = [str(tmp_path / "protected")]
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    await server.start()

    client = DaemonIPCClient(str(tmp_path))

    try:
        # Create a sample file to drop
        drop_file = tmp_path / "sample.pdf"
        drop_file.write_text("sample document content")

        # Test drop endpoint with valid file
        drop_res = await client.send_command(
            "drop", {"paths": [str(drop_file)], "dry_run": True}
        )
        assert drop_res["status"] == "success"
        assert drop_res["processed_count"] == 1

        # Test drop endpoint with protected path
        prot_file = tmp_path / "protected" / "secret.txt"
        prot_file.parent.mkdir(parents=True, exist_ok=True)
        prot_file.write_text("secret")

        with pytest.raises(RuntimeError, match="Protected path blocked"):
            await client.send_command("drop", {"paths": [str(prot_file)]})

        # Test drop endpoint with empty paths list
        with pytest.raises(RuntimeError, match="Missing required 'paths'"):
            await client.send_command("drop", {"paths": []})

        # Test drop endpoint with ignored-only .crdownload path
        crdownload_file = tmp_path / "partial.crdownload"
        crdownload_file.write_text("downloading")
        with pytest.raises(RuntimeError, match="Ignored path pattern"):
            await client.send_command("drop", {"paths": [str(crdownload_file)]})

        # Test mixed IPC drop keeps errors=[] and returns validated_paths
        mixed_res = await client.send_command(
            "drop",
            {
                "paths": [
                    str(drop_file),
                    str(tmp_path / "missing.txt"),
                    str(crdownload_file),
                    str(prot_file),
                ],
                "dry_run": True,
            },
        )
        assert mixed_res["status"] == "success"
        assert mixed_res["errors"] == []
        assert mixed_res["validated_paths"] == [str(drop_file.resolve())]

    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_token_authentication_rejection(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    await server.start()

    try:
        assert server.auth_token is not None
        assert len(server.auth_token) == 64

        # Helper to send a raw JSON-RPC string and read response
        async def send_raw_payload(payload_dict: dict) -> dict:
            if server.socket_path.startswith("tcp://"):
                host, port_str = server.socket_path[6:].split(":")
                reader, writer = await asyncio.open_connection(host, int(port_str))
            else:
                reader, writer = await asyncio.open_unix_connection(server.socket_path)

            try:
                msg = (json.dumps(payload_dict) + "\n").encode("utf-8")
                writer.write(msg)
                await writer.drain()
                line = await reader.readline()
                return json.loads(line.decode("utf-8"))
            finally:
                writer.close()
                await writer.wait_closed()

        # 1. Request without auth token should be rejected with -32001
        no_token_req = {
            "jsonrpc": "2.0",
            "id": 101,
            "method": "status",
            "params": {},
        }
        res = await send_raw_payload(no_token_req)
        assert "error" in res
        assert res["error"]["code"] in (-32001, -32600)
        assert res["id"] == 101

        # 2. Request with incorrect auth token should be rejected with -32001
        wrong_token_req = {
            "jsonrpc": "2.0",
            "id": 102,
            "method": "status",
            "params": {"auth_token": "0" * 64},
        }
        res2 = await send_raw_payload(wrong_token_req)
        assert "error" in res2
        assert res2["error"]["code"] in (-32001, -32600)
        assert res2["id"] == 102

        # 3. Request with valid token at top level should succeed
        valid_top_token_req = {
            "jsonrpc": "2.0",
            "id": 103,
            "method": "status",
            "auth_token": server.auth_token,
            "params": {},
        }
        res3 = await send_raw_payload(valid_top_token_req)
        assert "result" in res3
        assert res3["result"]["status"] == "running"
        assert res3["id"] == 103

        # 4. Request with valid token inside params should succeed
        valid_params_token_req = {
            "jsonrpc": "2.0",
            "id": 104,
            "method": "health",
            "params": {"auth_token": server.auth_token},
        }
        res4 = await send_raw_payload(valid_params_token_req)
        assert "result" in res4
        assert res4["result"]["status"] == "ok"
        assert res4["id"] == 104

        # 5. Client sending command with invalid explicit token should fail
        client = DaemonIPCClient(str(tmp_path))
        with pytest.raises(RuntimeError, match="Unauthorized"):
            await client.send_command("status", params={"auth_token": "invalid_token"})

    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_umask_restoration(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Umask test is POSIX only")

    # Set an initial known umask
    initial_umask = 0o022
    previous_umask = os.umask(initial_umask)

    try:
        settings = DummySettings()
        daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
        server = DaemonIPCServer(daemon)

        await server.start()
        try:
            # Check current umask after server.start() has completed
            current_umask = os.umask(0)
            os.umask(current_umask)  # restore immediately
            assert current_umask == initial_umask
        finally:
            server.stop()
    finally:
        os.umask(previous_umask)


@pytest.mark.anyio
async def test_ipc_tcp_loopback_authentication(tmp_path):
    """Test TCP loopback server behavior (Windows path) including token verification."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    with mock.patch("sys.platform", "win32"):
        await server.start()

    try:
        assert server.socket_path.startswith("tcp://127.0.0.1:")
        assert server.auth_token is not None

        host, port_str = server.socket_path[6:].split(":")
        port = int(port_str)

        # 1. Unauthenticated request directly to TCP socket
        reader, writer = await asyncio.open_connection(host, port)
        try:
            req = {"jsonrpc": "2.0", "id": 1, "method": "status", "params": {}}
            writer.write((json.dumps(req) + "\n").encode("utf-8"))
            await writer.drain()
            line = await reader.readline()
            res = json.loads(line.decode("utf-8"))
            assert "error" in res
            assert res["error"]["code"] in (-32001, -32600)
        finally:
            writer.close()
            await writer.wait_closed()

        # 2. Authenticated client over TCP
        client = DaemonIPCClient(str(tmp_path))
        status_res = await client.send_command("status")
        assert status_res["status"] == "running"

        # 3. Unauthorized client over TCP
        with pytest.raises(RuntimeError, match="Unauthorized"):
            await client.send_command("status", params={"auth_token": "bad_token"})

    finally:
        server.stop()


def test_daemon_activity_ring_buffer_eviction_and_ordering(tmp_path):
    """Ring buffer evicts oldest entries at capacity (200) and returns newest-first records."""
    from smart_autosorter.config import AppSettings

    settings = AppSettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))

    total_written = 225
    for idx in range(total_written):
        daemon._record_activity(
            "triaged",
            str(tmp_path / f"doc_{idx}.txt"),
            f"Fast-path rule #{idx}",
        )

    snapshot = daemon.get_recent_events()
    assert snapshot["capacity"] == ContinuousWatchdogDaemon.ACTIVITY_BUFFER_CAPACITY
    assert snapshot["total_buffered"] == 200
    assert snapshot["count"] == 200

    events = snapshot["events"]
    assert events[0]["file_path"].endswith("doc_224.txt")
    assert events[-1]["file_path"].endswith("doc_25.txt")
    assert events[0]["outcome"] == "triaged"
    assert events[0]["reason"] == "Fast-path rule #224"
    assert "T" in events[0]["timestamp"]

    limited = daemon.get_recent_events(limit=5)
    assert limited["count"] == 5
    assert limited["total_buffered"] == 200
    assert [e["file_path"] for e in limited["events"]] == [
        str(tmp_path / f"doc_{i}.txt") for i in range(224, 219, -1)
    ]

    empty = daemon.get_recent_events(limit=0)
    assert empty["events"] == []
    assert empty["count"] == 0

    # Long multi-line reasons are sanitized and truncated
    daemon._record_activity(
        "error", str(tmp_path / "long.txt"), "line1\n" + ("x" * 400)
    )
    latest = daemon.get_recent_events(limit=1)["events"][0]
    assert "\n" not in latest["reason"]
    assert len(latest["reason"]) <= ContinuousWatchdogDaemon.MAX_ACTIVITY_REASON_LENGTH


def test_daemon_activity_records_skip_drop_and_defer(tmp_path):
    """Daemon records structured activity entries for skipped, dropped, and deferred events."""
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.daemon import FileChangeEvent

    settings = AppSettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.max_queue_capacity = 1
    daemon.dedup_window = 60.0
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=1)

    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    file_a.write_text("hello", encoding="utf-8")
    file_b.write_text("world", encoding="utf-8")

    ev_a = FileChangeEvent(
        event_type="created", file_path=str(file_a), timestamp=time.time()
    )
    assert daemon.enqueue_event(ev_a) is True

    # Rapid duplicate should be skipped and recorded
    ev_a_dup = FileChangeEvent(
        event_type="modified", file_path=str(file_a), timestamp=time.time()
    )
    assert daemon.enqueue_event(ev_a_dup) is False

    # Second distinct file exceeds queue capacity 1 -> dropped
    ev_b = FileChangeEvent(
        event_type="created", file_path=str(file_b), timestamp=time.time()
    )
    assert daemon.enqueue_event(ev_b) is False

    # Quiescence retry exhaustion -> deferred
    norm_b = os.path.normcase(str(file_b))
    daemon._quiescence_retries[norm_b] = daemon.MAX_QUIESCENCE_RETRIES
    assert daemon._schedule_quiescence_requeue(str(file_b)) is False

    outcomes = [e["outcome"] for e in daemon.get_recent_events()["events"]]
    assert outcomes == ["deferred", "dropped", "skipped"]


@pytest.mark.anyio
async def test_ipc_recent_events_dispatch_and_limit(tmp_path):
    """DaemonIPCServer dispatches recent_events with optional limit and validates invalid limits."""
    from smart_autosorter.config import AppSettings

    settings = AppSettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._record_activity("triaged", str(tmp_path / "first.pdf"), "Fast-path moved")
    daemon._record_activity("quarantined", str(tmp_path / "second.pdf"), "QUARANTINED")
    daemon._record_activity("dropped", str(tmp_path / "third.pdf"), "Queue full")

    server = DaemonIPCServer(daemon)
    await server.start()
    client = DaemonIPCClient(str(tmp_path))

    try:
        all_res = await client.send_command("recent_events")
        assert all_res["count"] == 3
        assert all_res["total_buffered"] == 3
        assert [e["outcome"] for e in all_res["events"]] == [
            "dropped",
            "quarantined",
            "triaged",
        ]

        lim_res = await client.send_command("recent_events", params={"limit": 2})
        assert lim_res["count"] == 2
        assert lim_res["total_buffered"] == 3
        assert [e["outcome"] for e in lim_res["events"]] == ["dropped", "quarantined"]

        zero_res = await client.send_command("recent_events", params={"limit": 0})
        assert zero_res["count"] == 0
        assert zero_res["events"] == []

        with pytest.raises(RuntimeError, match="non-negative"):
            await client.send_command("recent_events", params={"limit": -1})

        with pytest.raises(RuntimeError, match="integer"):
            await client.send_command("recent_events", params={"limit": "5"})

        with pytest.raises(RuntimeError, match="integer"):
            await client.send_command("recent_events", params={"limit": True})
    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_client_offloads_pid_and_liveness_checks_off_event_loop(tmp_path):
    """DaemonIPCClient.send_command executes read_pid_file and is_process_alive off the event loop thread."""
    import threading

    loop_thread_id = threading.get_ident()
    pid_thread_ids: list[int] = []
    alive_thread_ids: list[int] = []

    def tracking_read_pid(base_dir: str):
        pid_thread_ids.append(threading.get_ident())
        return {
            "pid": os.getpid(),
            "socket_path": str(tmp_path / "missing.sock"),
        }

    def tracking_is_alive(pid: int) -> bool:
        alive_thread_ids.append(threading.get_ident())
        return False

    client = DaemonIPCClient(str(tmp_path))
    with (
        mock.patch(
            "smart_autosorter.core.ipc.read_pid_file", side_effect=tracking_read_pid
        ),
        mock.patch(
            "smart_autosorter.core.ipc.is_process_alive", side_effect=tracking_is_alive
        ),
    ):
        with pytest.raises(RuntimeError, match="is not running"):
            await client.send_command("status")

    assert len(pid_thread_ids) == 1
    assert len(alive_thread_ids) == 1
    assert pid_thread_ids[0] != loop_thread_id
    assert alive_thread_ids[0] != loop_thread_id


@pytest.mark.anyio
async def test_ipc_client_consumes_and_clears_prefetched_pid_info(tmp_path):
    """_prefetched_pid_info is used once without re-reading disk, then cleared for subsequent calls."""
    from smart_autosorter.config import AppSettings

    settings = AppSettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    server = DaemonIPCServer(daemon)
    await server.start()
    try:
        pid_info = read_pid_file(str(tmp_path))
        assert pid_info is not None

        client = DaemonIPCClient(str(tmp_path))
        client._prefetched_pid_info = pid_info

        with (
            mock.patch(
                "smart_autosorter.core.ipc.read_pid_file", wraps=read_pid_file
            ) as mock_read_pid,
            mock.patch(
                "smart_autosorter.core.ipc.is_process_alive", wraps=is_process_alive
            ) as mock_is_alive,
        ):
            res1 = await client.send_command("status")
            assert res1["status"] == "running"
            assert client._prefetched_pid_info is None
            assert mock_read_pid.call_count == 0
            assert mock_is_alive.call_count == 0

            # Second call reads fresh PID info off-thread.
            res2 = await client.send_command("status")
            assert res2["status"] == "running"
            assert mock_read_pid.call_count == 1
            assert mock_is_alive.call_count == 1
    finally:
        server.stop()


@pytest.mark.anyio
async def test_ipc_client_missing_unix_socket_raises_without_os_path_exists(tmp_path):
    """Missing Unix sockets raise RuntimeError via FileNotFoundError without calling os.path.exists."""
    missing_sock = str(tmp_path / "does_not_exist.sock")
    client = DaemonIPCClient(str(tmp_path))
    client._prefetched_pid_info = {
        "pid": os.getpid(),
        "socket_path": missing_sock,
        "auth_token": "tok",
    }

    async def fake_open_unix_connection(path: str):
        raise FileNotFoundError(path)

    with (
        mock.patch("os.path.exists", side_effect=AssertionError("sync exists called")),
        mock.patch.object(
            asyncio,
            "open_unix_connection",
            side_effect=fake_open_unix_connection,
            create=True,
        ),
    ):
        with pytest.raises(
            RuntimeError,
            match=re.escape(f"Socket file '{missing_sock}' does not exist."),
        ):
            await client.send_command("status")
    assert client._prefetched_pid_info is None
