---
tool: Bash
command: git\s+(?:-{1,2}\S+(?:[=\s]+\S+)?\s+)*(?:reset\s+--hard\b|clean\s+(?:\S+\s+)*(?:--force|-\w*f))
---
`git reset --hard` and `git clean -f` throw away work that is nowhere else: uncommitted edits, and files that git does not
track. Commit first, or take over main with `git merge origin/main`.
