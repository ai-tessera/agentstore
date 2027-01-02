"""AgentStore vector store providers"""

# Vector store submodules import mem0, which reads MEM0_DIR/MEM0_TELEMETRY at import time.
from ..mem0_env import configure_mem0_environment

configure_mem0_environment()
