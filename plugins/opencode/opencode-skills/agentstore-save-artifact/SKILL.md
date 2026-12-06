---
description: Archive a local file as an AgentStore artifact (cloud hosting for reports/PPT/PDF/images and other deliverables)
---

# agentstore-save-artifact: archive a file as an artifact

Use this skill when the user asks to **save/archive a file as an artifact** (e.g. "save this PPT as an artifact", "archive this report", "save this artifact").

## When to use

- The user explicitly asks to archive a file into AgentStore / the cloud artifact store
- The agent has produced an **out-of-project** deliverable worth keeping long-term (reports, PPT, PDF, exported docs, images)
- In-project code does **not** need archiving (git is the source of truth; only change events are recorded)

## How to use

Call the `save_artifact` tool with the file path:

```
save_artifact({
  "path": "/tmp/report-week.md",           // required: file path
  "type": "md",                            // optional: defaults to the extension
  "description": "Weekly report",          // optional: description
  "session_id": "<current session>"        // optional: defaults to current session
})
```

- **Text files** (md/txt/json/py etc.) upload content directly
- **Binary files** (pptx/pdf/png/docx etc.) are base64-encoded automatically, no special handling needed

## Returns

- `artifact_id` (art-xxxxxxxx) and the S3 path
- The user can then list with `agentstore art list` and download/restore with `agentstore art get <id> -o <file>`

## Notes

- The file must actually exist (confirm it has been generated/flushed to disk first)
- Archiving saves a copy; it does not delete the local file
- After archiving, optionally record a short fact with `add_memory` (e.g. "archived weekly report PPT as artifact art-xxx") for future retrieval
