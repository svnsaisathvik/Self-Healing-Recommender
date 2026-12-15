#!/usr/bin/env bash
# Locust load test against the recommender in minikube (Step 10).
#
#   loadtest/locust/run.sh ui              web UI on http://localhost:8089, you pick the users
#   loadtest/locust/run.sh spike [USERS]   headless: ramp to USERS (default 400), hold, ramp down;
#                                          HTML report + CSV in loadtest/locust/reports/<time>/
#
# Optional env: TARGET (default http://<minikube ip>:30080), RAMP_S, HOLD_S, DOWN_S, PROCESSES.
# Locust runs in Docker (pinned image), on the host network so it reaches the NodePort.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=locustio/locust:2.48.0
TARGET=${TARGET:-http://$(minikube ip):30080}
PROCESSES=${PROCESSES:-4}          # one Locust worker per core: Python is single-threaded
mode=${1:-}

case "$mode" in
  ui)
    echo "Locust UI: http://localhost:8089  (target $TARGET)"
    exec docker run --rm -it --network host -v "$PWD:/mnt/locust:ro" -e LOCUST_SHAPE=off \
      "$IMAGE" -f /mnt/locust/locustfile.py -H "$TARGET" \
      --web-host 127.0.0.1 --processes "$PROCESSES"
    ;;
  spike)
    out="reports/$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$out"
    echo "Spike: ${2:-400} users against $TARGET; report in loadtest/locust/$out/"
    exec docker run --rm --network host -v "$PWD:/mnt/locust:ro" -v "$PWD/$out:/out" \
      -e PEAK_USERS="${2:-400}" -e RAMP_S="${RAMP_S:-120}" -e HOLD_S="${HOLD_S:-420}" -e DOWN_S="${DOWN_S:-60}" \
      "$IMAGE" -f /mnt/locust/locustfile.py -H "$TARGET" --headless --processes "$PROCESSES" \
      --html /out/report.html --csv /out/stats --print-stats --only-summary
    ;;
  *)
    sed -n '2,10p' "$0"; exit 1 ;;
esac
