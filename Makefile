# The local side of what CI runs. `make test` runs the unit tests your changes affect; CI runs every test.
.PHONY: sync fmt lint types test land

# The environment CI's unit job uses.
sync:
	uv sync --frozen --python 3.12 --extra dev --extra framing --extra studio --extra youtube

# Format, then apply ruff's safe fixes.
fmt:
	uv run ruff format . && uv run ruff check --fix .

# Every pre-commit hook, on every file.
lint:
	uv run pre-commit run --all-files

# basedpyright, strict, over src. -p: a pyrightconfig.json above the repo would otherwise take over.
types:
	uv run basedpyright -p .

# The unit tests your changes affect. -m alone would switch testmon's selection off; forceselect keeps both.
test:
	uv run pytest --testmon --testmon-forceselect -q -n 0 -m "not integration and not smoke"

# Merge this branch's PR once its required checks pass.
land:
	gh pr merge --auto --squash --match-head-commit "$$(git rev-parse HEAD)"
