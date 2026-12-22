# The local side of what CI runs. `make test` runs the unit tests your changes affect; CI runs every test.
.PHONY: sync fmt lint types test cov land

# The environment CI's unit job uses.
sync:
	uv sync --frozen --python 3.12 --extra dev --extra framing --extra igscrape --extra studio --extra youtube

# Format, then apply ruff's safe fixes.
fmt:
	uv run ruff format . && uv run ruff check --fix .

# Every pre-commit hook, on every file.
lint:
	uv run pre-commit run --all-files

# A new type error fails. -p: a pyrightconfig.json above the repo would otherwise take over.
types:
	uv run basedpyright -p .

# The unit tests your changes affect. -m alone would switch testmon's selection off; forceselect keeps both.
test:
	uv run pytest --testmon --testmon-forceselect -q -n 0 -m "not integration and not slow and not smoke"

# Coverage of the lines this branch changed, from the coverage.xml of a `pytest --cov=fanops --cov-report=xml` run.
cov:
	uv run diff-cover coverage.xml --compare-branch=origin/main

# Merge this branch's PR once its required checks pass.
land:
	gh pr merge --auto --squash --match-head-commit "$$(git rev-parse HEAD)"
