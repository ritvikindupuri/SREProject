import os
import socket
import threading
import time

import httpx
import uvicorn
from fastapi.testclient import TestClient

import controller
from self_healer import SRESelfHealer
from service_loader import load_service, reset_runtime_state


class _Server(uvicorn.Server):
    def install_signal_handlers(self):
        return None


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(app, port):
    server = _Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError(f"service on port {port} did not start")
        time.sleep(0.05)
    return server, thread


def test_alertmanager_webhook_resets_a_live_payment_service():
    reset_runtime_state()
    payment = load_service("payment_main", "services/payment-service/main.py")
    orders = load_service("orders_main", "services/orders-service/main.py")
    inventory = load_service("inventory_main", "services/inventory-service/main.py")
    gateway = load_service("gateway_main", "services/api-gateway/main.py")

    ports = {name: _free_port() for name in ("payment", "orders", "inventory", "gateway")}
    running = [
        _serve(payment.app, ports["payment"]),
        _serve(orders.app, ports["orders"]),
        _serve(inventory.app, ports["inventory"]),
        _serve(gateway.app, ports["gateway"]),
    ]
    os.environ["PAYMENT_URL"] = f"http://127.0.0.1:{ports['payment']}"
    os.environ["ORDERS_URL"] = f"http://127.0.0.1:{ports['orders']}"
    os.environ["INVENTORY_URL"] = f"http://127.0.0.1:{ports['inventory']}"
    os.environ["GATEWAY_URL"] = f"http://127.0.0.1:{ports['gateway']}"
    controller.self_healer = SRESelfHealer(apps_v1=None)

    payment_url = os.environ["PAYMENT_URL"]
    try:
        with httpx.Client(timeout=5.0) as http:
            configured = http.post(
                f"{payment_url}/api/chaos/configure",
                json={"failure_rate": 1.0, "added_latency_ms": 40},
            )
            assert configured.status_code == 200
            assert http.get(f"{payment_url}/api/chaos").json()["failure_rate"] == 1.0

            payload = {
                "version": "4",
                "status": "firing",
                "receiver": "coreops-autonomous-operator",
                "groupLabels": {"alertname": "CriticalSLOBurnRate14_4x"},
                "commonLabels": {"alertname": "CriticalSLOBurnRate14_4x", "severity": "critical"},
                "alerts": [
                    {
                        "status": "firing",
                        "labels": {
                            "alertname": "CriticalSLOBurnRate14_4x",
                            "service": "payment-service",
                            "severity": "critical",
                            "burn_rate": "14.4x",
                            "job": "payment-service",
                        },
                        "annotations": {"summary": "payment availability burn"},
                        "startsAt": "2026-12-11T04:00:00.000Z",
                        "endsAt": "0001-01-01T00:00:00Z",
                    }
                ],
            }
            started = time.perf_counter()
            response = TestClient(controller.app).post("/api/v1/sre-alerts", json=payload)
            wall_ms = (time.perf_counter() - started) * 1000

            assert response.status_code == 200, response.text
            incident = response.json()["incidents"][0]
            assert incident["service"] == "payment-service"
            reset = next(action for action in incident["actions"] if action["action"] == "reset_failure_state")
            assert reset["request_body"] == {"failure_rate": 0.0, "added_latency_ms": 0}
            assert reset["ok"] is True
            assert reset["http_status"] == 200
            state = http.get(f"{payment_url}/api/chaos").json()
            assert state == {"failure_rate": 0.0, "added_latency_ms": 0}
            assert http.get(f"{os.environ['GATEWAY_URL']}/api/control/circuit-breaker").json()["open_circuits"] == []
            assert http.get(f"{os.environ['ORDERS_URL']}/api/control/degradation").json()["degraded_dependencies"] == []
            assert http.get(f"{os.environ['INVENTORY_URL']}/api/control/degradation").json()["degraded_dependencies"] == []
            assert incident["elapsed_ms"] > 0
            with open("/tmp/coreops-remediation-timing.txt", "w", encoding="utf-8") as handle:
                handle.write(f"wall_ms={wall_ms:.3f}\noperator_elapsed_ms={incident['elapsed_ms']}\n")
    finally:
        for server, thread in running:
            server.should_exit = True
            thread.join(timeout=5)
