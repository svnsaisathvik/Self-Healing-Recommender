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
| AIOps | scikit-learn (Isolation Forest), SciPy (KS test), Kubernetes REST API, Groq LLM |

## Services

### Our services (each is its own Docker image)

| Service | Image | Purpose | Runs | Replicas |
|---|---|---|---|---|
| recommender (stable) | `recommender` | Movie web page + recommendation API | always | 2-6 (HPA) |
| recommender (canary) | `recommender` (newer tag) | Same image, new version, judged by the gate | during a deploy | 0 or 1 |
| canary-gate | `canary-gate` | Compares canary vs stable logs, returns PROMOTE / ABORT with a reason | when Jenkins asks | 1 |
| watcher | `watcher` | Every 30 s checks the stable pods' logs against `policy.yaml`; bad release -> rollback, overload -> scale up, otherwise alert | always | exactly 1 |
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
| `recommender` | Gets the image into the cluster (local load or Docker Hub push), applies `k8s/` with that image (`deploy_track=stable`: every stable pod, canary to 0; `deploy_track=canary`: one canary pod, stable unchanged), waits for the rollout, then checks `/version` reports the new build |
| `elk` | Starts Elasticsearch, Logstash and Kibana (`infra/elk/`), installs the index template and 7-day retention, imports the Kibana dashboard, deploys Filebeat to minikube, then checks one request reaches Elasticsearch |
| `platform` | Builds, tests and publishes the canary-gate, watcher, chatops and traffic-gen images when their sources change (tag `src-<hash>`), puts the Groq key from Vault into the `chatops-groq` Secret, applies `k8s/platform/`, checks the watcher's first verdict and that the bot reaches the watcher |
| `canary_verdict` | Finds when the canary pod became ready, polls the gate until it decides; on ABORT removes the canary and fails |
| `dockerhub` | Shared: reads the Docker Hub token from Vault with the AppRole, logs in (and out, `tasks_from: logout`) |
| `jenkins_host` | One-time, with sudo: gives the `jenkins` user Docker access, a kubectl binary matching the cluster, a kubeconfig for minikube, and `python3-venv`; its handler restarts Jenkins only if the group membership changed |

### Playbooks

| Playbook | When |
|---|---|
| `setup.yml` | Once, and after a reboot (Vault restarts sealed; this unseals it). Also starts/updates the ELK stack and Filebeat. Safe to re-run |
| `vault-secrets.yml` | When a secret changes. Prompts for the Docker Hub username/token and Groq key (hidden input) |
| `platform.yml` | Every release (Jenkins), or by hand after changing `aiops/` or `loadtest/traffic_gen/` |
| `deploy.yml` | Every release, twice: `deploy_track=canary`, then (after PROMOTE) `deploy_track=stable` |
| `canary-verdict.yml` | Every release, between the two deploys: waits for the gate's verdict |
| `site.yml` | `setup.yml`, `platform.yml`, then `deploy.yml` |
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

The `image_source=dockerhub` path is verified through the Jenkins pipeline (next section).

## CI/CD: Jenkins + GitHub webhook

Every push to `main` on GitHub builds and tests the app, runs it as a **canary** beside the
current version, and releases it to every pod only if the canary gate says PROMOTE. A
browser refresh then shows the new build number.

```
git push ─► GitHub ─webhook─► ngrok (public URL) ─► Jenkins :8080 ─► Jenkinsfile
   Checkout ─► Test ─► Build image ─► Ansible tools ─► Platform services
      ─► Deploy canary ─► Canary analysis ─► Promote
                │               │               │
                │   canary gate: PROMOTE / ABORT (2 min of logs from Elasticsearch)
                ▼                               ▼
   build-N on 1 canary pod            rolling update of every stable pod to build-N
   (stable pods unchanged)            canary back to 0 pods
```

| Stage | Does | Fails when |
|---|---|---|
| Checkout | Gets the pushed commit | Repository unreachable |
| Test | `docker build --target test`: trains the model and runs the 34 tests | Any test fails |
| Build image | Runtime image `recommender:build-N`, with `APP_VERSION=build-N` and the commit id baked in | Build error |
| Ansible tools | Creates (first run) or tops up the Ansible venv in `$JENKINS_HOME/venvs/ansible` | Package install error |
| Platform services | `platform.yml`: canary gate, watcher, traffic generator; rebuilds (and tests) an image only if its source folder changed | Gate or watcher tests fail (including an invalid `policy.yaml`), rollout stuck, watcher cannot read the cluster or the logs |
| Deploy canary | `deploy.yml -e deploy_track=canary`: Docker Hub token from Vault, push, build-N on one canary pod | Push refused, canary never ready (it is then removed) |
| Canary analysis | `canary-verdict.yml`: asks the gate every 10 s until it decides (≥ 2 min); archives `canary-verdict.json` | **ABORT**: canary removed, build red with the gate's reason |
| Promote | `deploy.yml -e deploy_track=stable`: rolling update of the stable pods, canary to 0, smoke test | Rollout stuck, or `/version` never shows build-N |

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

Verified:

| Check | Result |
|---|---|
| Manual runs (#1, #2) | Green; `build-1` and `build-2` on Docker Hub, `build-2` rolled out to minikube |
| Push to `main` (#3) | Started by the webhook ("Started by GitHub push"), green, `build-3` pushed and live; the page showed the changed heading |
| Vault credentials | Jenkins logged in with the `deployer` AppRole and read the Docker Hub token; the token never appears in Jenkins |

## Logging: ELK + Kibana

Every request the recommender serves becomes one document in Elasticsearch, and the
Kibana dashboard *Recommender overview* charts them. The AIOps services (Steps 8-11) read
the same documents.

```
recommender pods ── stdout (one JSON line per request)
      │
Filebeat DaemonSet (minikube, namespace logging) ── adds pod, namespace, labels
      │  host.minikube.internal:5044
Logstash (Docker) ── parses JSON into app.*, uses the app's timestamp, routes by pod
      │
Elasticsearch (Docker) ── daily indices recommender-logs-YYYY.MM.dd, kept 7 days
      │
Kibana (Docker) ── data view, saved searches, dashboard        http://localhost:5601
```

`http://localhost:5601` opens the dashboard directly. (Kibana's own start page,
*Elasticsearch home*, calls the security API, which is off here, so the role replaces it.)

| Piece | Where | Notes |
|---|---|---|
| Elasticsearch, Logstash, Kibana 9.5.7 | `infra/elk/docker-compose.yml` | Memory-capped (2 GB / 1 GB / 1.5 GB; ~3.3 GB in use). Restart on their own after a reboot |
| Logstash pipeline | `infra/elk/logstash/pipeline/recommender.conf` | Ansible copies it to `~/.spe-elk/logstash-pipeline/`, which Logstash mounts and reloads automatically when it changes |
| Index template, retention | `infra/elasticsearch/` | Field types for `app.*` (status integer, latency float, ...); 1 shard, 0 replicas; delete after 7 days |
| Filebeat | `infra/filebeat/` (kustomize) | Reads `/var/log/containers/*_recommender_*.log`; read-only RBAC for pod metadata |
| Kibana objects | `infra/kibana/saved-objects.ndjson` | Data views `recommender-logs-*` and `aiops-events*`, 3 saved searches, 13 charts, 1 dashboard |

**Fields.** The app's JSON keys are stored under `app.` (`app.status`, `app.latency_ms`,
`app.version`, `app.track`, `app.pod`, ...), so they never clash with the fields Filebeat
adds (`kubernetes.*`). Example query in Discover: `app.ep : "/recommend" and app.status >= 500`.

**Dashboard panels.** Requests, error rate, p95 latency, pods serving · requests by version ·
requests per pod (shows HPA scaling and the canary's share) · p95 latency and error rate,
stable vs canary · status codes · endpoints table · most-clicked movies · AIOps decision
counts and decisions over time · AIOps decisions table · latest 5xx errors.

**AIOps timeline.** The four time charts (requests by version, requests per pod, p95 and
error rate by track) carry markers from the `aiops-events` index, so each curve shows the
decision that explains it:

| Marker | Decision | Typical picture |
|---|---|---|
| Green flag | PROMOTE (canary gate) | The version colour changes in *Requests by version* |
| Yellow bug | ABORT (canary gate) | A short canary spike in latency or errors, then the canary line stops |
| Red alert | ROLLBACK (watcher) | Stable p95 or errors climb, the marker, then the line drops back |
| Blue triangle | SCALE_UP (watcher) | More pods in *Requests per pod*, latency falls |

Hover a marker for the version, component and reason. A numbered circle groups several
markers that are close together; zoom in to separate them. Below the charts, *AIOps decisions
in this period* counts the four decisions, and *AIOps decisions over time* stacks every
decision (including HOLD, WARN, ALERT, RECOVERED, SCALE_RESTORE) per time bucket.

**Access.** Security is off (lab setup, like Vault's missing TLS), so nothing is published to
the LAN: Kibana and Elasticsearch listen on `127.0.0.1`; Logstash `:5044` and Elasticsearch
`:9200` are also published on the minikube network gateway (`192.168.49.1`), which only
this laptop and the cluster can reach.

**Changing the dashboard.** Edit it in Kibana, then *Stack Management → Saved objects →*
select *Recommender overview* → *Export* (include related objects) and replace
`infra/kibana/saved-objects.ndjson`. `setup.yml` re-imports it when the file changes.

```bash
cd ansible && ansible-playbook -i inventory.ini setup.yml          # starts / updates everything
curl -s 'localhost:9200/_cat/indices/recommender-logs-*?v'          # daily indices
kubectl -n logging logs ds/filebeat                                # Filebeat (warnings only)
docker logs recommender-logstash                                   # Logstash
```

Verified:

| Check | Result |
|---|---|
| `setup.yml` end-to-end check | Request id sent to the app found in Elasticsearch within ~20 s |
| `setup.yml` second run | 0 changes (idempotent) |
| 2 min of traffic, then count | 894 request lines in the pods, 894 documents in Elasticsearch (nothing lost) |
| Dashboard (headless Chrome screenshot) | All 12 panels render; showed the HPA scaling 2 → 6 pods under the test traffic |
| AIOps timeline (Step 12, headless Chrome, last 6 h) | All 15 panels render; markers line up with the day's 8 promotes, 2 aborts, 4 rollbacks and 4 scale-ups in `aiops-events` |
| Filebeat restart | Lines read before its pod cache loads lack `kubernetes.*`; Logstash fills namespace/pod from the file name, so they still land in `recommender-logs-*` |
| `git switch` to a branch without `infra/` | First version mounted the repo folder: git deleted and re-created it, the container kept the old empty folder, Logstash had no pipeline and logs stopped for 20 min (the canary gate then refused build-5). Filebeat kept the backlog: all 6,443 lines arrived after a restart. Now mounted from the copy outside the repo; with the repo folder removed, logs keep arriving |

## Canary gate

A new build first serves real traffic on **one canary pod** (1 of 3 pods, as the Service
spreads requests over all ready pods). For 2 minutes the gate compares the canary's request
logs with the stable pods' logs from the same minutes, then answers PROMOTE or ABORT.
The fault switches in `app/faults.json` never break `/health` or `/ready`, so a bad build
looks healthy to Kubernetes: only this log-based check stops it.

| Check | ABORT when | Why |
|---|---|---|
| `error_rate` | canary 5xx share > stable's + 2 points **and** a binomial test gives p < 0.01 | Users get errors; the test avoids aborting on 1 unlucky error |
| `latency_p95` | canary p95 of `/recommend` > max(1.5 × stable, stable + 25 ms) | Users wait; relative to stable, so it works for any baseline |
| `ks_test` | Kolmogorov-Smirnov: whole latency distribution shifted up (p < 0.01, median > 1.2×) | Catches a shift the p95 alone misses |
| `isolation_forest` | ≥ 50% of the canary's 15 s windows (error rate, p50, p95) are anomalies vs the last hour of stable windows | Learns what "normal" looks like from history |

ABORT if `error_rate` or `latency_p95` fails, or if `ks_test` **and** `isolation_forest` both fail.
Every check is one-sided: a canary that is faster or has fewer errors never fails, so a
performance fix is promoted. WAIT until 2 minutes and ≥ 50 canary requests; ABORT if that
takes more than 5 minutes (an unobserved build is never promoted). With no stable logs at
all after 2 minutes it ABORTs at once and says the log pipeline is down (stable always has
traffic from traffic-gen). Thresholds are env vars
(`GATE_*`, see `aiops/canary_gate/analysis.py`).

| Piece | Where |
|---|---|
| Decision rules (pure functions) | `aiops/canary_gate/analysis.py` |
| HTTP service, Elasticsearch queries | `aiops/canary_gate/main.py` (`POST /evaluate`, NodePort 30081) |
| Shared helpers (ES client, JSON log) | `aiops/common/` |
| Tests (13, run in the image's `test` stage) | `aiops/tests/test_canary_gate.py` |
| Background traffic (~5 visits/s) | `loadtest/traffic_gen/` |
| Manifests | `k8s/platform/` |

Each final verdict is stored in the `aiops-events` index and shown in the **AIOps decisions**
panel of the Kibana dashboard; Jenkins archives it as `canary-verdict.json`.

```bash
cd ansible
ansible-playbook -i inventory.ini platform.yml                                   # gate + traffic-gen (local images)
ansible-playbook -i inventory.ini deploy.yml -e image_tag=local-2 -e deploy_track=canary
ansible-playbook -i inventory.ini canary-verdict.yml -e image_tag=local-2        # PROMOTE (exit 0) / ABORT (exit 2)
ansible-playbook -i inventory.ini deploy.yml -e image_tag=local-2                # promote
```

Verified (local images, before the first pipeline run):

| Check | Result |
|---|---|
| Faster build (`local-1`) vs `build-3` | **PROMOTE** after 129 s: p95 5.0 ms vs 157.8 ms, 0 errors; all 4 checks passed (109 canary / 647 stable requests) |
| Promote `local-1` | Stable rolled to `local-1`, canary back to 0 |
| Bad build (`local-2`, `error_rate: 0.2`) vs `local-1` | **ABORT** after 126 s: `5xx 14.1% vs 0.0% (p=2.6e-47)`; Isolation Forest also flagged 100% of windows; canary removed, playbook exit 2 |
| Kibana | Both verdicts in the AIOps decisions panel; the canary's 27 errors in the errors panel |
| `platform.yml` second run | 0 changes (images not rebuilt) |

**Performance fix found on the dashboard.** `/recommend` took ~70 ms (p95 158 ms) in the pods
but 3 ms on the laptop. NumPy's BLAS started one thread per host core (12) inside a pod
limited to 0.5 CPU, so the CFS quota ran out early in each 100 ms period and the pod was
throttled. `OPENBLAS_NUM_THREADS=1` in `app/Dockerfile`: 67.9 → 2.9 ms per recommendation
(measured in a pod), and the background traffic now needs 2 stable pods instead of 5-6.

## Watcher

The canary gate judges a build **before** release; the watcher protects the stable version
**after** it, around the clock. Every 30 s it asks Elasticsearch for a summary of the stable
pods' last minutes (counts and percentiles per endpoint, one row per 15 s window, never raw
log lines), reads the Deployment and autoscaler from the Kubernetes API, and decides.

### What counts as bad: `aiops/watcher/policy.yaml`

The anomaly model learns what is *unusual*; the policy says what *matters*. Each endpoint
has its own SLO, so a low-traffic but important path is not drowned out by a busy one:

| Endpoint | SLO (not 5xx) | p95 limit | Critical |
|---|---|---|---|
| `/recommend` | 99.5% | 300 ms | |
| `/feedback` | 99.9% | 300 ms | yes: a failed click is lost data |
| `/`, `/users`, `/version` | 99.0% | 500 ms | |
| anything else | 99.0% | 1000 ms | |

| Layer | Breaks when | Why this way |
|---|---|---|
| `critical_rule` | A critical endpoint has any 5xx in the last minute | No sample size needed: one lost write matters even at 3 requests/min |
| `error_budget` | Burn rate (error rate ÷ (100 − SLO)%) ≥ 14 over 1 min **and** ≥ 6 over 5 min | Google SRE multi-window burn rate: fast to fire, but a single burst does not page |
| `latency_slo` | p95 above the limit in both windows | Same idea for slowness |
| anomaly (Isolation Forest) | 3 of the last 4 windows unusual vs the last hour **and** worse by a noticeable margin (p95 +20 ms or 5xx +1 point) | **Only warns.** Unusual is not the same as harmful |

SLO checks need ≥ 20 requests in 5 min per endpoint; with fewer, only the critical rule
judges. The policy is part of the watcher image and its tests load the real file: a typo
(unknown keys are rejected) or an impossible value fails the Jenkins build.

### What it does about it

| Situation | Diagnosis | Decision |
|---|---|---|
| Nothing broken | | `OK` (or `WARN` if only the anomaly model objects) |
| Broken, traffic ≥ 1.5× usual (or autoscaler maxed and CPU hot, no recent release) | Load | `HOLD` while the autoscaler adds pods; at its maximum `SCALE_UP` (+2, ceiling 10); at the ceiling `ALERT` |
| Broken, stable version live < 30 min, traffic normal | Bad release | `ROLLBACK` to the previous image |
| Broken, old version, normal traffic | Unknown | `ALERT`: no automatic fix is known to be safe |
| No logs at all | Log pipeline down | `NO_DATA` (never acts blind) |
| 10 min calm after a scale-up | | `SCALE_RESTORE`: autoscaler maximum back to its original value |

Load is checked before release age: if traffic itself changed, rolling back good code
would not help.

**Guards.** One action, then a 5 min cooldown (its effect must reach the logs first;
problems seen during the cooldown are `HOLD`, not blamed on the restored version). No
rollback while the window includes a moment when the watcher could not observe the platform
itself (Kubernetes API or Elasticsearch failing or slower than 5 s): then the machine, not the
release, is the likely cause. At most
4 actions per hour, then `ALERT`. It never rolls back its own rollback (it re-uses the old
ReplicaSet and marks it with annotations), never rolls back to the image it removed, and
waits while a rollout is in progress. `actions.dry_run: true` (or env `WATCHER_DRY_RUN=true`)
decides and records without changing anything. Exactly one watcher pod runs (Recreate).

**Least privilege.** Its ServiceAccount may `get`/`patch` only the `recommender-stable`
Deployment and autoscaler, and `list` ReplicaSets. Nothing else, no Secrets.

| Piece | Where |
|---|---|
| Policy | `aiops/watcher/policy.yaml` (validated by `policy.py`) |
| Layers + diagnosis (pure functions) | `aiops/watcher/detect.py` |
| One aggregation query per check | `aiops/watcher/metrics.py` |
| Kubernetes API (standard library, in-cluster token) | `aiops/watcher/kube.py` |
| Guards, events, loop | `aiops/watcher/engine.py` |
| HTTP: `/status`, `/history`, `/policy`, `POST /check` (NodePort 30082) | `aiops/watcher/main.py` |
| Tests (42, in the image's `test` stage) | `aiops/tests/test_watcher.py` |
| Deployment, Service, ServiceAccount, Role | `k8s/platform/watcher.yaml` |

Every action, alert, warning and recovery goes to the `aiops-events` index (Kibana's AIOps
decisions panel). Each rollback also shows in `kubectl rollout history` with its reason.

```bash
curl -s http://$(minikube ip):30082/status | python3 -m json.tool   # latest decision + all numbers
curl -s http://$(minikube ip):30082/history?n=10
kubectl -n recommender rollout history deployment/recommender-stable
```

Verified on the cluster (local images):

| Test | Result |
|---|---|
| Bad build (`error_rate: 0.3`) deployed straight to stable | **ROLLBACK** 56 s after it went live: `/recommend 5xx 18.7% now, 3.8% over 5 min; budget burning 37x / 8x. Bad release: local-3 live for 1 min, traffic normal`. Back on build-6, `RECOVERED` 90 s later |
| Same, second run (after the fix below) | ROLLBACK after 25 s → `HOLD` (cooldown) → `RECOVERED` |
| Bug found by the first run | 30 s after the rollback the windows still held the bad pods' errors, now judged against the restored build-6 (old, so "no safe fix"): a false `ALERT`. Now `HOLD` during the cooldown; test added |
| Overload, ~300 → 850 req/s (usual 6) | `HOLD` while the autoscaler went 2 → 6; at 6/6 with p95 400 ms: **SCALE_UP** 6 → 8; cooldown `HOLD`s; still breaking: **SCALE_UP** 8 → 10 (ceiling), then `HOLD` (cooldown) instead of a premature ceiling `ALERT` |
| Load stops | `RECOVERED` 80 s later; the autoscaler went 10 → 2 pods; after 10 calm minutes **SCALE_RESTORE**: maximum back to 6, annotation removed |
| `platform.yml` | Builds + tests the watcher; its first check returned `OK` with real cluster and log data (RBAC and Elasticsearch both reachable) |
| Jenkins build #7 | Watcher built, tested and pushed to Docker Hub by the pipeline; first verdict `OK`; build-7 promoted |
| Noise found after build #7 | The hour before was so steady that p95 3.0 → 3.4 ms counted as unusual: a `WARN` on a normal deploy. Windows now count as worse only by a margin a user would notice (`anomaly.min_latency_increase_ms`, `min_error_increase`); test added |
| False rollback (20:08-20:10 IST) | The whole laptop stalled for 2 min: the watcher's own Kubernetes API calls timed out 3 times, every endpoint (even `/feedback`, which does no work) went from ~1 ms to ~900 ms. When the API answered again the watcher saw slow requests, normal traffic and a 9-minute-old build-7, and **rolled back a healthy build**. Fix: while the 5-min window includes a time when the watcher itself could not observe the platform (failed, or slower than `diagnosis.slow_observation_s`), it holds instead of blaming the release; test replays this incident |
| Lesson from the load test | The first load tool kept its 128 connections open. A Service balances **connections**, not requests, so all traffic stayed on the 2 original pods (one throttled in 2,556 of 3,356 CPU periods) while the 6 new pods idled. Clients that reconnect spread over all pods: throughput 315 → 850 req/s |

## Load test (Locust) and the two incidents

Step 10 checks the claim that the platform tells **load problems** apart from **bad
releases**. Both incidents below have the same symptom, a slow `/recommend`, but different
causes, so the watcher must answer differently.

### Locust

`loadtest/locust/locustfile.py`: each simulated user behaves like someone on the page:
opens it, picks a user id, asks for recommendations 3-8 times with 0.5-1.5 s of thinking
in between, clicks some of them (`POST /feedback`), leaves, and comes back. About one request
per second per user. Every visit starts on a **new connection**: a Service balances
connections, not requests, so clients that hold one connection forever never reach the
pods the autoscaler adds (found the hard way, see the watcher section).

```bash
loadtest/locust/run.sh ui              # web UI on http://localhost:8089, choose users by hand
loadtest/locust/run.sh spike 1200      # headless: ramp 2 min, hold 7 min (HOLD_S), ramp down 1 min
                                       # HTML report + CSV in loadtest/locust/reports/<time>/
```

Locust runs in Docker (`locustio/locust:2.48.0`, pinned) on the host network, 4 worker
processes. Reports are not committed (`.gitignore`); copy the one you want into the report.

### Incident A: traffic spike (Locust, 1200 users)

| Time (IST) | Locust | Cluster | Watcher |
|---|---|---|---|
| 20:22 | 580 users, 385 req/s, p95 470 ms | autoscaler 2 → 6 | `HOLD`: load problem, the autoscaler is adding pods |
| 20:24 | 1200 users, 1071 req/s, p95 2.0 s | 6/6 pods at their CPU limit | **SCALE_UP** max 6 → 8 |
| 20:29 | 957 req/s, p95 1.5 s | 8/8 | **SCALE_UP** 8 → 10 (ceiling) |
| 20:34 | 1051 req/s, p95 1.3 s | 10/10 | **ALERT**: at the ceiling of 10 pods, needs a human |
| 20:35 | ramping down | | `OK` (SLOs met again even at 837 req/s) |
| 20:46 | | autoscaler back to 2 pods | **SCALE_RESTORE** after 10 calm minutes: max back to 6 |

701,605 requests, 71 failed (0.01%, connection refused/closed while pods came and went).
Scaling 6 → 10 pods cut p95 from 2.0 to 1.3 s, but throughput stayed near 1,000 req/s: the
laptop's 12 cores were also running Locust, Elasticsearch, Kibana and Jenkins. More pods on
the same machine cannot add capacity, which is exactly what the ceiling and the `ALERT` are for.

### Incident B: a latent bug that passes the canary gate (through Jenkins)

`app/faults.json` set to `{"extra_latency_ms": 400, "delay_seconds": 300}` and pushed
(build 10): every `/recommend` becomes 400 ms slower, but only once a pod is 5 minutes old.
The app's tests and the 2-minute canary check run before that, so the pipeline cannot see it.
That is the point: the gate is the first line of defence, the watcher the second.

| Time (IST) | What happened |
|---|---|
| 21:07:24 | Canary gate **PROMOTE**: p95 2.3 ms vs 2.3 ms, 0 errors (bug still asleep) |
| 21:07:55 | build-10 live on stable; Jenkins build 10 **green** |
| 21:12 | The stable pods turn 5 minutes old: `/recommend` p95 2.3 → **403 ms** |
| 21:13:34 | Watcher **ROLLBACK**: `/recommend: p95 403 ms now, 402 ms over 5 min (limit 300 ms). Bad release: build-10 live for 6 min, traffic normal (6.5 req/s vs usual 6.4). Rolling back to build-9` |
| 21:14 | p95 back to 3.2 ms, every request served by build-9 |
| 21:15:06 | `RECOVERED` |

Users saw slow recommendations for about 1.5 minutes; nobody touched anything. The
rollback, with its reason, is in `kubectl rollout history` (revision 21) and in Kibana.
Build 11 then switched the fault off again.

### Same symptom, different cause, different answer

| | A: traffic spike | B: latent bad release |
|---|---|---|
| Symptom | `/recommend` p95 far above 300 ms | `/recommend` p95 above 300 ms |
| Traffic | 150x usual | normal |
| Version age | old | 6 minutes |
| Errors | none | none |
| Watcher's answer | `HOLD` (autoscaler) → **SCALE_UP** ×2 → `ALERT` at the ceiling → `SCALE_RESTORE` | **ROLLBACK** in < 1 min, `RECOVERED` 90 s later |

## ChatOps bot

A web page at `http://$(minikube ip):30083/` for whoever is on call:

- **Left: chat.** Ask in plain English, for example "what happened at 21:13?" or "why was
  build-10 rolled back, and what did it change?". The answer comes from the platform's own
  data, with the times in IST.
- **Right: "What the platform did".** Every canary verdict and watcher action as it
  happens. Rollbacks, aborts, scale-ups, alerts and no-data events are explained by the LLM.
  Routine ones (promote, recovered, warn) show their reason as is. After a restart the last
  12 decisions of the day are shown again.
- **Top bar:** the live version, how long it has been live, pods, traffic and the watcher's
  latest verdict.

### How it answers

One LLM (Groq, `openai/gpt-oss-120b`) is given a short description of the platform and its
rules, plus five **read-only tools**. It picks the tools it needs (at most 4 rounds), then
answers from their results only.

| Tool | Reads | Used for |
|---|---|---|
| `current_status` | watcher `/status` | "is everything healthy?" |
| `recent_decisions` | `aiops-events` (last N minutes or around a time) | "what happened at 20:24?" |
| `metrics_timeline` | `recommender-logs-*` aggregations: req/s, 5xx share, p95, versions | "how was latency during the spike?" |
| `build_changes` | the build's commit (from the logs), then the GitHub commits API: message, files, short diff | "what did build-10 change?" |
| `watcher_policy` | watcher `/policy` | "what is the SLO for /recommend?" |

### Why it only explains

The bot cannot deploy, roll back or scale. Acting stays with the watcher, whose rules are
fixed, tested and repeatable. An LLM is good at turning numbers and a diff into a
sentence, but it is not reliable enough to take actions.

The bot is built so that a wrong or tricked answer cannot change the platform:

- No Kubernetes rights at all: no ServiceAccount token is mounted.
- Every tool only reads, and tool results go to the model as data.
- A commit message that tries to give the model instructions can at worst produce a wrong
  sentence on this page.

### What is sent to Groq

Only compact summaries:

- decision reasons and numbers;
- per-minute aggregates;
- the commit message, file names and up to 700 characters of the diff.

Never sent: raw log lines, user ids or the commit author. Each tool result is cut to about
1,000 tokens.

### Limits and failure

| Situation | What happens |
|---|---|
| Groq free tier: 8,000 tokens a minute per model | On HTTP 429 the client waits once if Groq asks for a short pause (≤ 8 s), then tries `openai/gpt-oss-20b`, which has its own limit |
| An event storm | At most 6 LLM explanations per 10 minutes (`FEED_LLM_BUDGET`); the rest show the plain reason |
| Groq down, or no key | Chat says the model is unavailable and points to Kibana and the watcher's `/status`; the timeline keeps working without explanations |
| Too many questions | 15 per minute, then HTTP 429 |

### The Groq key

1. Vault, `secret/recommender/groq`.
2. Ansible (`roles/platform/tasks/groq.yml`) reads it with the read-only deployer AppRole. Every task that touches it has `no_log`.
3. Ansible stores it in the Kubernetes Secret `chatops-groq`.
4. The pod reads it as the environment variable `GROQ_API_KEY`.

When the key in Vault changes, the next `platform.yml` run updates the Secret and restarts
the bot. The key is never in the repository, the image or a log.

| Piece | Where |
|---|---|
| Groq client (429 retry, fallback model, error text without account details) | `aiops/chatops/groq.py` |
| Tools, time windows in IST | `aiops/chatops/tools.py` |
| System prompt + tool loop | `aiops/chatops/agent.py` |
| Live timeline (explanations stored in `aiops-events` as `component: chatops`) | `aiops/chatops/feed.py` |
| HTTP: `/`, `POST /api/ask`, `/api/feed`, `/api/status`, `/health` (NodePort 30083) | `aiops/chatops/main.py` |
| The page (no build step; escapes everything, then allows bold, `code` and lists) | `aiops/chatops/static/index.html` |
| Tests (22, scripted fake LLM, no network) | `aiops/tests/test_chatops.py` |
| Deployment, Service | `k8s/platform/chatops.yaml` |

Verified on the cluster:

| Question or check | Result |
|---|---|
| "Is everything healthy right now?" | Live version, all SLOs met, traffic vs usual (`current_status`, 2.4 s) |
| "What happened at 21:13?" | The build-10 ROLLBACK with its reason (`recent_decisions`, 2.7 s) |
| "Why was build-10 rolled back, and what did that build change?" | p95 403 ms > 300 ms with normal traffic, rolled back to build-9 at 21:13:34. Then from GitHub: commit `83f10f2` set `extra_latency_ms` 0 → 400 and `delay_seconds` 0 → 300 in `app/faults.json` (`recent_decisions` + `build_changes`, 3.0 s) |
| "Why did the watcher scale up at 20:24 instead of rolling back?" | Traffic 84x usual, so a load problem; the surge check comes before the release check, so no rollback. Took 3 prompt fixes, below |
| LLM explanation of the build-10 rollback (timeline path, run in the pod) | Cause, numbers and the `faults.json` change, plus what to check next (2.6 s) |
| First live test hit the free-tier limit | HTTP 429 (8,000 tokens/min). The bot answered "model unavailable" instead of failing. Fixed with the retry, the fallback model and smaller tool results |
| `platform.yml` | Key from Vault into the Secret, bot tested + deployed, `/api/status` reached the watcher through its Service; no ServiceAccount token in the pod |

The 20:24 question needed three prompt fixes:

1. The model first claimed that only errors cause rollbacks. The prompt now lists the watcher's diagnosis order.
2. It then claimed there was no recent release. In fact build-8 was 4 minutes old, so the prompt now says the surge check wins even after a release.
3. It looked at the latest events instead of 20:24. The prompt now tells it to pass `around="HH:MM"` when a question names a time.

## Run book

Everything runs on one laptop. The sections above explain each part; this one is the
operator's page: where things are, how to bring the platform up, what to do day to day,
and what to check when something looks wrong.

### Addresses

| What | Address |
|---|---|
| Movie page (stable + canary pods) | `http://$(minikube ip):30080` |
| Canary gate (`POST /evaluate`, `/health`) | `http://$(minikube ip):30081` |
| Watcher (`/status`, `/history`, `/policy`) | `http://$(minikube ip):30082` |
| ChatOps bot | `http://$(minikube ip):30083` |
| Kibana (opens the *Recommender overview* dashboard) | `http://localhost:5601` |
| Elasticsearch | `http://localhost:9200` |
| Jenkins | `http://localhost:8080` |
| Vault UI | `http://127.0.0.1:8200/ui` |

### Start after a reboot

What comes back by itself: Jenkins (systemd), Elasticsearch, Logstash, Kibana and Vault
(Docker, `unless-stopped`). What does not: minikube is stopped, Vault is **sealed**, and the
ngrok address may have changed.

```bash
. ~/.venvs/spe/bin/activate && export LC_ALL=C.UTF-8
cd ansible
ansible-playbook -i inventory.ini setup.yml     # starts minikube, unseals Vault, checks ELK + Filebeat,
                                                # ends by sending a request and finding it in Elasticsearch
kubectl -n recommender get pods                 # stable x2, canary-gate, watcher, chatops, traffic-gen: Running
curl -s http://$(minikube ip):30082/status | python3 -m json.tool | head -20   # watcher verdict OK
ngrok http 8080                                 # in its own terminal; if the address changed, update the
                                                # GitHub webhook Payload URL (see CI/CD, step 6)
```

If any platform pod is missing or crash-looping, re-apply it:
`ansible-playbook -i inventory.ini platform.yml`.

### Everyday tasks

| Task | How |
|---|---|
| Release a change | Push to `main`. Jenkins tests, builds, runs the canary, asks the gate, and promotes or aborts. The verdict is archived as `canary-verdict.json` on the Jenkins run |
| Follow a release | Jenkins console; Kibana markers (flag = promoted, bug = aborted); the bot's right-hand feed |
| Put a known version back by hand | `ansible-playbook -i inventory.ini deploy.yml -e image_tag=build-N -e image_source=dockerhub -e deploy_track=stable` |
| Emergency rollback without Ansible | `kubectl -n recommender rollout undo deployment/recommender-stable` |
| Stop the watcher from acting (it still decides and records) | `kubectl -n recommender set env deployment/watcher WATCHER_DRY_RUN=true`; the next `platform.yml` run sets it back to `false` |
| Change a watcher rule or SLO | Edit `aiops/watcher/policy.yaml` and push; the Platform services stage validates and tests it before deploying |
| Change a secret (Docker Hub token, Groq key) | `ansible-playbook -i inventory.ini vault-secrets.yml`, then `platform.yml` for the Groq key |
| Load test | `loadtest/locust/run.sh spike 1200` (report in `loadtest/locust/reports/<time>/`) |
| Find out what happened | Ask the bot (e.g. "what happened at 20:24?"), or `curl -s http://$(minikube ip):30082/history?n=10` |
| Change the dashboard | Edit in Kibana, export, replace `infra/kibana/saved-objects.ndjson` (see *Logging: ELK + Kibana*) |

### When something looks wrong

| Symptom | Likely cause | Check / fix |
|---|---|---|
| Pipeline fails at *Deploy canary* with a Vault error | Vault restarted and is sealed | `setup.yml` (unseals it) |
| A push does not start a Jenkins run | ngrok stopped or its address changed | GitHub → Settings → Webhooks → *Recent deliveries* shows the failure; restart ngrok and update the Payload URL |
| Jenkins cannot reach the cluster (`kubectl` errors in the log) | minikube was recreated, so its certificates changed | `ansible-playbook -i inventory.ini jenkins-host.yml -K` |
| Kibana shows no new data, the gate says it has too few requests, or the watcher reports `NO_DATA` | The log path is broken somewhere | `docker ps` (ELK healthy?), `kubectl -n logging get pods`, `docker logs recommender-logstash`; `setup.yml` re-checks the whole path and stops at the broken step |
| Canary ABORT on a change that looks harmless | The gate saw a real difference (or a noisy window) | Read the reason in `canary-verdict.json` or the *AIOps decisions* table; ask the bot "why was build-N aborted?" |
| A rollback nobody expected | Watcher decision | `kubectl -n recommender rollout history deployment/recommender-stable` (reason on the revision), watcher `/history`, or ask the bot |
| The bot's chat returns an error and its feed shows only one-line template reasons | No Groq key, Groq unreachable, or its rate limit reached | `vault-secrets.yml`, then `platform.yml`; `kubectl -n recommender logs deploy/chatops` |
| Everything is slow, pods restart | The laptop is short of memory (minikube 3.8 GB + ELK ~3.3 GB + Jenkins ~1 GB) | `docker stats`, `free -h`; close browsers and other apps. The watcher holds rollbacks while it cannot observe the platform, so a stall should not cause one |

### Shut down

```bash
minikube stop
docker stop recommender-kibana recommender-logstash recommender-elasticsearch vault
```

Stopped containers stay stopped after a reboot; `setup.yml` starts them again.

## Repository layout

| Path | What lives there |
|---|---|
| `app/` | Recommender service, model, web page, tests |
| `aiops/` | Canary gate, watcher (with `policy.yaml`), ChatOps bot (`chatops/`, with its page), shared helpers |
| `k8s/` | Kubernetes manifests (app); `k8s/platform/`: canary gate, watcher (+ its RBAC), ChatOps bot, traffic generator |
| `ansible/` | Playbooks and roles (setup + deployment) |
| `infra/` | ELK stack (Compose + Logstash pipeline), index template, Filebeat manifests, Kibana dashboard |
| `loadtest/` | `traffic_gen/` (always-on background users); `locust/` (load test, `run.sh`) |
| `Jenkinsfile` | CI/CD pipeline |

## Progress

- [x] Step 1: Repo and architecture
- [x] Step 2: Recommender app
- [x] Step 3: Tests, Docker, Compose
- [x] Step 4: Kubernetes manifests
- [x] Step 5: Ansible roles + Vault
- [x] Step 6: Jenkins pipeline + webhook
- [x] Step 7: ELK + Kibana
- [x] Step 8: Canary gate
- [x] Step 9: Watcher (rollback vs scale)
- [x] Step 10: Load test vs bad deploy
- [x] Step 11: ChatOps bot
- [x] Step 12: AIOps timeline on the dashboard, run book
