---
tool: Edit|Write|MultiEdit
file_path: ^(?!(?:/private)?/(?:tmp|var/folders)/)(?!.*(?:^|/)tests?/fixtures?/)(?:.*/)?(?:ledger\.json|00_control/(?:[^/]+/)*(?:cutover|hashtags|hashtag_budget|learn_doctor|tuning|tag_catalogue|clip_tag_relevance|tag_activity|personas|accounts)\.json)$
content: \A\s*(\{\s*\}|\[\s*\]|\{\s*(?:"\w+"\s*:\s*(?:\[\s*\]|\{\s*\}|null)\s*,?\s*)+\})\s*\Z
---
This would replace what FanOps has collected with an empty file. Change what stands in it, through the code that owns it.
