"""Normalize Prometheus Alertmanager webhooks and flat test payloads.

Alertmanager posts a grouped webhook. The service and severity live under
``alerts[].labels`` (and sometimes ``commonLabels``), not at the top level.
This parser never invents a service: a payload without a known service or job
label is unroutable instead of being charged to orders-service.
"""

from typing import Any, Dict, List, Optional

KNOWN_SERVICES = ("orders-service", "payment-service", "inventory-service")


class ParsedAlerts:
    def __init__(self) -> None:
        self.firing: List[Dict[str, Any]] = []
        self.unroutable: List[Dict[str, Any]] = []
        self.resolved_count: int = 0

    @property
    def resolved_only(self) -> bool:
        return self.resolved_count > 0 and not self.firing and not self.unroutable


def normalize_service(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate in KNOWN_SERVICES:
        return candidate
    return None


def service_from_labels(labels: Dict[str, Any]) -> Optional[str]:
    for key in ("service", "job"):
        service = normalize_service(labels.get(key))
        if service:
            return service
    return None


def _alert_view(labels: Dict[str, Any], annotations: Dict[str, Any], status: str) -> Dict[str, Any]:
    service = service_from_labels(labels)
    return {
        "service": service,
        "alertname": labels.get("alertname") or "UnknownSLOBurn",
        "severity": labels.get("severity") or "critical",
        "burn_rate": labels.get("burn_rate"),
        "namespace": labels.get("namespace") or labels.get("k8s_namespace"),
        "summary": annotations.get("summary"),
        "status": status,
        "labels": labels,
    }


def parse_sre_webhook(payload: Dict[str, Any]) -> ParsedAlerts:
    """Parse an Alertmanager v4 webhook or a flat ``{service, alertname, ...}`` body."""
    parsed = ParsedAlerts()
    if not isinstance(payload, dict):
        return parsed

    alerts = payload.get("alerts")
    if isinstance(alerts, list):
        seen = set()
        common_labels = payload.get("commonLabels") if isinstance(payload.get("commonLabels"), dict) else {}
        common_annotations = payload.get("commonAnnotations") if isinstance(payload.get("commonAnnotations"), dict) else {}
        for alert in alerts:
            if not isinstance(alert, dict):
                continue
            status = alert.get("status") or payload.get("status") or "firing"
            if status == "resolved":
                parsed.resolved_count += 1
                continue
            labels = dict(common_labels)
            alert_labels = alert.get("labels") if isinstance(alert.get("labels"), dict) else {}
            labels.update(alert_labels)
            annotations = dict(common_annotations)
            alert_annotations = alert.get("annotations") if isinstance(alert.get("annotations"), dict) else {}
            annotations.update(alert_annotations)
            view = _alert_view(labels, annotations, status)
            if not view["service"]:
                parsed.unroutable.append(view)
                continue
            if view["service"] in seen:
                continue
            seen.add(view["service"])
            parsed.firing.append(view)
        return parsed

    status = payload.get("status") or "firing"
    if status == "resolved":
        parsed.resolved_count = 1
        return parsed
    view = _alert_view(payload, payload, status)
    if view["service"]:
        parsed.firing.append(view)
    else:
        parsed.unroutable.append(view)
    return parsed
