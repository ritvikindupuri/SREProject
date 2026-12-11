from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from service_loader import load_service, reset_runtime_state

ROOT = Path(__file__).resolve().parents[1]


def setup_function():
    reset_runtime_state()


def test_payment_rejects_error_rate_and_accepts_failure_rate():
    payment = load_service("payment_main", "services/payment-service/main.py")
    client = TestClient(payment.app)
    rejected = client.post("/api/chaos/configure", json={"error_rate": 0.0, "added_latency_ms": 0})
    assert rejected.status_code == 422
    accepted = client.post("/api/chaos/configure", json={"failure_rate": 1.0, "added_latency_ms": 0})
    assert accepted.status_code == 200
    assert client.get("/api/chaos").json()["failure_rate"] == 1.0


def test_orders_and_inventory_keep_error_rate():
    orders = load_service("orders_main", "services/orders-service/main.py")
    inventory = load_service("inventory_main", "services/inventory-service/main.py")
    assert TestClient(orders.app).post(
        "/api/chaos/configure", json={"error_rate": 0.25, "added_latency_ms": 5}
    ).status_code == 200
    assert TestClient(inventory.app).post(
        "/api/chaos/configure", json={"error_rate": 0.5, "added_latency_ms": 0}
    ).status_code == 200


def test_gateway_circuit_breaker_stops_proxying():
    gateway = load_service("gateway_main", "services/api-gateway/main.py")
    client = TestClient(gateway.app)
    opened = client.post("/api/control/circuit-breaker", json={"service": "payment-service", "open": True})
    assert opened.status_code == 200
    blocked = client.get("/api/payments/transactions/does-not-matter")
    assert blocked.status_code == 503
    assert blocked.json()["error"] == "circuit_open"
    closed = client.post("/api/control/circuit-breaker", json={"service": "payment-service", "open": False})
    assert closed.json()["open"] is False


def test_orders_fail_fast_when_inventory_is_degraded():
    orders = load_service("orders_main", "services/orders-service/main.py")
    client = TestClient(orders.app)
    assert client.post(
        "/api/control/degradation",
        json={"failed_service": "inventory-service", "enabled": True},
    ).status_code == 200
    response = client.post(
        "/api/orders",
        json={"customer_id": "c1", "item_id": "ITEM-SRV-01", "quantity": 1, "unit_price": 10},
    )
    assert response.status_code == 503
    assert response.headers["x-coreops-degraded"] == "fail-fast"


def test_slo_rules_are_per_service_and_ignore_scrapes():
    with open(ROOT / "observability/prometheus/slo_alerts.yml", encoding="utf-8") as handle:
        spec = yaml.safe_load(handle)
    rules = spec["groups"][0]["rules"]
    by_name = {rule["alert"]: rule for rule in rules}
    for name in ("CriticalSLOBurnRate14_4x", "HighSLOBurnRate6x"):
        expr = by_name[name]["expr"]
        assert "sum by (job)" in expr
        assert 'endpoint=~"/api/.*"' in expr
        assert by_name[name]["labels"]["service"] == "{{ $labels.job }}"
    latency = by_name["LatencySLODegradationP99"]["expr"]
    assert "sum by (le, endpoint, service)" in latency
