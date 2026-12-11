import logging
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from alert_parser import parse_sre_webhook
from quarantine import QuarantineEngine
from self_healer import SRESelfHealer

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [COREOPS-OPERATOR]: %(message)s")
logger = logging.getLogger("coreops-operator")

SECURITY_INCIDENTS_TOTAL = Counter(
    "coreops_security_incidents_total",
    "Total runtime security threats intercepted",
    ["rule", "priority"],
)
SRE_INCIDENTS_TOTAL = Counter(
    "coreops_sre_incidents_total",
    "Total SRE SLO burn alerts intercepted",
    ["service", "severity"],
)
AUTO_REMEDIATION_TOTAL = Counter(
    "sentinel_auto_remediations_total",
    "Total incidents autonomously resolved",
    ["type"],
)
QUARANTINED_WORKLOADS = Gauge(
    "sentinel_quarantined_workloads_active",
    "Number of currently isolated compromised workloads",
)

app = FastAPI(title="CoreOps Autonomous SRE & Security Operator", version="1.1.0")

quarantine_engine = QuarantineEngine()
self_healer = SRESelfHealer()


@app.get("/healthz")
def health_check():
    return {
        "status": "healthy",
        "operator": "CoreOps-Controller-v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/metrics")
def metrics():
    QUARANTINED_WORKLOADS.set(len(quarantine_engine.quarantined_targets))
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/api/v1/security-events")
async def handle_security_event(event: Dict[str, Any]):
    """Webhook for Falco JSON events forwarded by Falcosidekick."""
    rule = event.get("rule") or "Unknown"
    priority = event.get("priority") or "Critical"
    SECURITY_INCIDENTS_TOTAL.labels(rule=rule, priority=priority).inc()

    result = quarantine_engine.isolate_workload(event)
    if result.get("k8s_label_patched"):
        AUTO_REMEDIATION_TOTAL.labels(type="security_quarantine").inc()

    return {
        "status": "INCIDENT_RECORDED",
        "label_patched": bool(result.get("k8s_label_patched")),
        "elapsed_ms": result.get("elapsed_ms"),
        "incident": result,
    }


@app.post("/api/v1/sre-alerts")
async def handle_sre_alert(alert: Dict[str, Any]):
    """Webhook for Prometheus Alertmanager notifications."""
    parsed = parse_sre_webhook(alert)
    if parsed.resolved_only:
        return {"status": "RESOLVED_NO_ACTION", "resolved": parsed.resolved_count}

    if not parsed.firing:
        return JSONResponse(
            status_code=422,
            content={
                "status": "UNROUTABLE_ALERT",
                "detail": (
                    "No firing alert carried a service or job label for orders-service, "
                    "payment-service, or inventory-service. Refusing to default to orders-service."
                ),
                "unroutable": parsed.unroutable,
            },
        )

    incidents = []
    for item in parsed.firing:
        SRE_INCIDENTS_TOTAL.labels(
            service=item["service"],
            severity=item.get("severity") or "critical",
        ).inc()
        result = await self_healer.handle_slo_burn_alert(item)
        reset_ok = any(
            action.get("action") == "reset_failure_state" and action.get("ok")
            for action in result.get("actions", [])
        )
        if reset_ok:
            AUTO_REMEDIATION_TOTAL.labels(type="sre_self_healing").inc()
        incidents.append(result)

    return {
        "status": "SLO_BURN_HANDLED",
        "incidents": incidents,
        "unroutable": parsed.unroutable,
    }


@app.get("/api/v1/status")
def get_operator_status():
    return {
        "operator": "CoreOps Autonomous Controller",
        "active_quarantines": quarantine_engine.get_quarantined_list(),
        "sre_incidents_remediated": self_healer.get_sre_incidents(),
        "total_quarantined_count": len(quarantine_engine.quarantined_targets),
        "total_sre_remediated_count": len(self_healer.get_sre_incidents()),
        "status": "ONLINE_MONITORING",
    }


@app.post("/api/v1/quarantine/release")
def release_target(target_name: str):
    success = quarantine_engine.release_quarantine(target_name)
    return {"target": target_name, "released": success}
