"""Async IPC server and client for daemon status telemetry and process control."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from typing import Any

from app.core.path_utils import scrub_user_home_paths
from app.core.text_utils import sanitize_secret_patterns

logger = logging.getLogger("app.ipc")

DAEMONS_DIR_NAME = "daemons"
REGISTRY_FILE_NAME = "registry.json"


def normalize_watch_path(base_dir: str) -> str:
    """Return an expanded absolute path for a watched directory without stat calls."""
    return os.path.abspath(os.path.expanduser(base_dir))


def get_daemons_dir(*, create: bool = False) -> str:
    """Return the centralized daemon state directory (~/.autosorter/daemons).

    When ``create=False``, performs pure path arithmetic with zero stat/lstat calls
    so background TUI idle polling avoids filesystem metadata overhead.
    """
    override = os.environ.get("AUTOSORTER_APP_DIR")
    if override:
        app_dir = os.path.abspath(os.path.expanduser(override))
    else:
        app_dir = os.path.abspath(os.path.join(os.path.expanduser("~"), ".autosorter"))
    daemons_dir = os.path.join(app_dir, DAEMONS_DIR_NAME)
    if create:
        os.makedirs(daemons_dir, mode=0o700, exist_ok=True)
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.chmod(daemons_dir, 0o700)
    return daemons_dir


def get_daemon_key(base_dir: str) -> str:
    """Return a deterministic short hash key for a watched directory path."""
    norm = os.path.normcase(normalize_watch_path(base_dir))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def get_pid_file_path(base_dir: str, *, create_dir: bool = False) -> str:
    """Return the centralized PID lockfile path for base_dir."""
    key = get_daemon_key(base_dir)
    return os.path.join(get_daemons_dir(create=create_dir), f"{key}.pid")


def get_socket_file_path(base_dir: str, *, create_dir: bool = False) -> str:
    """Return the centralized Unix socket path for base_dir (falling back to tempdir above 85 chars)."""
    key = get_daemon_key(base_dir)
    default_sock = os.path.join(get_daemons_dir(create=create_dir), f"{key}.sock")
    if len(default_sock) > 85:
        return os.path.join(tempfile.gettempdir(), f"autosorter_{key}.sock")
    return default_sock


def get_registry_file_path(*, create_dir: bool = False) -> str:
    """Return the path to the centralized daemon registry JSON file."""
    return os.path.join(get_daemons_dir(create=create_dir), REGISTRY_FILE_NAME)


def get_journal_file_path(base_dir: str, *, create_dir: bool = False) -> str:
    """Return the centralized persistent JSONL activity journal path for base_dir."""
    key = get_daemon_key(base_dir)
    return os.path.join(get_daemons_dir(create=create_dir), f"{key}.journal.jsonl")


def read_daemon_registry() -> dict[str, dict[str, Any]]:
    """Read the centralized daemon registry mapping keys to daemon metadata."""
    reg_path = get_registry_file_path(create_dir=False)
    try:
        with open(reg_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {
                str(k): v for k, v in data.items() if isinstance(v, dict) and "pid" in v
            }
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except (OSError, ValueError) as e:
        logger.warning(f"Failed to read daemon registry at {reg_path}: {e}")
    return {}


def _write_daemon_registry(entries: dict[str, dict[str, Any]]) -> None:
    """Atomically write the daemon registry file with 0o600 permissions."""
    reg_path = get_registry_file_path(create_dir=True)
    tmp_path = f"{reg_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(entries, f, indent=2)
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, reg_path)
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.chmod(reg_path, 0o600)
    except OSError as e:
        logger.warning(f"Failed to write daemon registry at {reg_path}: {e}")
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def register_daemon_entry(pid_info: dict[str, Any]) -> None:
    """Record an active daemon entry in the centralized registry."""
    base_dir = pid_info.get("base_dir")
    if not isinstance(base_dir, str) or not base_dir:
        return
    key = get_daemon_key(base_dir)
    entries = read_daemon_registry()
    entries[key] = {
        "pid": pid_info.get("pid"),
        "base_dir": normalize_watch_path(base_dir),
        "socket_path": pid_info.get("socket_path"),
        "pid_path": get_pid_file_path(base_dir, create_dir=False),
        "start_time": pid_info.get("start_time"),
    }
    _write_daemon_registry(entries)


def unregister_daemon_entry(base_dir: str) -> None:
    """Remove a daemon entry from the centralized registry."""
    key = get_daemon_key(base_dir)
    entries = read_daemon_registry()
    if key in entries:
        entries.pop(key, None)
        _write_daemon_registry(entries)


def list_active_daemons(*, prune_stale: bool = False) -> list[dict[str, Any]]:
    """Return active daemon metadata records from the centralized daemons directory."""
    daemons_dir = get_daemons_dir(create=False)
    candidates: dict[str, dict[str, Any]] = {}

    for key, entry in read_daemon_registry().items():
        candidates[key] = dict(entry)

    try:
        dir_entries = os.listdir(daemons_dir)
    except (FileNotFoundError, NotADirectoryError, OSError):
        dir_entries = []

    for fname in dir_entries:
        if not fname.endswith(".pid"):
            continue
        key = fname[:-4]
        pid_path = os.path.join(daemons_dir, fname)
        try:
            with open(pid_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "pid" in data:
                merged = dict(data)
                merged["pid_path"] = pid_path
                candidates[key] = merged
        except (OSError, ValueError):
            if prune_stale:
                with contextlib.suppress(OSError):
                    os.unlink(pid_path)

    active: list[dict[str, Any]] = []
    surviving_registry: dict[str, dict[str, Any]] = {}
    registry_dirty = False

    for key, info in candidates.items():
        pid = info.get("pid")
        base_dir = info.get("base_dir")
        if isinstance(pid, int) and is_process_alive(pid) and isinstance(base_dir, str):
            norm_base = normalize_watch_path(base_dir)
            record = dict(info)
            record["base_dir"] = norm_base
            record["pid_path"] = info.get("pid_path") or get_pid_file_path(
                norm_base, create_dir=False
            )
            active.append(record)
            surviving_registry[key] = {
                "pid": pid,
                "base_dir": norm_base,
                "socket_path": info.get("socket_path"),
                "pid_path": record["pid_path"],
                "start_time": info.get("start_time"),
            }
        elif prune_stale:
            registry_dirty = True
            stale_pid_path = info.get("pid_path") or os.path.join(
                daemons_dir, f"{key}.pid"
            )
            if isinstance(stale_pid_path, str):
                with contextlib.suppress(OSError):
                    os.unlink(stale_pid_path)
            stale_sock = info.get("socket_path")
            if isinstance(stale_sock, str) and not stale_sock.startswith("tcp://"):
                with contextlib.suppress(OSError):
                    os.unlink(stale_sock)

    if prune_stale and registry_dirty:
        _write_daemon_registry(surviving_registry)

    active.sort(key=lambda item: str(item.get("base_dir", "")))
    return active


def is_process_alive(pid: int) -> bool:
    """Check if a process with given PID is currently running."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
            )
            if handle == 0:
                return False
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                STILL_ACTIVE = 259
                is_alive = exit_code.value == STILL_ACTIVE
            else:
                is_alive = False
            kernel32.CloseHandle(handle)
            return is_alive
        except Exception:
            logger.debug("Could not query process %s", pid, exc_info=True)
            return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False


def read_pid_file(base_dir: str) -> dict[str, Any] | None:
    """Read and parse the centralized daemon PID file for base_dir without a pre-open stat check."""
    pid_path = get_pid_file_path(base_dir, create_dir=False)
    try:
        with open(pid_path, encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and "pid" in data:
                return data
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as e:
        logger.warning(f"Failed to read or parse PID file at {pid_path}: {e}")
    return None


class DaemonIPCServer:
    """Async IPC server hosting JSON-RPC status telemetry and control endpoints."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.base_dir = normalize_watch_path(daemon.base_dir)
        self.server: asyncio.Server | None = None
        self.socket_path: str | None = None
        self.pid_path = get_pid_file_path(self.base_dir, create_dir=False)
        self.auth_token: str | None = None
        self.is_running = False

    async def start(self):
        """Start the IPC server and write the centralized PID lockfile and registry entry."""
        # Step 1: Check for existing lockfile / process
        self.pid_path = get_pid_file_path(self.base_dir, create_dir=True)
        existing_info = read_pid_file(self.base_dir)
        if existing_info:
            existing_pid = existing_info.get("pid")
            if existing_pid and is_process_alive(existing_pid):
                raise RuntimeError(
                    f"Daemon is already running for directory {self.base_dir} (PID: {existing_pid})."
                )
            logger.info(f"Removing stale lockfile and socket from PID {existing_pid}")
            stale_sock = existing_info.get("socket_path")
            if (
                stale_sock
                and os.path.exists(stale_sock)
                and not stale_sock.startswith("tcp://")
            ):
                try:
                    os.unlink(stale_sock)
                except OSError as e:
                    logger.warning(f"Failed to remove stale socket {stale_sock}: {e}")
            if os.path.exists(self.pid_path):
                try:
                    os.unlink(self.pid_path)
                except OSError as e:
                    logger.warning(
                        f"Failed to remove stale pid file {self.pid_path}: {e}"
                    )
            unregister_daemon_entry(self.base_dir)

        # Generate 256-bit secret token for server authentication
        self.auth_token = secrets.token_hex(32)

        # Step 2: Determine socket path inside centralized daemons dir (or tempdir if >85 chars)
        if sys.platform == "win32":
            # On Windows, use a local TCP server on loopback interface
            self.server = await asyncio.start_server(
                self._handle_client, host="127.0.0.1", port=0
            )
            sockets = self.server.sockets
            if sockets:
                port = sockets[0].getsockname()[1]
                self.socket_path = f"tcp://127.0.0.1:{port}"
            else:
                raise RuntimeError("Failed to bind local loopback port on Windows")
        else:
            self.socket_path = get_socket_file_path(self.base_dir, create_dir=True)

            if os.path.exists(self.socket_path):
                with contextlib.suppress(OSError):
                    os.unlink(self.socket_path)

            old_umask = os.umask(0o077)
            try:
                self.server = await asyncio.start_unix_server(
                    self._handle_client, path=self.socket_path
                )
            finally:
                os.umask(old_umask)

            # Restrict socket permissions on POSIX
            try:
                os.chmod(self.socket_path, 0o700)
            except OSError as e:
                logger.warning(f"Failed to set 0700 permissions on IPC socket: {e}")

        self.is_running = True

        # Step 3: Write PID lockfile and update centralized registry
        pid_info = {
            "pid": os.getpid(),
            "socket_path": self.socket_path,
            "auth_token": self.auth_token,
            "base_dir": self.base_dir,
            "start_time": time.time(),
        }
        try:
            with open(self.pid_path, "w", encoding="utf-8") as f:
                json.dump(pid_info, f, indent=2)
            with contextlib.suppress(OSError):
                os.chmod(self.pid_path, 0o600)
            register_daemon_entry(pid_info)
        except Exception as e:
            logger.error(
                f"Failed to write PID lockfile at {self.pid_path}: {e}", exc_info=True
            )

        logger.info(f"IPC server listening on {self.socket_path}")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ):
        """Handle incoming line-delimited JSON-RPC requests."""
        while self.is_running:
            try:
                line = await reader.readline()
                if not line:
                    break
                line_str = line.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue

                response = await self._process_rpc_line(line_str)
                response_bytes = (json.dumps(response) + "\n").encode("utf-8")
                writer.write(response_bytes)
                await writer.drain()
            except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
                break
            except Exception as e:
                logger.error(f"IPC request processing error: {e}", exc_info=True)
                break

        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            logger.debug("Failed to close IPC client connection", exc_info=True)

    async def _process_rpc_line(self, line_str: str) -> dict[str, Any]:
        """Parse line string as JSON-RPC 2.0 and return response dictionary."""
        try:
            data = json.loads(line_str)
        except json.JSONDecodeError:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error: Invalid JSON"},
            }

        if not isinstance(data, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: Must be object"},
            }

        req_id = data.get("id", 1)
        method = data.get("method")
        params = data.get("params") or {}

        # Validate authentication token against server secret
        token = data.get("auth_token") or data.get("token")
        if not token and isinstance(params, dict):
            token = params.get("auth_token") or params.get("token")

        if (
            not self.auth_token
            or not token
            or not isinstance(token, str)
            or not secrets.compare_digest(token, self.auth_token)
        ):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32001,
                    "message": "Unauthorized: Missing or invalid authentication token",
                },
            }

        if not method or not isinstance(method, str):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: Missing method"},
            }

        try:
            result = await self._dispatch_method(method.lower(), params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as e:
            logger.error(f"Method '{method}' execution failed: {e}", exc_info=True)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"Internal error: {str(e)}"},
            }

    async def _dispatch_method(self, method: str, params: dict) -> dict[str, Any]:
        """Dispatch JSON-RPC method to corresponding daemon telemetry/control handler."""
        if method == "status":
            return self.daemon.get_status_telemetry()
        elif method == "health":
            return self.daemon.get_health_telemetry()
        elif method == "metrics":
            return self.daemon.get_metrics_telemetry()
        elif method == "recent_events":
            raw_limit = params.get("limit") if isinstance(params, dict) else None
            limit: int | None = None
            if raw_limit is not None:
                if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                    raise ValueError("Parameter 'limit' must be an integer")
                if raw_limit < 0:
                    raise ValueError("Parameter 'limit' must be non-negative")
                limit = raw_limit
            return self.daemon.get_recent_events(limit=limit)
        elif method == "pause":
            self.daemon.pause()
            return {"status": "paused", "message": "Daemon triage pipeline paused"}
        elif method == "resume":
            self.daemon.resume()
            return {"status": "resumed", "message": "Daemon triage pipeline resumed"}
        elif method == "drop":
            return await self._handle_drop_rpc(params)
        elif method == "stop":
            # Schedule daemon shutdown after response is sent
            loop = asyncio.get_running_loop()
            loop.call_soon(self._trigger_daemon_stop)
            return {"status": "stopping", "message": "Daemon shutting down"}
        else:
            raise ValueError(f"Method '{method}' not found")

    async def _handle_drop_rpc(self, params: dict) -> dict[str, Any]:
        """Handle 'drop' JSON-RPC method request forwarding payloads to active triage pipeline."""
        if not isinstance(params, dict):
            raise ValueError("Invalid parameters: params must be a JSON object")

        raw_paths = params.get("paths")
        if raw_paths is None:
            raw_paths = params.get("path")

        if not raw_paths:
            raise ValueError("Missing required 'paths' or 'path' parameter")

        if isinstance(raw_paths, str):
            path_list = [raw_paths]
        elif isinstance(raw_paths, list):
            path_list = raw_paths
        else:
            raise ValueError("Parameter 'paths' must be a string or array of strings")

        dry_run = bool(params.get("dry_run", False))
        dest_dir = params.get("dest_dir")
        if dest_dir is not None and not isinstance(dest_dir, str):
            raise ValueError("Parameter 'dest_dir' must be a string")

        from app.core.daemon import ContinuousWatchdogDaemon

        validate_fn: Any = getattr(self.daemon, "_validate_drop_batch", None)
        if callable(validate_fn):
            bound_validate: Any = validate_fn
            (
                validated_paths,
                resolved_dest,
                _errors,
                coordinator,
                _,
            ) = await asyncio.to_thread(
                bound_validate, path_list, dest_dir=dest_dir, caller_mode="ipc"
            )
        else:
            (
                validated_paths,
                resolved_dest,
                _errors,
                coordinator,
                _,
            ) = await asyncio.to_thread(
                ContinuousWatchdogDaemon._validate_drop_batch,
                self.daemon,
                path_list,
                dest_dir=dest_dir,
                caller_mode="ipc",
            )

        async def _dispatch_drop(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            if hasattr(self.daemon, "_in_sort_thread") and callable(
                self.daemon._in_sort_thread
            ):
                return await self.daemon._in_sort_thread(fn, *args, **kwargs)
            return await asyncio.to_thread(fn, *args, **kwargs)

        daemon_dict = getattr(self.daemon, "__dict__", {})
        if (
            hasattr(self.daemon, "_execute_dropped_items")
            and "process_dropped_items" not in daemon_dict
        ):
            res = await _dispatch_drop(
                self.daemon._execute_dropped_items,
                validated_paths,
                dry_run=dry_run,
                dest_dir=resolved_dest,
                errors=None,
                _resolved_dest=resolved_dest,
                _dest_validated=True,
                _coordinator=coordinator,
            )
            res["validated_paths"] = validated_paths
            return res
        if hasattr(self.daemon, "process_dropped_items"):
            res = await _dispatch_drop(
                self.daemon.process_dropped_items,
                validated_paths,
                dry_run=dry_run,
                dest_dir=resolved_dest,
            )
            res["validated_paths"] = validated_paths
            return res
        return {
            "status": "success",
            "processed_count": len(validated_paths),
            "validated_paths": validated_paths,
            "destination_dir": resolved_dest,
            "message": f"Successfully forwarded {len(validated_paths)} dropped items to triage pipeline",
        }

    def _trigger_daemon_stop(self):
        """Asynchronously trigger daemon stop in a background thread."""
        import threading

        t = threading.Thread(target=self.daemon.stop, daemon=True)
        t.start()

    def stop(self):
        """Stop the IPC server and remove socket and PID lockfiles."""
        self.is_running = False
        self.auth_token = None
        if self.server:
            try:
                self.server.close()
            except Exception:
                logger.debug("Failed to close IPC server", exc_info=True)
            self.server = None

        if self.socket_path and not self.socket_path.startswith("tcp://"):
            if os.path.exists(self.socket_path):
                try:
                    os.unlink(self.socket_path)
                except OSError as e:
                    logger.warning(
                        f"Failed to remove socket file {self.socket_path}: {e}"
                    )

        if os.path.exists(self.pid_path):
            try:
                os.unlink(self.pid_path)
            except OSError as e:
                logger.warning(f"Failed to remove PID lockfile {self.pid_path}: {e}")

        unregister_daemon_entry(self.base_dir)
        logger.info("IPC server stopped and lockfiles cleaned.")


class DaemonIPCClient:
    """Client for connecting to local daemon IPC server over sockets."""

    def __init__(self, base_dir: str):
        self.base_dir = normalize_watch_path(base_dir)
        self._prefetched_pid_info: dict[str, Any] | None = None

    async def send_command(
        self, method: str, params: dict | None = None, timeout: float = 15.0
    ) -> dict[str, Any]:
        """Send a JSON-RPC method request to the daemon IPC server and return result dict."""
        prefetched_pid_info = self._prefetched_pid_info
        self._prefetched_pid_info = None
        if prefetched_pid_info is not None:
            pid_info: dict[str, Any] | None = prefetched_pid_info
            if not pid_info:
                raise RuntimeError(
                    f"No active daemon lockfile found in '{self.base_dir}'."
                )
            pid = pid_info.get("pid")
            if not pid:
                raise RuntimeError(
                    f"Daemon process (PID {pid}) is not running for '{self.base_dir}'."
                )
        else:
            pid_info = await asyncio.to_thread(read_pid_file, self.base_dir)
            if not pid_info:
                raise RuntimeError(
                    f"No active daemon lockfile found in '{self.base_dir}'."
                )

            pid = pid_info.get("pid")
            if not pid or not await asyncio.to_thread(is_process_alive, pid):
                raise RuntimeError(
                    f"Daemon process (PID {pid}) is not running for '{self.base_dir}'."
                )

        socket_path = pid_info.get("socket_path")
        auth_token = pid_info.get("auth_token") or pid_info.get("token")

        if not socket_path:
            raise RuntimeError("Invalid socket path in daemon lockfile.")

        payload_params = dict(params) if isinstance(params, dict) else (params or {})
        explicit_token = None
        if isinstance(payload_params, dict):
            explicit_token = payload_params.get("auth_token") or payload_params.get(
                "token"
            )
            if not explicit_token and auth_token:
                payload_params["auth_token"] = auth_token

        req_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": payload_params,
        }
        effective_token = explicit_token if explicit_token is not None else auth_token
        if effective_token:
            req_payload["auth_token"] = effective_token

        req_bytes = (json.dumps(req_payload) + "\n").encode("utf-8")

        async def _communicate():
            if socket_path.startswith("tcp://"):
                host, port_str = socket_path[6:].split(":")
                reader, writer = await asyncio.open_connection(host, int(port_str))
            else:
                open_unix_connection = getattr(asyncio, "open_unix_connection", None)
                if open_unix_connection is None:
                    raise RuntimeError(
                        f"Unix domain sockets are not supported on this platform: '{socket_path}'"
                    )
                try:
                    reader, writer = await open_unix_connection(socket_path)
                except FileNotFoundError as exc:
                    raise RuntimeError(
                        f"Socket file '{socket_path}' does not exist."
                    ) from exc

            try:
                writer.write(req_bytes)
                await writer.drain()

                line = await reader.readline()
                if not line:
                    raise RuntimeError("IPC server closed connection unexpectedly.")

                res_data = json.loads(line.decode("utf-8", errors="replace"))
                if "error" in res_data:
                    err_msg = res_data["error"].get("message", "Unknown IPC error")
                    raise RuntimeError(f"Daemon IPC error: {err_msg}")
                if "result" not in res_data:
                    raise RuntimeError("Malformed IPC response: missing result field")
                return res_data["result"]
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    logger.debug("Failed to close IPC client connection", exc_info=True)

        return await asyncio.wait_for(_communicate(), timeout=timeout)


_DEFAULT_BATCH_IPC_CONCURRENCY = 16


def _apply_prefetched_pid_info(
    client: DaemonIPCClient,
    pid_info: dict[str, Any] | None,
) -> None:
    """Attach prefetched PID metadata when complete (pid, socket_path, auth_token/token)."""
    if not isinstance(pid_info, dict):
        return
    pid = pid_info.get("pid")
    socket_path = pid_info.get("socket_path")
    auth_token = pid_info.get("auth_token") or pid_info.get("token")
    if pid and isinstance(socket_path, str) and socket_path and auth_token:
        client._prefetched_pid_info = pid_info


async def _send_batch_ipc_commands(
    targets: list[tuple[str, dict[str, Any] | None]],
    method: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float | None = None,
    max_concurrency: int = _DEFAULT_BATCH_IPC_CONCURRENCY,
    return_exceptions: bool = False,
) -> list[Any]:
    """Dispatch one IPC command across multiple daemons concurrently in a single event loop."""
    if not targets:
        return []
    semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def _send_one(
        base_dir: str,
        pid_info: dict[str, Any] | None,
    ) -> dict[str, Any]:
        async with semaphore:
            client = DaemonIPCClient(base_dir)
            _apply_prefetched_pid_info(client, pid_info)
            kwargs: dict[str, Any] = {}
            if params is not None:
                kwargs["params"] = params
            if timeout is not None:
                kwargs["timeout"] = timeout
            return await client.send_command(method, **kwargs)

    return list(
        await asyncio.gather(
            *(_send_one(base_dir, pid_info) for base_dir, pid_info in targets),
            return_exceptions=return_exceptions,
        )
    )


DAEMON_JOURNAL_MAX_BYTES: int = 256 * 1024
DAEMON_JOURNAL_MAX_BACKUPS: int = 3
DAEMON_ALERT_OUTCOMES: frozenset[str] = frozenset({"quarantined", "error", "failed"})


class DaemonActivityJournal:
    """Bounded, rotating per-folder JSONL activity journal under the daemon state directory."""

    def __init__(
        self,
        base_dir: str,
        *,
        max_bytes: int = DAEMON_JOURNAL_MAX_BYTES,
        max_backups: int = DAEMON_JOURNAL_MAX_BACKUPS,
    ) -> None:
        self.base_dir = normalize_watch_path(base_dir)
        self.max_bytes = max(256, int(max_bytes))
        self.max_backups = max(1, int(max_backups))
        self._lock = threading.RLock()

    @property
    def journal_path(self) -> str:
        """Return the active JSONL journal path without performing stat calls."""
        return get_journal_file_path(self.base_dir, create_dir=False)

    def _backup_path(self, index: int) -> str:
        return f"{self.journal_path}.{index}"

    @staticmethod
    def _sanitize_entry(entry: dict[str, Any]) -> dict[str, Any]:
        clean = dict(entry)
        raw_reason = clean.get("reason")
        if raw_reason:
            scrubbed = sanitize_secret_patterns(scrub_user_home_paths(str(raw_reason)))
            clean["reason"] = " ".join(scrubbed.replace("\x00", " ").split())
        else:
            clean["reason"] = ""
        clean["timestamp"] = str(clean.get("timestamp") or "")
        clean["outcome"] = str(clean.get("outcome") or "")
        clean["file_path"] = str(clean.get("file_path") or "")
        return clean

    def _rotate_locked(self, active_path: str) -> None:
        oldest = f"{active_path}.{self.max_backups}"
        with contextlib.suppress(OSError):
            os.unlink(oldest)
        for idx in range(self.max_backups - 1, 0, -1):
            src = f"{active_path}.{idx}"
            dst = f"{active_path}.{idx + 1}"
            with contextlib.suppress(FileNotFoundError, OSError):
                os.replace(src, dst)
        with contextlib.suppress(FileNotFoundError, OSError):
            os.replace(active_path, f"{active_path}.1")

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Append one sanitized structured activity entry, rotating when size exceeds max_bytes."""
        clean_entry = self._sanitize_entry(entry)
        payload = json.dumps(clean_entry, ensure_ascii=False) + "\n"
        payload_bytes = len(payload.encode("utf-8"))

        with self._lock:
            active_path = get_journal_file_path(self.base_dir, create_dir=True)
            try:
                current_size = 0
                try:
                    with open(active_path, "rb") as existing:
                        existing.seek(0, os.SEEK_END)
                        current_size = existing.tell()
                except (FileNotFoundError, NotADirectoryError):
                    current_size = 0

                if current_size > 0 and (current_size + payload_bytes) > self.max_bytes:
                    self._rotate_locked(active_path)

                with open(active_path, "a", encoding="utf-8") as fh:
                    fh.write(payload)
                if sys.platform != "win32":
                    with contextlib.suppress(OSError):
                        os.chmod(active_path, 0o600)
            except OSError as exc:
                logger.debug(
                    "Failed to append daemon journal entry at %s: %s", active_path, exc
                )
        return clean_entry

    def read_recent(self, limit: int = 200) -> list[dict[str, Any]]:
        """Read up to ``limit`` most recent journal entries in chronological (oldest-first) order.

        Uses direct ``open()`` without pre-open stat calls so idle TUI polling incurs
        zero filesystem metadata overhead when no journal exists.
        """
        if limit <= 0:
            return []

        base_path = self.journal_path
        candidate_files = [base_path] + [
            f"{base_path}.{idx}" for idx in range(1, self.max_backups + 1)
        ]

        # Read newest files first, collecting chunks until we have >= limit entries.
        chunks_newest_first: list[list[dict[str, Any]]] = []
        collected = 0
        with self._lock:
            for path in candidate_files:
                try:
                    with open(path, encoding="utf-8") as fh:
                        lines = fh.readlines()
                except (FileNotFoundError, NotADirectoryError, OSError):
                    continue

                parsed: list[dict[str, Any]] = []
                for raw_line in lines:
                    text = raw_line.strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and "outcome" in obj:
                        parsed.append(obj)
                if parsed:
                    chunks_newest_first.append(parsed)
                    collected += len(parsed)
                    if collected >= limit:
                        break

        if not chunks_newest_first:
            return []

        chronological: list[dict[str, Any]] = []
        for chunk in reversed(chunks_newest_first):
            chronological.extend(chunk)
        return chronological[-limit:]

    def read_alerts(
        self,
        *,
        since_timestamp: str | None = None,
        limit: int = 200,
        alert_outcomes: frozenset[str] = DAEMON_ALERT_OUTCOMES,
    ) -> list[dict[str, Any]]:
        """Return chronological alert entries newer than ``since_timestamp``."""
        entries = self.read_recent(limit=limit)
        if not entries:
            return []
        alerts: list[dict[str, Any]] = []
        for entry in entries:
            outcome = str(entry.get("outcome") or "").lower()
            if outcome not in alert_outcomes:
                continue
            ts = str(entry.get("timestamp") or "")
            if since_timestamp and ts and ts <= since_timestamp:
                continue
            alerts.append(entry)
        return alerts
