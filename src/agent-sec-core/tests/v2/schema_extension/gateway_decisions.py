"""Exercise each generated plan through the decision engine loaded by the Gateway addon."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import asc_gateway_policy as gateway


def check_routes(directory: Path) -> None:
    for mode in ("scope", "binding"):
        for split in ("true", "false"):
            name = f"{mode}-{split}.json"
            plan = gateway.parse_plan(json.loads((directory / name).read_text()))
            fake, real = "synthetic-fake-token", "synthetic-real-token"
            entry = gateway.Entry(fake, "github", frozenset([plan.scope_id]), real)
            snapshot = gateway.Snapshot(1, {443: plan}, {fake: entry}, {}, {}, (real,))
            request = gateway.RequestFacts(
                443,
                True,
                "api.github.com",
                "api.github.com",
                None,
                "GET",
                "/v1/report",
                (("authorization", f"Bearer {fake}"),),
            )
            decision = gateway.decide_request(snapshot, request)
            assert (
                decision.action == "inject"
                and decision.header_value == f"Bearer {real}"
            ), (name, decision)
            for different in (
                replace(request, method="OPTIONS"),
                replace(request, method="POST"),
                replace(request, path="/v2/report"),
                replace(request, sni="other.example", authority="other.example"),
                replace(request, tls=False),
            ):
                assert gateway.decide_request(snapshot, different).action == "reject", (
                    name,
                    different,
                )
            print(
                f"{name}: matching request injected; five out-of-scope requests rejected"
            )


if __name__ == "__main__":
    check_routes(Path(sys.argv[1]))
