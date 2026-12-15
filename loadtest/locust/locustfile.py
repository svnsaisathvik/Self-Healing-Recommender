"""Locust load test for the recommender (Step 10).

Each simulated user behaves like someone on the web page: opens the page,
picks a user id from /users, asks for recommendations a few times and clicks
some of them (POST /feedback), then leaves and comes back later.

Every visit starts on a new connection (`Connection: close` on the page
load). This matters: a Kubernetes Service balances *connections*, not
requests, so clients that keep one connection forever stay on the pods that
existed when they connected and never reach pods the autoscaler adds later.

Load shape of headless runs, from environment variables:
    PEAK_USERS   simulated users at the peak            (default 400)
    RAMP_S       seconds to ramp from 0 to the peak     (default 120)
    HOLD_S       seconds at the peak                    (default 420)
    DOWN_S       seconds to ramp back to 0              (default 60)
Each user sends about one request per second, so 400 users ~ 400 req/s.
With the web UI (run.sh ui) the shape is off and you choose users by hand.
"""
from __future__ import annotations

import os
import random

from locust import FastHttpUser, LoadTestShape, between, events, task

USERS_FALLBACK = list(range(1, 611))       # MovieLens small has users 1..610
USER_IDS: list[int] = []


@events.test_start.add_listener
def _reset(environment, **_):
    USER_IDS.clear()


class Visitor(FastHttpUser):
    wait_time = between(0.5, 1.5)          # think time between actions
    connection_timeout = 10
    network_timeout = 10

    def user_ids(self) -> list[int]:
        if not USER_IDS:
            with self.client.get("/users?n=200", name="/users", catch_response=True) as r:
                try:
                    USER_IDS.extend(u["user_id"] for u in r.json()["users"])
                    r.success()
                except Exception as exc:     # page still works without it
                    r.failure(f"bad /users answer: {exc}")
        return USER_IDS or USERS_FALLBACK

    @task
    def visit(self):
        # New visit = new connection, so load spreads over every ready pod.
        self.client.get("/", name="/ (page)", headers={"Connection": "close"})
        user = random.choice(self.user_ids())
        for _ in range(random.randint(3, 8)):
            self.wait()
            with self.client.get(f"/recommend?user_id={user}&n=12", name="/recommend",
                                 catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"HTTP {r.status_code}")
                    continue
                movies = [m["movie_id"] for m in r.json().get("recommendations", [])]
            if movies and random.random() < 0.4:
                self.wait()
                self.client.post("/feedback", name="/feedback",
                                 json={"user_id": user, "movie_id": random.choice(movies), "action": "click"})


class RampHoldDown(LoadTestShape):
    """0 -> PEAK_USERS over RAMP_S, hold HOLD_S, back to 0 over DOWN_S, stop."""
    use_common_options = False

    peak = int(os.getenv("PEAK_USERS", "400"))
    ramp = int(os.getenv("RAMP_S", "120"))
    hold = int(os.getenv("HOLD_S", "420"))
    down = int(os.getenv("DOWN_S", "60"))

    def tick(self):
        t = self.get_run_time()
        rate = max(self.peak / max(self.ramp, 1), 1)
        if t < self.ramp:
            return max(int(self.peak * t / self.ramp), 1), rate
        if t < self.ramp + self.hold:
            return self.peak, rate
        if t < self.ramp + self.hold + self.down:
            left = 1 - (t - self.ramp - self.hold) / self.down
            return max(int(self.peak * left), 1), rate
        return None


# The UI run chooses its own users; the shape class only drives headless runs.
if os.getenv("LOCUST_SHAPE", "on") == "off":
    del RampHoldDown
