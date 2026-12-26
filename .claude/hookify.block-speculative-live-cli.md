---
tool: Bash
command: (?:^|[\n;&|(])\s*(?:(?:\w+=\S+|command|exec|time|nice|sudo|env|stdbuf|nohup|watch|xargs|then|do|else|python[0-9.]*\s+-m|(?:poetry|uv|pipx|pdm|hatch|rye)\s+run|(?:ba|z|k)?sh\s+-c)\s+)*['"]?(?:\S*/)?fanops\s+(?:run|reconcile|resolve|repost|retag-live|bulk-send-to-review|retire-source|restore|daemon\s+(?:install|ensure|stop))\b(?![^;&|]*\s-(?:h\b|-help\b))
---
This command sends posts, asks a provider or changes the live ledger. Prove a change with a test. When the operator wants
the command itself, give it to them to run.
