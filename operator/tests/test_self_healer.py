import inspect

import httpx

import self_healer
from self_healer import SRESelfHealer, chaos_reset_body


class FakeHTTP:
    def __init__(self, status_for=None):
        self.calls = []
        self.status_for = status_for or {}

    async def request(self, method, url, json=None):
        self.calls.append({"method": method, "url": url, "json": json})
        status = 200
        for needle, code in self.status_for.items():
            if needle in url:
                status = code
        if status >= 400:
            return httpx.Response(status, text="validation error")
        return httpx.Response(status, json={"ok": True})


class FakeApps:
    def __init__(self, error=None):
        self.patches = []
        self.error = error

    def patch_namespaced_deployment(self, name, namespace, body):
        if self.error:
            raise self.error
        self.patches.append((name, namespace, body))


def _alert(service="payment-service"):
    return {
        "service": service,
        "alertname": "CriticalSLOBurnRate14_4x",
        "severity": "critical",
        "burn_rate": "14.4x",
        "namespace": "default",
    }


async def test_payment_reset_uses_failure_rate_and_other_actions_run(monkeypatch):
    monkeypatch.setenv("ORDERS_URL", "http://orders.test:8001")
    monkeypatch.setenv("PAYMENT_URL", "http://payment.test:8002")
    monkeypatch.setenv("INVENTORY_URL", "http://inventory.test:8003")
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test:8000")
    http = FakeHTTP()
    apps = FakeApps()
    healer = SRESelfHealer(client=http, apps_v1=apps)

    result = await healer.handle_slo_burn_alert(_alert("payment-service"))

    reset = next(call for call in http.calls if call["url"].endswith("/api/chaos/configure"))
    assert reset["json"] == {"failure_rate": 0.0, "added_latency_ms": 0}
    assert chaos_reset_body("orders-service") == {"error_rate": 0.0, "added_latency_ms": 0}
    assert chaos_reset_body("inventory-service")["error_rate"] == 0.0

    names = [action["action"] for action in result["actions"]]
    assert names.count("health_check") == 1
    assert "open_circuit_breaker" in names
    assert "close_circuit_breaker" in names
    assert names.count("notify_degradation") == 2
    assert names.count("clear_degradation") == 2
    assert "reset_failure_state" in names
    assert "restart_workload" in names
    assert result["status"] == "REMEDIATED"
    assert all(action["ok"] for action in result["actions_executed"])
    assert result["actions_skipped"] == []
    assert apps.patches[0][0] == "payment-service"
    assert "kubectl.kubernetes.io/restartedAt" in apps.patches[0][2]["spec"]["template"]["metadata"]["annotations"]

    executed_names = {action["action"] for action in result["actions_executed"]}
    assert executed_names == {action["action"] for action in result["actions"] if action["ok"]}
    source = inspect.getsource(self_healer)
    assert "Triggered automated" not in source
    assert "graceful degradation mode" not in source


async def test_failed_payment_reset_leaves_the_breaker_open(monkeypatch):
    monkeypatch.setenv("PAYMENT_URL", "http://payment.test:8002")
    monkeypatch.setenv("ORDERS_URL", "http://orders.test:8001")
    monkeypatch.setenv("INVENTORY_URL", "http://inventory.test:8003")
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test:8000")
    http = FakeHTTP(status_for={"/api/chaos/configure": 422})
    healer = SRESelfHealer(client=http, apps_v1=None)

    result = await healer.handle_slo_burn_alert(_alert("payment-service"))

    names = [action["action"] for action in result["actions"]]
    assert "open_circuit_breaker" in names
    assert "close_circuit_breaker" not in names
    assert "clear_degradation" not in names
    reset = next(action for action in result["actions"] if action["action"] == "reset_failure_state")
    assert reset["ok"] is False
    assert reset["http_status"] == 422
    assert reset["request_body"] == {"failure_rate": 0.0, "added_latency_ms": 0}
    assert result["status"] == "REMEDIATION_INCOMPLETE"
    restart = next(action for action in result["actions"] if action["action"] == "restart_workload")
    assert restart["skipped"] is True
    assert restart["ok"] is False


async def test_orders_reset_uses_error_rate(monkeypatch):
    monkeypatch.setenv("ORDERS_URL", "http://orders.test:8001")
    monkeypatch.setenv("PAYMENT_URL", "http://payment.test:8002")
    monkeypatch.setenv("INVENTORY_URL", "http://inventory.test:8003")
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test:8000")
    http = FakeHTTP()
    healer = SRESelfHealer(client=http, apps_v1=FakeApps())
    await healer.handle_slo_burn_alert(_alert("orders-service"))
    reset = next(call for call in http.calls if call["url"].endswith("/api/chaos/configure"))
    assert reset["url"].startswith("http://orders.test:8001")
    assert reset["json"] == {"error_rate": 0.0, "added_latency_ms": 0}


async def test_unknown_service_is_not_remediated_as_orders():
    healer = SRESelfHealer(client=FakeHTTP(), apps_v1=None)
    result = await healer.handle_slo_burn_alert({"service": "prometheus", "alertname": "x"})
    assert result["status"] == "UNROUTABLE"
    assert result["actions"] == []
    assert result["service"] == "prometheus"
