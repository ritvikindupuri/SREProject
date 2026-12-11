#!/usr/bin/env bash
# Alertmanager -> operator -> payment reset, then Falco-shaped quarantine label
# and NetworkPolicy deny, on a kind cluster with Calico (kindnet does not enforce NetworkPolicy).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
CLUSTER_NAME="${CLUSTER_NAME:-coreops}"
export PATH="${HOME}/.local/bin:${PATH}"

if ! docker info >/dev/null 2>&1; then
  sudo chmod 666 /var/run/docker.sock
fi

echo "Building service images"
docker build -t coreops/gateway:latest services/api-gateway
docker build -t coreops/orders:latest services/orders-service
docker build -t coreops/payment:latest services/payment-service
docker build -t coreops/inventory:latest services/inventory-service
docker build -t coreops/operator:latest operator

if kind get clusters 2>/dev/null | grep -qx "$CLUSTER_NAME"; then
  kind delete cluster --name "$CLUSTER_NAME"
fi

cat > /tmp/coreops-kind.yaml <<'EOF'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking:
  disableDefaultCNI: true
  podSubnet: 192.168.0.0/16
nodes:
  - role: control-plane
EOF

kind create cluster --name "$CLUSTER_NAME" --config /tmp/coreops-kind.yaml

# kind load hits a containerd digest bug on multi-arch images, and the kind node
# often cannot reach Docker Hub. Save images on the host and import them with ctr.
load_image() {
  local image="$1"
  echo "loading ${image} into ${CLUSTER_NAME}-control-plane"
  docker save "$image" | docker exec -i "${CLUSTER_NAME}-control-plane" ctr -n k8s.io images import -
}

for image in docker.io/calico/cni:v3.29.2 docker.io/calico/node:v3.29.2 docker.io/calico/kube-controllers:v3.29.2; do
  docker pull "$image"
  load_image "$image"
done
kubectl apply -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.2/manifests/calico.yaml
if ! kubectl -n kube-system rollout status daemonset/calico-node --timeout=180s; then
  # Kernels without ipset (and without xt_statistic, which also breaks kube-proxy
  # iptables mode) leave Felix unready. BPF mode programs policy and service NAT
  # without those modules. Readiness can stay false while ipset retries; the
  # later ClusterIP and NetworkPolicy checks are the proof the dataplane works.
  echo "Calico iptables dataplane did not become Ready; enabling Felix BPF"
  kubectl -n kube-system set env daemonset/calico-node \
    FELIX_BPFENABLED=true \
    FELIX_BPFCONNECTTIMELOADBALANCING=Disabled \
    FELIX_BPFKUBEPROXYIPTABLESCLEANUPENABLED=true
  bpf_ready=0
  for _ in $(seq 1 40); do
    if kubectl -n kube-system logs -l k8s-app=calico-node -c calico-node --tail=300 | grep -q "Finished applying BPF programs"; then
      bpf_ready=1
      break
    fi
    sleep 3
  done
  if [ "$bpf_ready" -ne 1 ]; then
    echo "Felix did not attach BPF programs"
    exit 1
  fi
fi

for image in coreops/gateway:latest coreops/orders:latest coreops/payment:latest coreops/inventory:latest coreops/operator:latest; do
  load_image "$image"
done
for image in prom/prometheus:v2.54.0 prom/alertmanager:v0.27.0; do
  docker pull "$image"
  load_image "$image"
done

kubectl apply -f k8s/base/rbac.yaml
kubectl apply -f k8s/base/gateway.yaml
kubectl apply -f k8s/base/orders.yaml
kubectl apply -f k8s/base/payment.yaml
kubectl apply -f k8s/base/inventory.yaml
kubectl apply -f k8s/base/operator.yaml
kubectl apply -f security/network-policies/quarantine-policy.yaml
kubectl create configmap prometheus-config \
  --from-file=observability/prometheus/prometheus.yml \
  --from-file=observability/prometheus/slo_alerts.yml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl create configmap alertmanager-config \
  --from-file=alertmanager.yml=observability/alertmanager/alertmanager.yml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f k8s/observability/prometheus.yaml
kubectl apply -f k8s/observability/alertmanager.yaml

# One payment pod so the in-memory chaos flag and the Service reset hit the same process.
kubectl scale deploy/payment-service --replicas=1
kubectl rollout status deployment/orders-service --timeout=240s
kubectl rollout status deployment/payment-service --timeout=240s
kubectl rollout status deployment/inventory-service --timeout=240s
kubectl rollout status deployment/api-gateway --timeout=240s
kubectl rollout status deployment/sentinel-operator --timeout=240s
kubectl rollout status deployment/alertmanager --timeout=240s
kubectl rollout status deployment/prometheus --timeout=240s

echo "--- alertmanager webhook resets payment failure_rate ---"
kubectl exec deploy/payment-service -- python -c 'import json,urllib.request; req=urllib.request.Request("http://127.0.0.1:8002/api/chaos/configure", data=json.dumps({"failure_rate":1,"added_latency_ms":0}).encode(), headers={"Content-Type":"application/json"}); print(urllib.request.urlopen(req, timeout=5).read().decode())'

START_NS=$(date +%s%N)
kubectl exec deploy/payment-service -- python -c 'import json,urllib.request; body=[{"labels":{"alertname":"CriticalSLOBurnRate14_4x","service":"payment-service","severity":"critical","burn_rate":"14.4x","job":"payment-service"},"annotations":{"summary":"payment availability burn"},"startsAt":"2026-12-11T04:00:00.000Z"}]; req=urllib.request.Request("http://alertmanager:9093/api/v2/alerts", data=json.dumps(body).encode(), headers={"Content-Type":"application/json"}); print(urllib.request.urlopen(req, timeout=5).read().decode())'

STATUS=""
for _ in $(seq 1 30); do
  STATUS=$(kubectl exec deploy/sentinel-operator -- python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8088/api/v1/status", timeout=5).read().decode())' || true)
  if echo "$STATUS" | grep -q 'reset_failure_state'; then
    break
  fi
  sleep 1
done
END_NS=$(date +%s%N)
printf '%s\n' "$STATUS" > /tmp/coreops-operator-status.json
python3 - <<PY
import json
start = $START_NS
end = $END_NS
status = json.load(open("/tmp/coreops-operator-status.json"))
incidents = status["sre_incidents_remediated"]
assert incidents, status
incident = incidents[-1]
assert incident["service"] == "payment-service", incident
reset = next(action for action in incident["actions"] if action["action"] == "reset_failure_state")
assert reset["request_body"] == {"failure_rate": 0.0, "added_latency_ms": 0}, reset
assert reset["ok"] is True, reset
assert reset["http_status"] == 200, reset
restart = next(action for action in incident["actions"] if action["action"] == "restart_workload")
assert restart["ok"] is True, restart
print(f"MEASURED alertmanager-to-operator wall_ms={(end-start)/1e6:.1f}")
print(f"MEASURED operator_elapsed_ms={incident['elapsed_ms']}")
PY

echo "--- quarantine label and network policy ---"
POD=$(kubectl get pod -l app=orders-service -o jsonpath='{.items[0].metadata.name}')
POD_IP=$(kubectl get pod "$POD" -o jsonpath='{.status.podIP}')
kubectl exec deploy/payment-service -- python -c "import urllib.request; print(urllib.request.urlopen('http://${POD_IP}:8001/healthz', timeout=5).read().decode())"

QSTART_NS=$(date +%s%N)
kubectl exec deploy/sentinel-operator -- python -c "import json,urllib.request; body={'rule':'Unauthorized Shell Spawned in Production Container','priority':'Critical','output':'shell','output_fields':{'k8s.pod.name':'${POD}','k8s.ns.name':'default','container.name':'orders-service','proc.name':'bash','proc.cmdline':'bash'}}; req=urllib.request.Request('http://127.0.0.1:8088/api/v1/security-events', data=json.dumps(body).encode(), headers={'Content-Type':'application/json'}); print(urllib.request.urlopen(req, timeout=10).read().decode())" | tee /tmp/coreops-quarantine.json
QEND_NS=$(date +%s%N)
python3 - <<PY
import json
body = json.load(open("/tmp/coreops-quarantine.json"))
assert body["label_patched"] is True, body
assert body["incident"]["pod_name"] == "${POD}"
print(f"MEASURED quarantine_webhook_wall_ms={($QEND_NS - $QSTART_NS)/1e6:.1f}")
print(f"MEASURED quarantine_operator_elapsed_ms={body['elapsed_ms']}")
PY
kubectl get pod "$POD" --show-labels | grep -q 'coreops.io/quarantine=true'

blocked=0
for _ in $(seq 1 8); do
  if kubectl exec deploy/payment-service -- python -c "import urllib.request; urllib.request.urlopen('http://${POD_IP}:8001/healthz', timeout=3).read()" >/dev/null 2>&1; then
    sleep 1
  else
    blocked=1
    break
  fi
done
if [ "$blocked" -ne 1 ]; then
  echo "NETWORK POLICY DID NOT BLOCK TRAFFIC to ${POD_IP}"
  exit 1
fi
echo "quarantine network policy blocked traffic to ${POD} (${POD_IP})"

echo "--- release clears the label ---"
kubectl exec deploy/sentinel-operator -- python -c "import urllib.request; req=urllib.request.Request('http://127.0.0.1:8088/api/v1/quarantine/release?target_name=${POD}', method='POST'); print(urllib.request.urlopen(req, timeout=10).read().decode())"
LABEL=$(kubectl get pod "$POD" -o jsonpath='{.metadata.labels.coreops\.io/quarantine}')
if [ -n "$LABEL" ]; then
  echo "label still present: $LABEL"
  exit 1
fi
echo "e2e checks passed"
