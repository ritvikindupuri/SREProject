import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from k8s import ApiException, load_core_v1

logger = logging.getLogger("coreops-operator.quarantine")

_UNSET = object()
QUARANTINE_LABELS = {
    "coreops.io/quarantine": "true",
    "sentinel.mesh/quarantine": "true",
}


class QuarantineEngine:
    def __init__(self, core_v1=_UNSET, forensic_dir: Optional[str] = None):
        self.quarantined_targets: Dict[str, Dict[str, Any]] = {}
        self.forensic_dir = forensic_dir or os.getenv("FORENSIC_DIR", "./forensic_audit_logs")
        if core_v1 is _UNSET:
            self.core_v1 = load_core_v1()
        else:
            self.core_v1 = core_v1

    def isolate_workload(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Record the Falco event and patch the pod quarantine label when the API is reachable.

        The NetworkPolicy in security/network-policies/quarantine-policy.yaml already
        selects ``coreops.io/quarantine=true`` and denies that pod's ingress and egress.
        This method does not create a NetworkPolicy and does not capture process memory.
        """
        started = time.perf_counter()
        output_fields = event.get("output_fields") if isinstance(event.get("output_fields"), dict) else {}
        pod_name = output_fields.get("k8s.pod.name") or None
        container_name = output_fields.get("container.name")
        namespace = output_fields.get("k8s.ns.name") or "default"
        if pod_name is not None:
            pod_name = str(pod_name)
        target_name = pod_name or container_name or "unknown-target"
        rule_triggered = event.get("rule") or "Unknown Threat"
        incident_id = f"INC-SEC-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}"

        logger.warning(
            "Containment requested for %s namespace=%s rule=%s incident=%s",
            target_name,
            namespace,
            rule_triggered,
            incident_id,
        )

        label_applied, label_error = self._apply_kubernetes_quarantine_label(pod_name, namespace)
        label_action = {
            "action": "patch_quarantine_label",
            "pod_name": pod_name,
            "namespace": namespace,
            "labels": dict(QUARANTINE_LABELS),
            "ok": label_applied,
        }
        if label_applied:
            label_action["skipped"] = False
        else:
            label_action["skipped"] = self.core_v1 is None or not pod_name or pod_name == "unknown-target"
            label_action["reason"] = label_error

        forensic_record = {
            "incident_id": incident_id,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "target": target_name,
            "pod_name": pod_name,
            "container_name": container_name,
            "namespace": namespace,
            "threat_rule": rule_triggered,
            "priority": event.get("priority") or "CRITICAL",
            "raw_event": event.get("output"),
            "process_tree": {
                "process_name": output_fields.get("proc.name"),
                "cmdline": output_fields.get("proc.cmdline"),
                "parent_cmdline": output_fields.get("proc.pcmdline"),
                "user": output_fields.get("user.name"),
            },
            "containment_status": "LABEL_APPLIED" if label_applied else "RECORDED_ONLY",
            "k8s_label_patched": label_applied,
            "remediation_actions": [],
        }
        os.makedirs(self.forensic_dir, exist_ok=True)
        filepath = os.path.join(self.forensic_dir, f"{incident_id}.json")
        write_action = {
            "action": "write_forensic_record",
            "path": filepath,
            "ok": False,
        }
        forensic_record["remediation_actions"] = [label_action, write_action]
        try:
            with open(filepath, "w", encoding="utf-8") as handle:
                json.dump(forensic_record, handle, indent=2)
            write_action["ok"] = True
        except OSError as exc:
            write_action["ok"] = False
            write_action["error"] = str(exc)
            logger.error("Failed to write forensic record %s: %s", filepath, exc)

        # Rewrite so the stored file includes the final write result.
        if write_action["ok"]:
            with open(filepath, "w", encoding="utf-8") as handle:
                json.dump(forensic_record, handle, indent=2)

        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        forensic_record["elapsed_ms"] = elapsed_ms
        if write_action["ok"]:
            with open(filepath, "w", encoding="utf-8") as handle:
                json.dump(forensic_record, handle, indent=2)

        self.quarantined_targets[target_name] = forensic_record
        logger.info(
            "Containment record %s for %s label_patched=%s elapsed_ms=%s path=%s",
            incident_id,
            target_name,
            label_applied,
            elapsed_ms,
            filepath,
        )
        return forensic_record

    def get_quarantined_list(self):
        return list(self.quarantined_targets.values())

    def release_quarantine(self, target_name: str) -> bool:
        record = self.quarantined_targets.get(target_name)
        if record is None:
            return False
        pod_name = record.get("pod_name") or target_name
        namespace = record.get("namespace") or "default"
        self._remove_kubernetes_quarantine_label(pod_name, namespace)
        self.quarantined_targets.pop(target_name, None)
        logger.info("Workload %s released from quarantine.", target_name)
        return True

    def _apply_kubernetes_quarantine_label(self, pod_name: Optional[str], namespace: str):
        if not pod_name or pod_name == "unknown-target":
            return False, "pod name missing from event output_fields"
        if self.core_v1 is None:
            return False, "kubernetes API client is not configured"
        body = {"metadata": {"labels": dict(QUARANTINE_LABELS)}}
        try:
            self.core_v1.patch_namespaced_pod(name=pod_name, namespace=namespace, body=body)
        except ApiException as exc:
            reason = f"kubernetes API error {getattr(exc, 'status', None)}: {getattr(exc, 'reason', exc)}"
            logger.error("Failed to label pod %s/%s: %s", namespace, pod_name, reason)
            return False, reason
        except Exception as exc:
            logger.error("Failed to label pod %s/%s: %s", namespace, pod_name, exc)
            return False, str(exc)
        logger.info("Patched pod %s/%s with quarantine labels", namespace, pod_name)
        return True, None

    def _remove_kubernetes_quarantine_label(self, pod_name: Optional[str], namespace: str) -> bool:
        if not pod_name or pod_name == "unknown-target" or self.core_v1 is None:
            return False
        body = [
            {"op": "remove", "path": "/metadata/labels/coreops.io~1quarantine"},
            {"op": "remove", "path": "/metadata/labels/sentinel.mesh~1quarantine"},
        ]
        try:
            self.core_v1.patch_namespaced_pod(
                name=pod_name,
                namespace=namespace,
                body=body,
                _content_type="application/json-patch+json",
            )
        except Exception as exc:
            logger.error("Failed to clear quarantine labels on %s/%s: %s", namespace, pod_name, exc)
            return False
        return True
