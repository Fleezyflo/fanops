import pytest

from tests._require_e2e import require_e2e, skip_or_fail

_STRICT = {"FANOPS_REQUIRE_E2E": "1"}


def test_a_missing_tool_skips_a_test_unless_the_tools_are_required():
    assert (require_e2e({}), require_e2e(_STRICT)) == (False, True)
    with pytest.raises(pytest.skip.Exception, match="no ffmpeg"):
        skip_or_fail("no ffmpeg", {})
    with pytest.raises(pytest.fail.Exception, match="could not run: no ffmpeg"):
        skip_or_fail("no ffmpeg", _STRICT)
