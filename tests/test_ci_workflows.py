"""What GitHub needs of the workflows, and no run of theirs would show."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
# The checks that `main` requires, as its branch protection names them.
REQUIRED = {"unit (fast, no toolchain)", "render smoke (ffmpeg)", "studio smoke (playwright)"}


def test_the_required_jobs_exist():
    """A pull request waits forever for a required check whose job was renamed."""
    jobs = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]
    assert {job["name"] for job in jobs.values()} == REQUIRED
