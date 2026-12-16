#!/usr/bin/env python3
"""Live integration test for A2A agent calls.

Tests:
  - code-review-agent at https://agent.meyers.life (always attempted)

Exit codes:
  0  All reachable agents/tools passed
  1  At least one reachable check failed

Usage:
    python scripts/test_a2a_live.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

REVIEW_AGENT_URL = "https://agent.meyers.life"
TIMEOUT = 15


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fetch(url: str, *, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read())


def _result(label: str, passed: bool, detail: str = "") -> dict:
    status = "PASS" if passed else "FAIL"
    line = f"[{status}] {label}"
    if detail:
        line += f" — {detail}"
    print(line)
    return {"label": label, "passed": passed, "detail": detail}


# ---------------------------------------------------------------------------
# Test suites
# ---------------------------------------------------------------------------


def test_review_agent(agent_url: str) -> list[dict]:
    results: list[dict] = []
    print(f"\n=== code-review-agent @ {agent_url} ===")

    # 1. Fetch agent card
    try:
        card = _fetch(f"{agent_url}/.well-known/agent.json")
        results.append(_result("agent card fetched", True, f"name={card.get('name', '?')!r}"))
    except urllib.error.HTTPError as exc:
        results.append(_result("agent card fetched", False, f"HTTP {exc.code}"))
        return results
    except OSError as exc:
        results.append(_result("agent card fetched", False, str(exc)))
        return results

    # 2. Verify card structure
    has_skills = bool(card.get("skills"))
    results.append(
        _result(
            "agent card has skills", has_skills, str([s.get("id") for s in card.get("skills", [])])
        )
    )

    # 3. Check for review_pr / pr-review skill
    skill_ids = [s.get("id", "") for s in card.get("skills", [])]
    has_review = any("review" in sid for sid in skill_ids)
    results.append(_result("review skill present", has_review, f"skills={skill_ids}"))

    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    all_results = test_review_agent(REVIEW_AGENT_URL)
    passed = sum(1 for r in all_results if r["passed"])
    failed = sum(1 for r in all_results if not r["passed"])

    print(f"\n{'=' * 50}")
    print(f"Results: {passed} passed, {failed} failed")

    if failed:
        print("\nFailed checks:")
        for r in all_results:
            if not r["passed"]:
                print(f"  - {r['label']}: {r.get('detail', '')}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
