"""Load the in-cluster Kubernetes client when this process is allowed to.

The operator Deployment uses the sentinel-operator-sa ServiceAccount. RBAC for
that account is in k8s/base/rbac.yaml: patch on pods (quarantine labels) and
patch on deployments (rollout restart). COREOPS_K8S_AUTOLOAD=0 skips discovery
so unit tests cannot touch a real cluster by accident.
"""

import logging
import os

logger = logging.getLogger("coreops-operator.k8s")

try:
    from kubernetes import client, config
    from kubernetes.client.rest import ApiException
except ImportError:  # pragma: no cover - dependency is installed in the image
    client = None
    config = None

    class ApiException(Exception):
        def __init__(self, status=None, reason=None):
            super().__init__(reason or "kubernetes client is not installed")
            self.status = status
            self.reason = reason


def autoload_enabled() -> bool:
    return os.getenv("COREOPS_K8S_AUTOLOAD", "1") != "0"


def _load_config() -> bool:
    if config is None:
        logger.warning("kubernetes package is not installed; API calls are disabled")
        return False
    try:
        config.load_incluster_config()
        logger.info("Using in-cluster Kubernetes configuration")
        return True
    except Exception as incluster_error:
        try:
            config.load_kube_config()
            logger.info("Using kubeconfig Kubernetes configuration")
            return True
        except Exception as kubeconfig_error:
            logger.info(
                "Kubernetes API client is not configured (in-cluster: %s; kubeconfig: %s)",
                incluster_error,
                kubeconfig_error,
            )
            return False


def load_core_v1():
    if not autoload_enabled() or not _load_config():
        return None
    return client.CoreV1Api()


def load_apps_v1():
    if not autoload_enabled() or not _load_config():
        return None
    return client.AppsV1Api()
