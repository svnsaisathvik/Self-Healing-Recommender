# Self-Protecting Recommender Platform

CSE 816 Software Production Engineering, Final Project (Domain: **AIOps**)

A small movie recommender (FastAPI + MovieLens) delivered through a full DevOps pipeline,
with an AIOps layer that decides whether each release is safe, rolls back bad releases,
tells load problems apart from bad deploys, and explains incidents in plain English.

## Architecture

```
git push ─► GitHub ─webhook─► Jenkins ─► pytest ─► docker build ─► Docker Hub
                                                                       │
                                     Ansible (roles) ◄─────────────────┘
                                            │
                    ┌───────────── Kubernetes (minikube) ─────────────┐
                    │  recommender stable pods (HPA 2-6)               │
                    │  recommender canary pod                          │
                    │  canary-gate · watcher · chatops · traffic-gen   │
                    └──────────────┬──────────────────────────────────┘
                                   │ JSON logs (Filebeat)
                                   ▼
                       Logstash ─► Elasticsearch ─► Kibana
                                   ▲
              AIOps components read logs from here and act via the Kubernetes API
```

| Layer | Tools |
|---|---|
| Version control | Git, GitHub |
| CI/CD | Jenkins pipeline + GitHub webhook (via ngrok) |
| Containers | Docker, Docker Compose, Docker Hub |
| Config management | Ansible (roles) |
| Orchestration / scaling | Kubernetes (minikube), HPA, metrics-server |
| Logging / monitoring | Filebeat, Logstash, Elasticsearch, Kibana |
| Secrets | HashiCorp Vault |
| App | Python, FastAPI, NumPy (item-kNN) |
| AIOps | scikit-learn (Isolation Forest), SciPy (KS test), Kubernetes Python client, Groq LLM |

## Services

### Our services (each is its own Docker image)

| Service | Image | Purpose | Runs | Replicas |
|---|---|---|---|---|
| recommender (stable) | `recommender` | Movie web page + recommendation API | always | 2-6 (HPA) |
| recommender (canary) | `recommender` (newer tag) | Same image, new version, judged by the gate | during a deploy | 0 or 1 |
| canary-gate | `canary-gate` | Compares canary vs stable logs, returns PROMOTE / ABORT with a reason | when Jenkins asks | 1 |
| watcher | `watcher` | Every 15 s checks recent logs; bad deploy -> rollback, load -> leave to HPA | always | exactly 1 |
| chatops | `chatops` | Chat page; explains incidents from logs, deploy events and git diff (Groq LLM) | always | 1 |
| traffic-gen | `traffic-gen` | Background users (~5 req/s) so the gate and watcher always have data | always | 1 |

The canary is not a separate service: it is the recommender image at a newer version,
labelled `track=canary` instead of `track=stable`.

### Infrastructure services (configured, not written)

| Service | Purpose | Runs on |
|---|---|---|
| Jenkins | CI/CD pipeline | laptop (systemd) |
| Vault | Docker Hub token, Groq API key | Docker on laptop |
| Elasticsearch, Logstash, Kibana | Log storage, parsing, dashboards | Docker on laptop |
| Filebeat | Ships pod logs to Logstash | minikube (DaemonSet) |
| metrics-server | CPU metrics for HPA | minikube addon |

### Recommender endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Web page: pick a user, see recommendations, click a movie; shows the build version |
| `GET /recommend?user_id=&n=` | Top-N movies for a user |
| `POST /feedback` | Movie click; **logged only** (no database, pods stay stateless) |
| `GET /users` | Sample user ids for the page |
| `GET /version` | Build number, git commit, track (stable / canary) |
| `GET /health` | Liveness probe |
| `GET /ready` | Readiness probe (model loaded) |

### Design decisions

| Decision | Choice | Reason |
|---|---|---|
| App structure | One recommender service (page + API together) | One image and one Deployment; the canary compares like with like; fits the timeline |
| Feedback storage | Log only, no database | Stateless pods scale and roll back freely; clicks still visible in Kibana |
| AIOps packaging | Three separate services and images (`canary-gate`, `watcher`, `chatops`) | Clear separation, each image installs only what it needs; shared code lives in `aiops/common/` and is copied into each image at build time |
| Pipeline builds | Rebuild only the services whose folder changed | Keeps builds fast with several images |

## Run the app locally

```bash
python3 -m venv .venv && . .venv/bin/activate      # any Python 3.12 venv
pip install -r app/requirements-dev.txt
cd app
python train.py                                     # builds artifacts/model.npz (~1 s)
uvicorn main:app --port 8000 --no-access-log        # open http://localhost:8000
```

Fault switches for a deliberately bad build (`app/faults.json`, or env vars to try them locally):

| Switch | Env override | Effect |
|---|---|---|
| `error_rate` | `FAULT_ERROR_RATE` | Share of `/recommend` calls that fail with HTTP 500 |
| `extra_latency_ms` | `FAULT_EXTRA_LATENCY_MS` | Delay added to every `/recommend` call |
| `delay_seconds` | `FAULT_DELAY_SECONDS` | Faults stay off until the pod has been up this long |

Health probes are never affected, so only the log-based AIOps layer can detect a faulty build.

Example log line (one per request, on stdout):

```json
{"ts":"2026-12-03T17:10:30.350Z","event":"request","req":"5d49c543","method":"GET","ep":"/recommend","user":1,"status":200,"latency_ms":3.12,"cold_start":false,"results":3,"version":"build-local","commit":"dev123","track":"stable","pod":"local"}
```

## Tests

```bash
cd app && python -m pytest          # 34 tests: model, fault switches, API + log format
```

| File | Covers |
|---|---|
| `app/tests/test_model.py` | Item-kNN on a tiny dataset with known answers, cold start, top-K, save/load |
| `app/tests/test_faults.py` | Fault switch loading, env overrides, clamping, delayed faults |
| `app/tests/test_api.py` | Every endpoint, input validation, response headers, JSON log fields, faults vs probes |

## Docker

`app/Dockerfile` has three stages:

| Stage | Does | Used by |
|---|---|---|
| `train` | Installs numpy, trains `model.npz` from the CSVs | the other two stages |
| `test` | Installs pytest, runs the test suite; the build fails if a test fails | Jenkins "Test" stage |
| `runtime` | Slim image: app code + model only, non-root user, health check | Docker Hub / Kubernetes |

```bash
docker build --target test -t recommender:test app/                       # run tests in Docker
docker build -t recommender:dev --build-arg APP_VERSION=build-1 \
             --build-arg GIT_COMMIT=$(git rev-parse --short HEAD) app/    # shipped image
docker run -p 8000:8000 recommender:dev
```

## Docker Compose

```bash
docker compose up -d --build        # http://localhost:8000
APP_PORT=8090 docker compose up -d --build
docker compose logs -f              # JSON log lines
docker compose down
```

## Kubernetes (minikube)

Manifests in `k8s/`, applied together with `kubectl apply -k k8s/` (listed in `k8s/kustomization.yaml`).
Day to day, Ansible deploys them (next section); the commands below are the manual equivalent.

| File | Creates | Purpose |
|---|---|---|
| `00-namespace.yaml` | Namespace `recommender` | Keeps the project's objects together |
| `10-deployment-stable.yaml` | Deployment `recommender-stable` (`track=stable`) | Main app; rolling update with zero downtime, probes, resource limits, non-root read-only container |
| `11-deployment-canary.yaml` | Deployment `recommender-canary` (`track=canary`) | 0 pods between deploys, 1 pod while a new version is judged |
| `20-service.yaml` | NodePort Service `recommender` (port 30080) | One address for all ready pods, stable and canary |
| `30-hpa.yaml` | HorizontalPodAutoscaler | Stable pods scale 2-6 at 60% of the CPU request |
| `kustomization.yaml` | (nothing itself) | Lists the files above and the default image tag, so a deploy can set the tag without editing them |

Key choices:

- **No `replicas:` on the stable Deployment**: the HPA owns the pod count; a fixed number would reset it on every apply.
- **`maxUnavailable: 0` + readiness on `/ready` + `preStop` sleep**: new pods get traffic only once the model is loaded, and old pods finish in-flight requests before they stop.
- **Service selects only `app: recommender`**: a ready canary pod automatically gets its share of real traffic (1 pod out of 3-7).
- **No ConfigMap for fault switches**: `FAULT_*` env vars override `faults.json`, so setting them from Kubernetes would hide the bad build committed to git.

```bash
minikube start
minikube addons enable metrics-server                        # CPU metrics for the HPA

# Build and load an image (Jenkins will do this through Docker Hub in Step 6)
docker build -t recommender:build-1 --build-arg APP_VERSION=build-1 \
             --build-arg GIT_COMMIT=$(git rev-parse --short HEAD) app/
minikube image load recommender:build-1

kubectl apply -k k8s/
kubectl -n recommender get deploy,pods,svc,hpa
minikube service -n recommender recommender                  # or http://$(minikube ip):30080
```

Everyday operations:

```bash
# Roll out a new version (zero downtime) and roll it back
kubectl -n recommender set image deployment/recommender-stable app=recommender:build-2
kubectl -n recommender rollout status deployment/recommender-stable
kubectl -n recommender rollout undo deployment/recommender-stable

# Canary: new version on 1 pod beside the stable ones, then back to 0
kubectl -n recommender set image deployment/recommender-canary app=recommender:build-2
kubectl -n recommender scale deployment/recommender-canary --replicas=1
kubectl -n recommender scale deployment/recommender-canary --replicas=0

# Logs and autoscaling
kubectl -n recommender logs -l app=recommender --tail=5 --prefix
kubectl -n recommender get hpa -w
```

Verified on minikube (Kubernetes v1.37):

| Check | Result |
|---|---|
| Rolling update build-1 → build-2 under continuous traffic | 175 / 175 requests returned 200; responses moved from build-1 to build-2 during the rollout |
| `rollout undo` | Back on build-1 |
| Canary at 1 pod beside 2 stable | 30 / 90 requests served by the canary, logs carry `track: canary` |
| HPA under ~50 req/s for 2 min | 2 → 4 → 6 pods within ~30 s of the CPU metric arriving, 6377 / 6377 requests returned 200; back to 2 about 4.5 min after the load stopped |

## Ansible + Vault

Ansible sets up the laptop and deploys the app; Vault holds the secrets. Everything runs
on this machine (`inventory.ini` has only `localhost`).

### Roles

| Role | Does |
|---|---|
| `prerequisites` | Checks docker, kubectl, minikube and the Python libraries; stops early with a clear message |
| `minikube` | Starts the cluster if it is down, enables `metrics-server`, checks the kubectl context |
| `vault` | Runs Vault in Docker, initialises it (first run), unseals it, enables KV v2 + audit log, writes the read-only `deployer` policy, creates the `deployer` AppRole, and checks that role can read but not write |
| `recommender` | Gets the image into the cluster (local load or Docker Hub push), applies `k8s/` with that image tag, waits for the rollout, then checks `/version` reports the new build |
| `jenkins_host` | One-time, with sudo: gives the `jenkins` user Docker access, a kubectl binary matching the cluster, a kubeconfig for minikube, and `python3-venv`; its handler restarts Jenkins only if the group membership changed |

### Playbooks

| Playbook | When |
|---|---|
| `setup.yml` | Once, and after a reboot (Vault restarts sealed; this unseals it). Safe to re-run |
| `vault-secrets.yml` | When a secret changes. Prompts for the Docker Hub username/token and Groq key (hidden input) |
| `deploy.yml` | Every release; the Jenkins pipeline runs it |
| `site.yml` | `setup.yml` then `deploy.yml` |
| `jenkins-host.yml` | Once before the first pipeline run (`-K` for the sudo password); again if minikube is recreated |

### Vault

| Item | Value |
|---|---|
| Address / UI | `http://127.0.0.1:8200` (published on localhost only), UI at `/ui` |
| Storage | Docker volume `recommender-vault-data` (survives restarts) |
| Audit log | `/vault/logs/audit.log` in volume `recommender-vault-logs`, secret values hashed |
| Secrets | `secret/recommender/dockerhub` (`username`, `token`), `secret/recommender/groq` (`api_key`) |
| `deployer` policy | Read and list `secret/recommender/*`; nothing else |
| `deployer` AppRole | Tokens live 30 min (max 1 h); used by `deploy.yml` and, in Step 6, Jenkins |
| Local key files | `~/.spe-vault/init.json` (unseal key, root token), `~/.spe-vault/deployer-approle.json`; folder `0700`, files `0600`, outside the repo |

Lab simplifications, on purpose: one unseal key instead of 3-of-5, no TLS (port bound to
127.0.0.1), and the root token kept in a local file to write secrets.

### Run it

```bash
. ~/.venvs/spe/bin/activate                       # any Python 3.12 venv
pip install -r ansible/requirements.txt
ansible-galaxy collection install -r ansible/requirements.yml
export LC_ALL=C.UTF-8                             # Ansible needs a UTF-8 locale

cd ansible
ansible-playbook -i inventory.ini setup.yml
ansible-playbook -i inventory.ini vault-secrets.yml

docker build -t recommender:build-4 --build-arg APP_VERSION=build-4 ../app/
ansible-playbook -i inventory.ini deploy.yml -e image_tag=build-4                          # local image
ansible-playbook -i inventory.ini deploy.yml -e image_tag=build-4 -e image_source=dockerhub # via Docker Hub
```

`ansible.cfg` is ignored when the folder is world-writable (e.g. an NTFS mount); the commands
above still work because they pass `-i inventory.ini`.

Verified:

| Check | Result |
|---|---|
| `setup.yml` first run | Vault initialised, unsealed and configured (11 changes) |
| `setup.yml` second run | 0 changes (idempotent) |
| Vault restarted | Comes back sealed; `setup.yml` unseals it |
| `vault-secrets.yml` | Secrets written; deployer AppRole reads them, gets 403 when writing |
| `deploy.yml` build-1 → build-2 under continuous traffic | 234 / 234 requests returned 200, `/version` reports build-2 |
| `deploy.yml` with a new build-3 | Image loaded into minikube, rolled out, build-3 live |
| `deploy.yml` with an image that was never built | Stops before touching the cluster, says how to build it |

Not yet run: the `image_source=dockerhub` path, which needs your real Docker Hub token in Vault.

## CI/CD: Jenkins + GitHub webhook

Every push to `main` on GitHub builds, tests, publishes and deploys the app, and a browser
refresh then shows the new build number.

```
git push ─► GitHub ─webhook─► ngrok (public URL) ─► Jenkins :8080 ─► Jenkinsfile
   Checkout ─► Test (pytest in Docker) ─► Build image ─► Ansible tools ─► Push & deploy
                                                                            │
          Vault (Docker Hub token) ◄── ansible-playbook deploy.yml ◄────────┘
          Docker Hub ◄── push <user>/recommender:build-N
          minikube   ◄── rolling update, then /version must report build-N
```

| Stage | Does | Fails when |
|---|---|---|
| Checkout | Gets the pushed commit | Repository unreachable |
| Test | `docker build --target test`: trains the model and runs the 34 tests | Any test fails |
| Build image | Runtime image `recommender:build-N`, with `APP_VERSION=build-N` and the commit id baked in | Build error |
| Ansible tools | Creates (first run) or tops up the Ansible venv in `$JENKINS_HOME/venvs/ansible` | Package install error |
| Push & deploy | `deploy.yml -e image_source=dockerhub`: Docker Hub token from Vault, push, rolling update, smoke test | Push refused, rollout stuck, or `/version` never shows build-N |

Afterwards the pipeline deletes its test image and older Jenkins-built images (label
`built-by=jenkins`); the cluster pulls any version it needs from Docker Hub.

**Secrets:** Jenkins stores only the Vault `deployer` AppRole (`vault-role-id`,
`vault-secret-id`). The Docker Hub token never enters Jenkins: Ansible reads it from Vault,
logs in, pushes, and logs out.

### One-time setup

1. **Secrets in Vault** (prompts, hidden input):
   ```bash
   cd ansible && ansible-playbook -i inventory.ini vault-secrets.yml
   ```
   Docker Hub token: hub.docker.com → Account settings → Personal access tokens → *Read & Write*.

2. **Prepare the `jenkins` user** (asks for your sudo password):
   ```bash
   ansible-playbook -i inventory.ini jenkins-host.yml -K
   ```

3. **Jenkins credentials**: *Manage Jenkins → Credentials → System → Global credentials → Add*,
   kind **Secret text**, twice:

   | ID | Secret |
   |---|---|
   | `vault-role-id` | `role_id` from `~/.spe-vault/deployer-approle.json` |
   | `vault-secret-id` | `secret_id` from the same file |

   ```bash
   python3 -c "import json,os; d=json.load(open(os.path.expanduser('~/.spe-vault/deployer-approle.json'))); print(d['role_id']); print(d['secret_id'])"
   ```

4. **Pipeline job**: *New Item* → name `movie-recommender` → **Pipeline**, then:
   - *Triggers*: tick **GitHub hook trigger for GITScm polling**
   - *Pipeline*: **Pipeline script from SCM** → Git →
     `https://github.com/svnsaisathvik/Self-Healing-Recommender.git`, branch `*/main`,
     script path `Jenkinsfile` (a private repository also needs a GitHub credential here)

5. **Public URL for the webhook**:
   ```bash
   ngrok http 8080        # or, with your free static domain: ngrok http --url=<name>.ngrok-free.app 8080
   ```

6. **GitHub webhook**: repository *Settings → Webhooks → Add webhook*
   - Payload URL: `https://<ngrok address>/github-webhook/` (keep the trailing slash)
   - Content type: `application/json`, event: *Just the push event*

7. **Prove it**: change something visible (e.g. the heading in `app/templates/index.html`),
   push, and refresh `http://$(minikube ip):30080` once the run is green: the page shows
   `build-N` and the change.

The free ngrok address changes each time ngrok restarts unless you use your static domain;
if it changes, update the webhook's Payload URL.

## Repository layout

| Path | What lives there |
|---|---|
| `app/` | Recommender service, model, web page, tests |
| `aiops/` | Canary gate, watcher, ChatOps bot, shared helpers |
| `k8s/` | Kubernetes manifests |
| `ansible/` | Playbooks and roles (setup + deployment) |
| `infra/` | ELK stack config, Kibana dashboards |
| `loadtest/` | Locust load test |
| `Jenkinsfile` | CI/CD pipeline |

## Progress

- [x] Step 1: Repo and architecture
- [x] Step 2: Recommender app
- [x] Step 3: Tests, Docker, Compose
- [x] Step 4: Kubernetes manifests
- [x] Step 5: Ansible roles + Vault
- [ ] Step 6: Jenkins pipeline + webhook
- [ ] Step 7: ELK + Kibana
- [ ] Step 8: Canary gate
- [ ] Step 9: Watcher (rollback vs scale)
- [ ] Step 10: Load test vs bad deploy
- [ ] Step 11: ChatOps bot
- [ ] Step 12: Final dashboard + demo
