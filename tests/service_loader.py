import importlib.util
import os
import sys

import prometheus_client

_CACHE = {}


def _install_private_registry():
    """Give this service its own registry.

    The services are separate processes in production and all publish
    http_requests_total. Loading them together in one test process would
    otherwise register that name twice on the default registry.
    """
    registry = prometheus_client.CollectorRegistry()
    saved = {}
    for name in ("Counter", "Histogram", "Gauge"):
        real = getattr(prometheus_client, name)
        saved[name] = real

        def factory(*args, _real=real, **kwargs):
            kwargs.setdefault("registry", registry)
            return _real(*args, **kwargs)

        setattr(prometheus_client, name, factory)
    return saved


def _restore_metrics(saved):
    for name, original in saved.items():
        setattr(prometheus_client, name, original)


def load_service(key: str, relative_path: str):
    if key in _CACHE:
        return _CACHE[key]
    os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/coreops-pytest-orders.db")
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), relative_path)
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    saved = _install_private_registry()
    try:
        spec.loader.exec_module(module)
    finally:
        _restore_metrics(saved)
    _CACHE[key] = module
    return module


def reset_runtime_state():
    for module in _CACHE.values():
        chaos = getattr(module, "chaos_state", None)
        if isinstance(chaos, dict):
            for key, value in list(chaos.items()):
                chaos[key] = 0 if isinstance(value, (int, float)) else value
        degraded = getattr(module, "degraded_dependencies", None)
        if isinstance(degraded, set):
            degraded.clear()
        circuits = getattr(module, "OPEN_CIRCUITS", None)
        if isinstance(circuits, set):
            circuits.clear()
