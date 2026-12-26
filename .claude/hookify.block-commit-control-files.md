---
tool: Bash
command: (?:^|[\n;&|(])\s*(?:(?:\w+=\S+|command|exec|time|nice|sudo|env|stdbuf|nohup|watch|xargs|then|do|else|python[0-9.]*\s+-m|(?:poetry|uv|pipx|pdm|hatch|rye)\s+run|(?:ba|z|k)?sh\s+-c)\s+)*['"]?(?:\S*/)?git\s+(?:-{1,2}\S+(?:[=\s]+\S+)?\s+)*(?:add|commit)\b(?:[^'"|&;]*(?:'(?![^'\s]*\b00_control/(?:accounts|personas)\.(?:json|lock)')[^']*'|"(?![^"\s]*\b00_control/(?:accounts|personas)\.(?:json|lock)")[^"]*"))*[^'"|&;]*['"]?[^'"\s|&;]*\b00_control/(?:accounts|personas)\.(?:json|lock)
---
accounts.json and personas.json hold the live accounts and personas. They belong to the data folder and never into git.
If one is tracked, `git rm --cached` takes it out again.
