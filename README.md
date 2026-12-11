# CoreOps Platform — Cloud-Native SRE & DevSecOps Platform

> Four Python services, a per-service Prometheus burn-rate SLO, an operator that remediates the service named in an Alertmanager webhook, and a Falco Helm install whose critical events quarantine a pod by label.

---

## Description

CoreOps is a small Kubernetes demo: a 99.9% availability SLO per service, and a quarantine label that a NetworkPolicy uses to drop traffic to one pod.

CoreOps runs four Python services that take real HTTP requests, write orders to SQLite (or PostgreSQL when `DATABASE_URL` is set), and publish Prometheus metrics. Prometheus evaluates a 99.9% availability SLO per service. Alertmanager posts the standard webhook body to the operator, which resets that service's chaos state, opens and then closes a gateway circuit breaker, tells the other services to degrade, and rollout-restarts the Deployment when the Kubernetes API is available. Falco is installed from `security/falco/values.yaml`; Falcosidekick posts kernel events to the operator. The operator patches `coreops.io/quarantine=true` onto the named pod so the quarantine NetworkPolicy denies its traffic, and writes a JSON incident file. The attack simulator posts that same JSON shape without spawning a process.

For full in-depth architecture specifications, mathematical models, and threat mappings, see the complete [Technical Documentation](docs/CoreOps_Technical_Documentation.pdf).

---

## What the running code actually produces

HTTP metrics, orders, and stock changes come from the processes in this repo. A few paths are explicit simulators: `chaos_injector.py` flips an in-memory failure flag, and `attack_simulator.py` posts a Falco-shaped JSON document. Neither one is a kernel event.

| Data | How it is produced |
| :--- | :--- |
| **HTTP calls and orders** | `traffic-engine/load_generator.py` sends HTTP requests to the API gateway. Orders are rows in SQLite by default (`orders.db` via SQLAlchemy). Set `DATABASE_URL` to use PostgreSQL; `psycopg2` is installed for that. |
| **Inventory** | The inventory service keeps stock in a process-local dict. A reserve that exceeds stock returns HTTP 400. |
| **Prometheus metrics** | Each service records `time.time() - start_time` with `prometheus_client`. Availability alerts use `http_requests_total` on `/api/*` only, grouped by the Prometheus `job` label. |
| **Security events** | With Falco installed, Falcosidekick POSTs the event JSON to `/api/v1/security-events`. The attack simulator can POST the same shape. The operator writes `forensic_audit_logs/INC-SEC-*.json` and patches the pod label when the API client is configured. The file is ordinary JSON written by a normal overwrite. |

---

## Key Features

* **Four Python services:** API gateway, orders (SQLite by default), payment (in-memory idempotency map), and inventory (in-memory stock).
* **Per-service multi-window burn alerts:** 99.9% availability (0.1% error budget). `CriticalSLOBurnRate14_4x` pages when both the 1h and 5m windows exceed 14.4 × 0.001. `HighSLOBurnRate6x` uses the 6h and 30m windows at 6×. Each alert carries `service: {{ $labels.job }}`.
* **Grafana dashboards:** Request rate, latency percentiles, 5xx ratio, and `sentinel_quarantined_workloads_active`. The screenshots below are from a sample run; the numbers in the captions describe those images.
* **Falco on the cluster:** `security/falco/values.yaml` installs Falco (modern eBPF driver) and Falcosidekick. Custom rules cover a shell in a container, a service-account token read, and reads of `/etc/shadow`. Falcosidekick sends critical events to the operator. Docker Compose does not run Falco.
* **Operator remediation:** On an SLO webhook the operator calls `GET /healthz`, opens the gateway circuit breaker, POSTs degradation to the other services, POSTs `/api/chaos/configure` (payment uses `failure_rate`; orders and inventory use `error_rate`), rollout-restarts the Deployment through the Kubernetes API, then clears degradation and closes the breaker if the reset succeeded. On a Falco webhook it patches `coreops.io/quarantine=true` and `sentinel.mesh/quarantine=true`. The response field `elapsed_ms` is the measured duration of that call. There is no fixed latency target.
* **Container defaults:** Images run as UID 10001. The Kubernetes manifests for the four application services set `runAsNonRoot`, `allowPrivilegeEscalation: false`, and `capabilities.drop: [ALL]`. Root filesystems are writable. The Kyverno policy checks non-root and dropped capabilities. It does not require a read-only root filesystem.
* **Simulators:** `load_generator.py` sends traffic, `chaos_injector.py` sets the chaos flags, and `attack_simulator.py` posts Falco-shaped JSON. Pass `--pod` with a real pod name when you want the label patch to succeed.

---

## System Architecture

![CoreOps Platform System Architecture](docs/images/architecture-diagram.jpg)

<div align="center">
  <strong>Figure 1. CoreOps Platform – SRE & DevSecOps Architecture</strong>
</div>

---

### Flow-by-Flow Explanation of the Architecture

The CoreOps architecture is organized into six interconnected layers working as a continuous, closed-loop SRE and DevSecOps platform:

1. **Traffic & Simulation Engine (Box 1):**
   - **Load Generator (`traffic-engine/load_generator.py`):** Establishes real TCP connections and dispatches live HTTP GET/POST transactions to the API Gateway to generate baseline production workload.
   - **Chaos Injector (`traffic-engine/chaos_injector.py`):** Directly issues chaos control payloads to `/api/chaos/configure` on downstream services to simulate cascading dependencies, artificial latency, and 5xx error spikes.
   - **Attack Simulator (`traffic-engine/attack_simulator.py`):** POSTs a Falco-shaped JSON body for a shell or a service-account token read. It does not spawn a shell or read a token. `--pod` and `--namespace` set `k8s.pod.name` and `k8s.ns.name`.

2. **Core Services Runtime Layer (Box 2):**
   - **API Gateway (`:8005` / `:8000`):** The single ingress entry point built on FastAPI/Uvicorn. It routes client requests across `/api/*`, `/api/orders`, `/api/inventory`, and `/api/payments`, while recording end-to-end latency histograms.
   - **Orders Service (`:8001`):** Writes orders to SQLite through SQLAlchemy, reserves stock with the inventory service, and calls the payment service. If the operator has marked inventory degraded, the order fails fast with HTTP 503 and `x-coreops-degraded: fail-fast` (that response is counted as `degraded`, not as a 5xx, so it does not page orders-service). If payment is marked degraded, the order is stored as `PAYMENT_DEFERRED` and returned as HTTP 202.
   - **Inventory Service (`:8003`):** Maintains atomic stock counters and inventory reservation logic for hardware SKUs, returning real HTTP 400 rejections when stock depletes.
   - **Payment Service (`:8002`):** Processes a payment and keeps an in-memory idempotency map. Its chaos flag is `failure_rate` (not `error_rate`). Injected failures return HTTP 503 so they count toward the availability SLO.

3. **Observability & SRE Pipeline (Box 3):**
   - **Prometheus (`:9090`):** Scrapes `/metrics` every 5 seconds. Burn alerts are evaluated per `job` and only on `endpoint=~"/api/.*"`, so scrapes of `/metrics` and `/healthz` do not dilute the ratio. The fast burn must hold for 2 minutes (`for: 2m`) before it pages. The slow burn uses `for: 15m`.
   - **Grafana (`:3000`):** Connects to Prometheus as a live time-series datasource to render pre-provisioned dashboards covering Golden Signals, service health, and SLO error budget consumption.
   - **Alertmanager (`:9093`):** Ingests firing SLO burn alerts from Prometheus, deduplicates and groups alerts, and routes them via webhook (`POST /api/v1/sre-alerts`) to the autonomous operator.

4. **Autonomous Operator Control Plane (Box 4):**
   - **CoreOps Operator (`:8088`):** A custom Python/FastAPI controller exposing `/metrics` and `/api/v1/status` to manage autonomous remediation across the cluster.
   - **Quarantine Engine (`quarantine.py`):** Reads `output_fields["k8s.pod.name"]` and `k8s.ns.name` from a Falco or Falcosidekick JSON body. It patches those labels with the Kubernetes API (in-cluster config, otherwise kubeconfig). It does not shell out to `kubectl`. It writes the event JSON under `forensic_audit_logs/`. If the API client is missing or the pod name is missing, the file is still written and `label_patched` is false.
   - **SRE Self-Healer (`self_healer.py`):** Parses an Alertmanager webhook (`alerts[].labels.service` or `job`) and does not default a missing service to orders-service. For a firing alert it runs the calls listed under Key Features. A resolved webhook is ignored. The payment reset body is `{"failure_rate": 0.0, "added_latency_ms": 0}`.

5. **Security & Policy Assets (Box 5):**
   - **Falco (`security/falco/values.yaml`):** Helm values for chart `falcosecurity/falco` 9.2.2. `driver.kind` is `modern_ebpf`. The same rules as `falco_rules.local.yaml` are passed in `customRules`. Falcosidekick's webhook address is `http://coreops-operator.default.svc.cluster.local:8088/api/v1/security-events` with `minimumpriority: critical`.
   - **Kubernetes YAML (`k8s/base/`):** Deployments, Services, and RBAC. Images are `coreops/*:latest`, matching `docker compose` builds. The operator ServiceAccount `sentinel-operator-sa` can patch pods and deployments. A second Service, `coreops-operator`, is the webhook DNS name used by Alertmanager and Falcosidekick.
   - **Quarantine NetworkPolicy (`security/network-policies/quarantine-policy.yaml`):** Denies all ingress and egress for pods with label `coreops.io/quarantine=true`. It does not select other pods. `default-deny-all.yaml` is optional and is not applied by the demo: there are no allow policies, so applying it would block the whole namespace. kindnet does not enforce NetworkPolicy; the kind script installs Calico.
   - **Kyverno (`security/policies/kyverno-zero-trust-policies.yaml`):** Requires `runAsNonRoot: true` and `capabilities.drop: [ALL]`.

6. **Outputs & Visibility (Box 6):**
   - Grafana, Prometheus, Alertmanager, `GET /api/v1/status`, the JSON files under `forensic_audit_logs/`, and the quarantine label.

---

## Live Observability & Telemetry Dashboards

The CoreOps platform provides deep, real-time observability across the 4 Golden Signals, Google SRE error budget burndown rates, and automated security containment metrics.

### 1. Grafana 4 Golden Signals & Security Dashboard

![CoreOps Grafana Dashboard](docs/images/grafana-dashboard.png)

<div align="center">
  <strong>Figure 2. CoreOps Real-Time Grafana 4 Golden Signals and Security Containment Dashboard</strong>
</div>

<br/>

The numbers below describe the captured screenshots. They are not a live guarantee.

**Data Explanation:**
* **Panel 1 (Traffic / Throughput):** Request rate by route. In the screenshot, `/api/inventory/items` is about 1.72 req/s, with `/api/orders` beside it.
* **Panel 2 (Latency Percentiles):** In the screenshot, P50 is about 30ms, P95 about 50ms, and P99 about 240ms at the spike.
* **Panel 3 (Errors):** 5xx and 4xx ratios for `endpoint=~"/api/.*"`, the same paths the SLO rules use. The orange threshold in the panel is 0.001.
* **Panel 4 (Remediation count and active quarantines):** Plots `sentinel_auto_remediations_total` and `sentinel_quarantined_workloads_active`. In the screenshot the gauge steps from 0 to 2 after two simulator events. The panel does not calculate a mean time to repair.

---

### 2. Prometheus Scraped Real-Time Transaction Counters

![Prometheus Total HTTP Requests Table](docs/images/prometheus-http-total.png)

<div align="center">
  <strong>Figure 3. Prometheus Scraped Real-Time Transaction Counters Across Microservices</strong>
</div>

<br/>

**Data Explanation:**
* The screenshot shows counters scraped from the services: 148 payment responses with `status_code="200"`, 148 inventory responses with `status_code="200"`, and 148 order responses with `status_code="201"`.

---

### 3. Prometheus Per-Endpoint Request Rate Evaluation

![Prometheus Per-Endpoint Request Rate](docs/images/prometheus-rate-query.png)

<div align="center">
  <strong>Figure 4. Prometheus Real-Time Per-Endpoint Request Rate Evaluation</strong>
</div>

<br/>

**Data Explanation:**
* Evaluates the PromQL expression `sum(rate(http_requests_total[1m])) by (endpoint)` in real time.
* Displays per-route throughput rates (e.g. `0.60 req/s` on `/metrics` and `0.22 req/s` on `/healthz`), confirming active scraping and synthetic customer session progression.

---

### 4. Prometheus Google SRE Multi-Window Multi-Burn-Rate Alert Evaluation

![Prometheus SLO Burn Rate Alert Definition](docs/images/prometheus-slo-alerts.png)

<div align="center">
  <strong>Figure 5. Prometheus Multi-Window Multi-Burn-Rate Alert Rule Definition</strong>
</div>

<br/>

**Data Explanation:**
* The screenshot shows an earlier rendering of `CriticalSLOBurnRate14_4x`. The rule in `observability/prometheus/slo_alerts.yml` is the per-job form below. Both windows have to be true for the same `job`, and only `/api/*` requests are counted:
  $$\left( \frac{\text{Errors}_{1\text{h, job}}}{\text{Total}_{1\text{h, job}}} > 0.0144 \right) \land \left( \frac{\text{Errors}_{5\text{m, job}}}{\text{Total}_{5\text{m, job}}} > 0.0144 \right)$$
* A short spike that misses the 1h window does not page. A slow burn that misses the 5m window does not page. The alert then waits `for: 2m`.

---

## Tech Stack

| Domain | Technologies |
| :--- | :--- |
| **Microservices and API** | Python 3.11, FastAPI, SQLAlchemy, Uvicorn, HTTPX, Pydantic |
| **Containerization and Orchestration** | Docker, Docker Compose, Kubernetes (Deployments, Services, RBAC, NetworkPolicies) |
| **SRE and Observability** | Prometheus, Alertmanager, Grafana, PromQL, Google SRE Error Budget Mathematics |
| **Cloud-Native Security** | Falco Helm values (`driver.kind: modern_ebpf`) and Falcosidekick, Kyverno checks for non-root and dropped capabilities, quarantine NetworkPolicy |
| **Testing and Simulation** | Threaded HTTP load generator, chaos flag injector, synthetic Falco JSON poster |

---

## Setup Instructions (Step-by-Step From Scratch)

Follow these baby steps to set up and run the entire platform from scratch on a clean machine.

### Step 1: Install Python (If Not Already Installed)

Choose your operating system to install Python 3.10+:

* **Windows (via winget or installer):**
  ```powershell
  winget install Python.Python.3.11
  ```
  *(Or download and run the installer from [python.org/downloads](https://www.python.org/downloads/). Ensure you check the box **"Add python.exe to PATH"**).*
* **macOS (via Homebrew):**
  ```bash
  brew install python3
  ```
* **Linux (Ubuntu/Debian):**
  ```bash
  sudo apt update && sudo apt install -y python3 python3-pip python3-venv
  ```

**Verify Python Installation:**
```bash
python --version
# Output should show: Python 3.10.x, 3.11.x, 3.12.x, or higher
```

---

### Step 2: Install Docker Desktop (If Not Already Installed)

Docker Desktop provides the container engine and Docker Compose orchestrator:

* **Windows:**
  ```powershell
  winget install Docker.DockerDesktop
  ```
  *(Or download from [docker.com/products/docker-desktop](https://www.docker.com/products/docker-desktop/)).*
* **macOS:**
  ```bash
  brew install --cask docker
  ```
* **Linux:**
  ```bash
  sudo apt install -y docker.io docker-compose-v2
  sudo systemctl enable --now docker
  sudo usermod -aG docker $USER
  ```

**Launch Docker Desktop:**
1. Open Docker Desktop from your Start Menu / Applications folder.
2. Wait 15–30 seconds until the bottom status icon turns green ("Engine running").

**Verify Docker Installation:**
```bash
docker --version
docker compose version
```

---

### Step 3: Clone the Repository

Clone the project repository and enter the directory:

```bash
git clone https://github.com/ritvikindupuri/SREProject.git
cd SREProject
```

---

### Step 4: Set Up a Python Virtual Environment & Install Tooling

Create an isolated virtual environment and install the simulation dependencies:

* **Windows (PowerShell):**
  ```powershell
  python -m venv venv
  .\venv\Scripts\Activate.ps1
  pip install requests
  ```
  *(If PowerShell displays an Execution Policy error, run: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` then activate again).*

* **macOS / Linux (Bash):**
  ```bash
  python3 -m venv venv
  source venv/bin/activate
  pip install requests
  ```

---

### Step 5: Launch the Entire Platform Stack

Build and launch the four application services, the operator, Prometheus, Alertmanager, and Grafana:

```bash
docker compose up -d --build
```

---

### Step 6: Verify All Containers Are Running & Healthy

Run the container status check:

```bash
docker compose ps
```

**Expected Output:**
```
NAME                   IMAGE                       STATUS
coreops-alertmanager   prom/alertmanager:v0.27.0   Up (healthy)
coreops-gateway        coreops/gateway:latest      Up (healthy)
coreops-grafana        grafana/grafana:11.1.0      Up (healthy)
coreops-operator       coreops/operator:latest     Up (healthy)
coreops-prometheus     prom/prometheus:v2.54.0     Up (healthy)
inventory-service      coreops/inventory:latest    Up (healthy)
orders-service         coreops/orders:latest       Up (healthy)
payment-service        coreops/payment:latest      Up (healthy)
```

---

### Step 7: Verify Core Health Endpoints

Test that the API Gateway and Operator are responding:

* **Windows (PowerShell):**
  ```powershell
  Invoke-RestMethod -Uri "http://localhost:8005/healthz"
  Invoke-RestMethod -Uri "http://localhost:8088/healthz"
  ```
* **macOS / Linux (cURL):**
  ```bash
  curl http://localhost:8005/healthz
  curl http://localhost:8088/healthz
  ```

**Expected Output:**
```json
{"status": "healthy", "service": "api-gateway"}
{"status": "healthy", "operator": "CoreOps-Controller-v1"}
```

---

## How to Use the App (Click-by-Click Guide)

### Step 1: Open the Dashboards in Your Browser
Open your web browser and navigate to the following endpoints:
1. **Grafana Golden Signals Dashboard:**  
   Open **http://localhost:3000**  
   - Username: `admin`  
   - Password: `admin`  
   - Navigate to **Dashboards > CoreOps > CoreOps Platform SRE & Security Observability**.
2. **Prometheus Engine:** Open **http://localhost:9090**
3. **CoreOps Operator Control Plane:** Open **http://localhost:8088/api/v1/status**
4. **API Gateway Catalog:** Open **http://localhost:8005/api/inventory/items**

---

### Step 2: Generate Continuous Live User Traffic
In a PowerShell terminal, start the live synthetic traffic engine:
```powershell
python traffic-engine/load_generator.py --rate 0.05 --workers 3
```
* **What happens:** 3 concurrent workers begin browsing the catalog, checking stock, and executing orders.
* **What to observe in Grafana:** Watch Panel 1 (Traffic Throughput) rise to 3–6 req/s and Panel 2 (Latency) render smooth P50, P95, and P99 latency curves.

---

### Step 3: Post a synthetic Falco event
The Falco rules in `security/falco/falco_rules.local.yaml` match a shell in a container and a read of a service-account token. The simulator only POSTs JSON in that shape:
```powershell
python traffic-engine/attack_simulator.py --attack shell --target orders-service
```
```powershell
python traffic-engine/attack_simulator.py --attack token-scrape --target payment-service
```
* **What happens:** The operator stores the event and writes `forensic_audit_logs/INC-SEC-*.json`. On Docker Compose there is no Kubernetes API, so `label_patched` is false and no pod is isolated. On a cluster, pass `--pod` with the real pod name; the operator patches `coreops.io/quarantine=true`. The HTTP response includes `elapsed_ms` for that call.
* **What to observe in Grafana:** Panel 4 plots `sentinel_quarantined_workloads_active`.
* **What to observe in the operator API:** `GET http://localhost:8088/api/v1/status` lists recorded incidents, including the process fields that were in the JSON.
* **What to observe on disk:** `forensic_audit_logs/INC-SEC-*.json`, a JSON record of the event.

---

### Step 4: Trigger SRE 14.4x SLO Error Budget Burn Rate
In the second terminal, inject cascading downstream failures to test the SRE alerting system:
```powershell
python traffic-engine/chaos_injector.py --scenario burn-rate --duration 30
```
* **What happens:** `chaos_injector.py` sets orders `error_rate` to 0.15 and payment `failure_rate` to 0.20. Payment failures are HTTP 503. The injector clears the flags itself when the duration ends. Separately, once Prometheus has been firing `CriticalSLOBurnRate14_4x` for 2 minutes, Alertmanager posts a webhook and the operator resets the service named by the alert. A webhook with no `service` or `job` label returns HTTP 422 and does not touch orders-service.
* **What to observe in Grafana:** Panel 3 is the 5xx ratio. User-facing `/api/*` errors move it. `/metrics` and `/healthz` scrapes do not.
* **What to observe in Prometheus:** `http://localhost:9090/alerts`. The fast-burn rule stays pending until the `for: 2m` hold elapses, and only if both the 1h and 5m ratios for that job are above 0.0144.
* **What to observe in the operator:** `GET /api/v1/status` shows one incident per service with the actions that returned success. Payment's reset body uses `failure_rate`.

---

### Step 5: Test Real Inventory Out-of-Stock Logic and Restocking
View current stock levels:
```powershell
Invoke-RestMethod -Uri "http://localhost:8005/api/inventory/items" | Format-Table
```
Restock items via the API Gateway:
```powershell
Invoke-RestMethod -Uri "http://localhost:8005/api/inventory/restock?item_id=ITEM-SRV-01&quantity=500" -Method Post
```

---

### Step 6: Release a Workload from Quarantine
After completing forensic investigation of a quarantined workload, release it via the Operator control plane:
```powershell
Invoke-RestMethod -Uri "http://localhost:8088/api/v1/quarantine/release?target_name=orders-service" -Method Post
```

---

### Step 7: Run the One-Click Automated Demo
To run the full end-to-end demonstration sequence automatically:
```powershell
.\run_demo.ps1
```

---

## Tests

From the repo root, with the dev dependencies in `requirements-dev.txt`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

The tests cover Alertmanager payload parsing (including the refusal to default to orders-service), the remediation HTTP calls and their bodies, the payment `failure_rate` contract (an `error_rate` body is HTTP 422), gateway circuit breaking, orders fail-fast, and quarantine label patches through a Kubernetes API client. `tests/test_remediation_integration.py` runs the four service apps and posts a real Alertmanager body at the operator.

## Kubernetes and Falco

Apply the workloads, the quarantine policy, and the operator RBAC:

```bash
kubectl apply -f k8s/base/rbac.yaml
kubectl apply -f k8s/base/
kubectl apply -f security/network-policies/quarantine-policy.yaml
```

Prometheus and Alertmanager need their configmaps first. `k8s/observability/` documents the `kubectl create configmap` commands. Alertmanager posts to `http://coreops-operator:8088/api/v1/sre-alerts`.

Install Falco with the values file (chart 9.2.2, which depends on Falcosidekick 0.14):

```bash
helm repo add falcosecurity https://falcosecurity.github.io/charts
helm repo update
helm upgrade --install falco falcosecurity/falco \
  --version 9.2.2 \
  --namespace falco --create-namespace \
  -f security/falco/values.yaml
```

`tests/e2e_kind.sh` builds the images, creates a kind cluster with Calico, and checks the Alertmanager reset path plus the quarantine label and the NetworkPolicy deny. It needs Docker, kind, kubectl, and enough memory to pull Calico. If the node kernel has no `ipset` module, Calico's iptables dataplane stays unready; the script then turns on Felix BPF so ClusterIP and NetworkPolicy still work. The kind node in this environment cannot pull from Docker Hub, so the script imports images with `ctr`.

## Technical Documentation

For the comprehensive engineering design document formatted in technical publication style:

[Read the Full Technical Documentation](docs/CoreOps_Technical_Documentation.pdf)
