import os
from collections.abc import Mapping

import pytest


def require_e2e(env: Mapping[str, str] = os.environ) -> bool:
    return env.get("FANOPS_REQUIRE_E2E") == "1"


def skip_or_fail(reason: str, env: Mapping[str, str] = os.environ) -> None:
    if require_e2e(env):
        pytest.fail(f"FANOPS_REQUIRE_E2E=1 but the real-tooling E2E could not run: {reason}")
    pytest.skip(reason)


def integration_skip_failure_longrepr(when: str, reason: str) -> str:
    return f"FANOPS_REQUIRE_E2E=1 but integration test skipped ({when}): {reason}"


def skip_reason_from_report(rep) -> str:
    lr = rep.longrepr
    if isinstance(lr, tuple) and len(lr) >= 3:
        return str(lr[2])
    if lr is not None:
        return str(lr)
    return "(no reason)"
