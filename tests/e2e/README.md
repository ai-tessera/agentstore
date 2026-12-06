# Phase 3 End-to-End Tests

## About this directory

This directory holds AgentStore end-to-end test configuration files. It does **not** affect:

- The global OpenCode config (`~/.config/opencode/opencode.json`)
- The project-root OpenCode config (`/work/agentstore/opencode.json` does not exist)

## opencode.json

AgentStore MCP test configuration. Only takes effect when explicitly specified:

```bash
# Option 1: point to the config file via env var
OPENCODE_CONFIG=/work/agentstore/tests/e2e/opencode.json opencode

# Option 2: inline the config via env var
OPENCODE_CONFIG_CONTENT='{"mcp":{"agentstore":{"type":"remote","url":"http://127.0.0.1:8080/mcp","enabled":true}}}' opencode
```

## Prerequisites

1. Start the AgentStore service:

```bash
source /work/agentstore/exports
source /work/agentstore/.venv/bin/activate
python api_server.py
```

2. Confirm the MCP endpoint is available:

```bash
curl -X POST http://127.0.0.1:8080/mcp/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}'
```
