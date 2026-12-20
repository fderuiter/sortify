"""Background worker queue for serialized database write operations."""

import logging
import queue
import threading

from app.core.db_conn import clear_connection_cache

logger = logging.getLogger(__name__)


class DBWorker:
    """A worker that sequentially executes database write operations and manages background enrichment tasks."""

    def __init__(self):
        self.q = queue.Queue()
        self._stopped = False
        self._lock = threading.Lock()
        from app.core.shared_registry import ContextPropagatingThread

        self.thread = ContextPropagatingThread(
            target=self._run, daemon=True, name="DBWorkerThread"
        )
        self.thread.start()

    def _run(self):
        try:
            from app.core.network_guard import _thread_local, install

            install()
            _thread_local.sandboxed = True
            _thread_local.reason = "database worker execution"
        except (ImportError, AttributeError, RuntimeError) as exc:
            logger.debug("Network guard setup skipped for DBWorker thread: %s", exc)

        while True:
            item = self.q.get()
            if item[0] is None:
                break
            func, args, kwargs, result_q = item[:4]
            in_pool = item[4] if len(item) > 4 else False

            was_in_pool = False
            try:
                from app.core.shared_registry import _thread_local

                was_in_pool = getattr(_thread_local, "in_shared_worker_pool", False)
                if (
                    in_pool
                    or threading.current_thread().name.startswith("DBWorker")
                    or threading.current_thread().name.startswith("GlobalSharedWorker")
                ):
                    _thread_local.in_shared_worker_pool = True
            except (ImportError, AttributeError, RuntimeError) as exc:
                logger.debug("Failed to update worker pool thread-local flag: %s", exc)

            try:
                result = func(*args, **kwargs)
                if result_q is not None:
                    result_q.put(("success", result))
            except Exception as e:
                func_name = getattr(func, "__name__", str(func))
                logger.error(
                    f"Task exception encountered in write operation '{func_name}': {e}",
                    exc_info=True,
                )
                if result_q is not None:
                    result_q.put(("error", e))
            finally:
                try:
                    from app.core.shared_registry import _thread_local

                    _thread_local.in_shared_worker_pool = was_in_pool
                except (ImportError, AttributeError, RuntimeError) as exc:
                    logger.debug(
                        "Failed to restore worker pool thread-local flag: %s", exc
                    )
                self.q.task_done()

        # Ensure all database connections opened by this worker thread are closed
        # before the thread exits, preventing file locking issues on Windows.
        clear_connection_cache()

    def submit_write(self, func, *args, **kwargs):
        """Submit a database write operation to the queue without waiting for completion."""
        result_q = queue.Queue()
        with self._lock:
            if self._stopped:
                result_q.put(
                    ("error", RuntimeError("Database worker has been stopped"))
                )
                return result_q
            in_pool = False
            try:
                from app.core.shared_registry import _thread_local

                in_pool = (
                    getattr(_thread_local, "in_shared_worker_pool", False)
                    or threading.current_thread().name.startswith("GlobalSharedWorker")
                    or threading.current_thread().name.startswith("DBWorker")
                )
            except (ImportError, AttributeError, RuntimeError) as exc:
                logger.debug("Failed to inspect worker pool thread-local flag: %s", exc)
            self.q.put((func, args, kwargs, result_q, in_pool))
        return result_q

    def execute_write(self, func, *args, **kwargs):
        """Submit a database write operation and synchronously block until it completes."""
        if threading.current_thread() is getattr(self, "thread", None):
            return func(*args, **kwargs)
        result_q = self.submit_write(func, *args, **kwargs)
        status, result = result_q.get()
        if status == "error":
            raise result
        return result

    def execute_write_async(self, func, *args, **kwargs):
        """Submit a database write operation to the queue asynchronously and return immediately."""
        if threading.current_thread() is getattr(self, "thread", None):
            try:
                func(*args, **kwargs)
            except Exception as e:
                func_name = getattr(func, "__name__", str(func))
                logger.error(
                    f"Task exception encountered in write operation '{func_name}': {e}",
                    exc_info=True,
                )
            return
        with self._lock:
            if self._stopped:
                return
            in_pool = False
            try:
                from app.core.shared_registry import _thread_local

                in_pool = (
                    getattr(_thread_local, "in_shared_worker_pool", False)
                    or threading.current_thread().name.startswith("GlobalSharedWorker")
                    or threading.current_thread().name.startswith("DBWorker")
                )
            except (ImportError, AttributeError, RuntimeError) as exc:
                logger.debug(
                    "Failed to inspect async worker pool thread-local flag: %s", exc
                )
            self.q.put((func, args, kwargs, None, in_pool))

    def submit_background_job(self, func, *args, **kwargs):
        """Submit a heavy background job (VLM, EasyOCR, GGUF naming, decryption) off main thread via SharedWorkerPool."""
        with self._lock:
            if self._stopped:
                return None
        from app.core.shared_registry import SharedWorkerPool

        pool = SharedWorkerPool.get_instance()
        return pool.submit(func, *args, **kwargs)

    def stop(self, stop_embeddings: bool = True):
        """Gracefully stop the worker thread and wait for it to finish.

        ``stop_embeddings`` also stops every SemanticEmbeddingManager in the
        process; pass False when stopping a short-lived worker inside a running app.
        """
        if stop_embeddings:
            try:
                from app.core.semantic_embeddings import SemanticEmbeddingManager

                SemanticEmbeddingManager.stop_all()
            except (ImportError, AttributeError, RuntimeError, OSError) as exc:
                logger.debug(
                    "Failed to stop semantic embedding managers during DBWorker shutdown: %s",
                    exc,
                )

        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self.q.put((None, None, None, None))
        if self.thread.is_alive():
            self.thread.join()
