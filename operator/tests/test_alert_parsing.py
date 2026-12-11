import controller
from alert_parser import parse_sre_webhook
from fastapi.testclient import TestClient


class StubHealer:
    def __init__(self):
        self.alerts = []

    async def handle_slo_burn_alert(self, alert):
        self.alerts.append(alert)
        return {
            "service": alert["service"],
            "status": "REMEDIATED",
            "actions": [{"action": "reset_failure_state", "ok": True}],
            "actions_executed": [{"action": "reset_failure_state", "ok": True}],
            "elapsed_ms": 1,
        }

    def get_sre_incidents(self):
        return self.alerts


def _client():
    stub = StubHealer()
    controller.self_healer = stub
    return TestClient(controller.app), stub


def test_parser_reads_alertmanager_labels_and_does_not_default_service():
    parsed = parse_sre_webhook(
        {
            "version": "4",
            "status": "firing",
            "commonLabels": {"alertname": "CriticalSLOBurnRate14_4x"},
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "CriticalSLOBurnRate14_4x",
                        "severity": "critical",
                        "job": "payment-service",
                        "burn_rate": "14.4x",
                    },
                    "annotations": {"summary": "payment burn"},
                }
            ],
        }
    )
    assert [item["service"] for item in parsed.firing] == ["payment-service"]
    assert parsed.firing[0]["burn_rate"] == "14.4x"
    assert parsed.unroutable == []


def test_alertmanager_webhook_routes_payment_not_orders():
    client, stub = _client()
    response = client.post(
        "/api/v1/sre-alerts",
        json={
            "receiver": "coreops-autonomous-operator",
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "CriticalSLOBurnRate14_4x",
                        "service": "payment-service",
                        "severity": "critical",
                        "burn_rate": "14.4x",
                    },
                    "annotations": {"summary": "payment"},
                }
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "SLO_BURN_HANDLED"
    assert [alert["service"] for alert in stub.alerts] == ["payment-service"]
    assert "orders-service" not in {alert["service"] for alert in stub.alerts}


def test_job_label_is_enough_and_unknown_job_is_not_orders():
    client, stub = _client()
    response = client.post(
        "/api/v1/sre-alerts",
        json={
            "status": "firing",
            "alerts": [
                {"status": "firing", "labels": {"alertname": "HighSLOBurnRate6x", "job": "inventory-service", "severity": "high"}},
                {"status": "firing", "labels": {"alertname": "HighSLOBurnRate6x", "job": "prometheus", "severity": "high"}},
            ],
        },
    )
    assert response.status_code == 200
    assert [alert["service"] for alert in stub.alerts] == ["inventory-service"]
    assert response.json()["unroutable"][0]["service"] is None


def test_missing_service_is_422_and_does_not_remediate():
    client, stub = _client()
    response = client.post("/api/v1/sre-alerts", json={"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "CriticalSLOBurnRate14_4x", "severity": "critical"}}]})
    assert response.status_code == 422
    assert response.json()["status"] == "UNROUTABLE_ALERT"
    assert stub.alerts == []


def test_flat_payload_without_service_is_422():
    client, stub = _client()
    response = client.post("/api/v1/sre-alerts", json={"alertname": "CriticalSLOBurnRate14_4x", "severity": "critical"})
    assert response.status_code == 422
    assert stub.alerts == []


def test_flat_payload_still_routes():
    client, stub = _client()
    response = client.post(
        "/api/v1/sre-alerts",
        json={"service": "orders-service", "alertname": "LatencySLODegradationP99", "severity": "warning"},
    )
    assert response.status_code == 200
    assert stub.alerts[0]["service"] == "orders-service"
    assert stub.alerts[0]["burn_rate"] is None


def test_resolved_webhook_does_not_remediate():
    client, stub = _client()
    response = client.post(
        "/api/v1/sre-alerts",
        json={
            "status": "resolved",
            "alerts": [
                {"status": "resolved", "labels": {"service": "payment-service", "alertname": "CriticalSLOBurnRate14_4x"}}
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "RESOLVED_NO_ACTION"
    assert stub.alerts == []


def test_duplicate_services_in_one_webhook_are_healed_once():
    client, stub = _client()
    alert = {"status": "firing", "labels": {"service": "orders-service", "alertname": "CriticalSLOBurnRate14_4x", "severity": "critical"}}
    response = client.post("/api/v1/sre-alerts", json={"status": "firing", "alerts": [alert, dict(alert)]})
    assert response.status_code == 200
    assert len(stub.alerts) == 1
