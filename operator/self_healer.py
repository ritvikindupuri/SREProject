import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from k8s import ApiException, load_apps_v1

logger = logging.getLogger("coreops-operator.self_healer")

_UNSET = object()


def service_urls() -> Dict[str, str]:
    return {
        "orders-service": os.getenv("ORDERS_URL", "http://orders-service:8001"),
        "payment-service": os.getenv("PAYMENT_URL", "http://payment-service:8002"),
        "inventory-service": os.getenv("INVENTORY_URL", "http://inventory-service:8003"),
    }


def gateway_url() -> str:
    return os.getenv("GATEWAY_URL", "http://api-gateway:8000")


def chaos_reset_body(service: str) -> Dict[str, Any]:
    """Payment stores the fault as failure_rate. The other services use error_rate."""
    if service == "payment-service":
        return {"failure_rate": 0.0, "added_latency_ms": 0}
    return {"error_rate": 0.0, "added_latency_ms": 0}


class SRESelfHealer:
    def __init__(self, client: Optional[httpx.AsyncClient] = None, apps_v1=_UNSET):
        self.active_sre_incidents: List[Dict[str, Any]] = []
        self._client = client
        if apps_v1 is _UNSET:
            self._apps = load_apps_v1()
        else:
            self._apps = apps_v1

    async def handle_slo_burn_alert(self, alert_data: Dict[str, Any]) -> Dict[str, Any]:
        """Run the remediation actions that this operator can actually perform.

        Each entry in ``actions`` was attempted. ``actions_executed`` lists only
        the attempts that succeeded. A missing Kubernetes client skips the
        rollout restart instead of reporting it as done.
        """
        service = alert_data.get("service")
        urls = service_urls()
        incident_id = f"INC-SRE-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        started = time.perf_counter()
        actions: List[Dict[str, Any]] = []

        if service not in urls:
            summary = self._summary(
                incident_id, alert_data, actions, started, status="UNROUTABLE"
            )
            self.active_sre_incidents.append(summary)
            return summary

        target = urls[service]
        namespace = alert_data.get("namespace") or os.getenv("WORKLOAD_NAMESPACE", "default")
        logger.warning(
            "SLO burn alert %s service=%s severity=%s burn_rate=%s",
            alert_data.get("alertname"),
            service,
            alert_data.get("severity"),
            alert_data.get("burn_rate"),
        )

        async with self._client_scope() as client:
            actions.append(await self._health_check(client, service, target))
            actions.append(await self._set_circuit_breaker(client, service, open_breaker=True))
            for peer, peer_url in urls.items():
                if peer == service:
                    continue
                actions.append(
                    await self._set_degradation(client, peer, peer_url, service, enabled=True)
                )
            reset = await self._reset_failure_state(client, service, target)
            actions.append(reset)
            actions.append(self._restart_workload(service, namespace))
            if reset.get("ok"):
                for peer, peer_url in urls.items():
                    if peer == service:
                        continue
                    actions.append(
                        await self._set_degradation(client, peer, peer_url, service, enabled=False)
                    )
                actions.append(await self._set_circuit_breaker(client, service, open_breaker=False))

        status = "REMEDIATED" if reset.get("ok") else "REMEDIATION_INCOMPLETE"
        summary = self._summary(incident_id, alert_data, actions, started, status=status)
        self.active_sre_incidents.append(summary)
        logger.info(
            "Remediation %s for %s in %sms",
            status,
            service,
            summary["elapsed_ms"],
        )
        return summary

    def get_sre_incidents(self):
        return self.active_sre_incidents

    def _summary(self, incident_id, alert_data, actions, started, status) -> Dict[str, Any]:
        return {
            "incident_id": incident_id,
            "alert_name": alert_data.get("alertname") or "UnknownSLOBurn",
            "service": alert_data.get("service"),
            "severity": alert_data.get("severity"),
            "burn_rate": alert_data.get("burn_rate"),
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "actions": actions,
            "actions_executed": [action for action in actions if action.get("ok")],
            "actions_failed": [
                action for action in actions if not action.get("ok") and not action.get("skipped")
            ],
            "actions_skipped": [action for action in actions if action.get("skipped")],
            "status": status,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
        }

    def _client_scope(self):
        if self._client is not None:
            return _YieldClient(self._client)
        return httpx.AsyncClient(timeout=3.0)

    async def _health_check(self, client, service: str, target: str) -> Dict[str, Any]:
        return await self._request(
            client,
            "GET",
            f"{target}/healthz",
            action="health_check",
            target=service,
        )

    async def _set_circuit_breaker(self, client, service: str, open_breaker: bool) -> Dict[str, Any]:
        body = {"service": service, "open": open_breaker}
        action = "open_circuit_breaker" if open_breaker else "close_circuit_breaker"
        return await self._request(
            client,
            "POST",
            f"{gateway_url()}/api/control/circuit-breaker",
            action=action,
            target="api-gateway",
            json_body=body,
            request_body=body,
        )

    async def _set_degradation(self, client, peer: str, peer_url: str, failed_service: str, enabled: bool) -> Dict[str, Any]:
        body = {"failed_service": failed_service, "enabled": enabled}
        action = "notify_degradation" if enabled else "clear_degradation"
        return await self._request(
            client,
            "POST",
            f"{peer_url}/api/control/degradation",
            action=action,
            target=peer,
            json_body=body,
            failed_service=failed_service,
        )

    async def _reset_failure_state(self, client, service: str, target: str) -> Dict[str, Any]:
        body = chaos_reset_body(service)
        return await self._request(
            client,
            "POST",
            f"{target}/api/chaos/configure",
            action="reset_failure_state",
            target=service,
            json_body=body,
            request_body=body,
        )

    def _restart_workload(self, service: str, namespace: str) -> Dict[str, Any]:
        action = {
            "action": "restart_workload",
            "target": service,
            "namespace": namespace,
        }
        if self._apps is None:
            action.update(
                ok=False,
                skipped=True,
                reason="kubernetes API client is not configured",
            )
            return action
        restarted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "kubectl.kubernetes.io/restartedAt": restarted_at
                        }
                    }
                }
            }
        }
        try:
            self._apps.patch_namespaced_deployment(name=service, namespace=namespace, body=body)
        except ApiException as exc:
            action.update(ok=False, skipped=False, error=f"kubernetes API error {exc.status}: {exc.reason}")
            logger.error("Rollout restart failed for %s/%s: %s", namespace, service, exc)
            return action
        except Exception as exc:
            action.update(ok=False, skipped=False, error=str(exc))
            logger.error("Rollout restart failed for %s/%s: %s", namespace, service, exc)
            return action
        action.update(ok=True, skipped=False, restarted_at=restarted_at)
        return action

    async def _request(self, client, method: str, url: str, action: str, json_body=None, **fields) -> Dict[str, Any]:
        record = {"action": action, **fields}
        try:
            response = await client.request(method, url, json=json_body)
        except Exception as exc:
            record.update(ok=False, error=str(exc))
            logger.error("%s %s failed: %s", action, url, exc)
            return record
        ok = 200 <= response.status_code < 300
        record.update(ok=ok, http_status=response.status_code)
        if not ok:
            record["error"] = response.text[:500]
            logger.error("%s %s returned HTTP %s", action, url, response.status_code)
        return record


class _YieldClient:
    """Async context manager that does not close an injected client."""

    def __init__(self, client):
        self._client = client

    async def __aenter__(self):
        return self._client

    async def __aexit__(self, exc_type, exc, tb):
        return False
