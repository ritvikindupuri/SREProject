import inspect
import json

import controller
from fastapi.testclient import TestClient
from k8s import ApiException
from quarantine import QuarantineEngine


FALCO_EVENT = {
    "hostname": "falco-xxxxx",
    "output": "CRITICAL Unauthorized shell spawned in container",
    "priority": "Critical",
    "rule": "Unauthorized Shell Spawned in Production Container",
    "source": "syscall",
    "tags": ["container", "mitre_execution"],
    "output_fields": {
        "container.name": "orders-service",
        "k8s.pod.name": "orders-service-7d8bf84b9-real",
        "k8s.ns.name": "payments",
        "proc.name": "bash",
        "proc.cmdline": "bash -i",
        "proc.pcmdline": "runc",
        "user.name": "root",
    },
}


class FakeCore:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def patch_namespaced_pod(self, name, namespace, body, **kwargs):
        if self.error:
            raise self.error
        self.calls.append({"name": name, "namespace": namespace, "body": body, "kwargs": kwargs})


def test_quarantine_patches_pod_through_the_api_and_writes_a_plain_record(tmp_path):
    core = FakeCore()
    engine = QuarantineEngine(core_v1=core, forensic_dir=str(tmp_path))
    result = engine.isolate_workload(FALCO_EVENT)

    assert result["k8s_label_patched"] is True
    assert result["containment_status"] == "LABEL_APPLIED"
    assert result["namespace"] == "payments"
    assert core.calls[0]["name"] == "orders-service-7d8bf84b9-real"
    assert core.calls[0]["namespace"] == "payments"
    assert core.calls[0]["body"]["metadata"]["labels"] == {
        "coreops.io/quarantine": "true",
        "sentinel.mesh/quarantine": "true",
    }
    stored = json.loads(next(tmp_path.glob("INC-SEC-*.json")).read_text())
    text = json.dumps(stored).lower()
    assert "cryptographic" not in text
    assert "immutable" not in text
    assert "1.2" not in text
    assert stored["elapsed_ms"] >= 0
    assert stored["remediation_actions"][0]["ok"] is True
    assert stored["remediation_actions"][1]["action"] == "write_forensic_record"
    assert stored["remediation_actions"][1]["ok"] is True
    source = inspect.getsource(QuarantineEngine)
    assert "kubectl" not in source
    assert "subprocess" not in source


def test_missing_api_client_records_the_event_without_claiming_a_label(tmp_path):
    engine = QuarantineEngine(core_v1=None, forensic_dir=str(tmp_path))
    result = engine.isolate_workload(FALCO_EVENT)
    assert result["k8s_label_patched"] is False
    assert result["containment_status"] == "RECORDED_ONLY"
    label_action = result["remediation_actions"][0]
    assert label_action["ok"] is False
    assert label_action["skipped"] is True
    assert "kubernetes API client" in label_action["reason"]
    joined = json.dumps(result["remediation_actions"]).lower()
    assert "memory" not in joined
    assert "rerout" not in joined


def test_api_404_is_reported_and_does_not_raise(tmp_path):
    core = FakeCore(error=ApiException(status=404, reason="Not Found"))
    engine = QuarantineEngine(core_v1=core, forensic_dir=str(tmp_path))
    result = engine.isolate_workload(FALCO_EVENT)
    assert result["k8s_label_patched"] is False
    assert "404" in result["remediation_actions"][0]["reason"]


def test_event_without_a_pod_name_does_not_call_the_api(tmp_path):
    core = FakeCore()
    engine = QuarantineEngine(core_v1=core, forensic_dir=str(tmp_path))
    event = {"rule": "something", "priority": "Warning", "output_fields": {"container.name": "orders-service"}}
    result = engine.isolate_workload(event)
    assert core.calls == []
    assert result["pod_name"] is None
    assert result["k8s_label_patched"] is False


def test_release_removes_labels_with_a_json_patch(tmp_path):
    core = FakeCore()
    engine = QuarantineEngine(core_v1=core, forensic_dir=str(tmp_path))
    result = engine.isolate_workload(FALCO_EVENT)
    assert engine.release_quarantine(result["target"]) is True
    removal = core.calls[1]
    assert removal["kwargs"]["_content_type"] == "application/json-patch+json"
    assert removal["body"][0]["path"] == "/metadata/labels/coreops.io~1quarantine"
    assert engine.release_quarantine(result["target"]) is False


def test_security_webhook_reports_whether_the_label_was_applied(tmp_path):
    controller.quarantine_engine = QuarantineEngine(core_v1=FakeCore(), forensic_dir=str(tmp_path))
    client = TestClient(controller.app)
    response = client.post("/api/v1/security-events", json=FALCO_EVENT)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "INCIDENT_RECORDED"
    assert body["label_patched"] is True
    assert body["incident"]["pod_name"] == "orders-service-7d8bf84b9-real"
    assert isinstance(body["elapsed_ms"], (int, float))
