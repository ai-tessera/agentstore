// Must run before the mem0ai module evaluates: mem0ai reads MEM0_TELEMETRY at module top level.
// This plugin uses a self-hosted AgentStore backend, so mem0 telemetry is pure egress traffic;
// worse, after a ping failure inside the service restart window, the SDK also awaits one
// init_error telemetry report. When egress is blocked this stalls the initialized promise
// chain, hanging every mem0 API call and thereby opencode serve's request handling (F14).
process.env.MEM0_TELEMETRY = "false";
export {};
