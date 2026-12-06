"""AgentStore CLI"""

import importlib.metadata

try:
    __version__ = importlib.metadata.version("agentstore")
except importlib.metadata.PackageNotFoundError:  # dev tree without installed dist-info
    __version__ = "dev"
