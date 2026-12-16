"""Re-exports for callers of the former shared registry module (#711).

The model registry lives in ``smart_autosorter.core.model_registry``, the worker pool and
audio guard in ``smart_autosorter.core.worker_pool``, the context-propagating thread helpers
in ``smart_autosorter.core.concurrency`` and the network sandbox in
``smart_autosorter.core.network_guard``. New code should import from those modules.
"""

from smart_autosorter.core.concurrency import (  # noqa: F401
    ContextPropagatingThread,
    ContextPropagatingThreadPoolExecutor,
    ContextVarLocal,
)
from smart_autosorter.core.model_registry import SharedModelRegistry  # noqa: F401
from smart_autosorter.core.network_guard import (  # noqa: F401
    _is_local_address,
    _thread_local,
    block_external_network,
    safe_connect,
    safe_connect_ex,
    safe_getaddrinfo,
    safe_getfqdn,
    safe_gethostbyaddr,
    safe_gethostbyname,
    safe_gethostbyname_ex,
    safe_getnameinfo,
    unblock_external_network,
)
from smart_autosorter.core.network_guard import install as apply_global_socket_sandbox  # noqa: F401
from smart_autosorter.core.worker_pool import AudioConcurrencyGuard, SharedWorkerPool  # noqa: F401
