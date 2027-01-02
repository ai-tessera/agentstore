"""AgentStore Pydantic data models

References Mem0 MemoryItem design, extends to support AgentStore session management,
artifact management, and bidirectional refs traceability.
"""

from datetime import UTC, datetime

from pydantic import BaseModel, Field

# ==============================================================================
# Session models
# ==============================================================================


class SessionMessage(BaseModel):
    """A single session message"""

    role: str = Field(description="Message role: user / assistant / system / tool")
    content: str = Field(description="Message content")
    timestamp: float = Field(
        default_factory=lambda: datetime.now(UTC).timestamp(),
        description="Unix timestamp",
    )
    tool_calls: list[dict] | None = Field(None, description="Tool call records")
    metadata: dict | None = Field(None, description="Additional metadata")


class Session(BaseModel):
    """A complete session"""

    session_id: str = Field(description="Session unique identifier")
    user_id: str = Field(description="User ID")
    messages: list[SessionMessage] = Field(default_factory=list, description="Message list")
    title: str | None = Field(None, description="Session title")
    created_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())
    updated_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())
    metadata: dict | None = None


# ==============================================================================
# Memory models (referencing Mem0 MemoryItem, extended refs)
# ==============================================================================


class MemoryItem(BaseModel):
    """A single extracted memory"""

    id: str = Field(description="Memory unique identifier")
    memory: str = Field(description="Refined memory content")
    user_id: str = Field(description="User ID")
    session_id: str | None = Field(None, description="Source session ID")
    score: float | None = Field(None, description="Search similarity score")
    metadata: dict | None = Field(None, description="Additional metadata")
    refs: list[str] = Field(
        default_factory=list,
        description="S3 path list pointing to original sessions/artifacts for bidirectional traceability",
    )
    created_at: str | None = None
    updated_at: str | None = None


class SearchResult(BaseModel):
    """Memory search result"""

    results: list[MemoryItem] = Field(default_factory=list)
    total: int = 0


# ==============================================================================
# Artifact models
# ==============================================================================


class Artifact(BaseModel):
    """Agent-produced artifact (code/docs/images etc.)"""

    artifact_id: str = Field(description="Artifact unique identifier")
    session_id: str = Field(description="Source session ID")
    user_id: str = Field(description="User ID")
    type: str = Field(description="Artifact type: code / document / image / binary / text")
    content: str | None = Field(None, description="Text content (small artifacts stored directly)")
    s3_path: str | None = Field(None, description="S3 storage path (large artifacts stored in object storage)")
    size_bytes: int | None = None
    filename: str | None = Field(None, description="Original file name")
    description: str | None = None
    tags: list[str] = Field(default_factory=list, description="Artifact tags")
    created_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())
    updated_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())


# ==============================================================================
# Core global memory model
# ==============================================================================


class CoreMemory(BaseModel):
    """User global core memory (cross-session persistent user profile)"""

    user_id: str = Field(description="User ID")
    persona: str | None = Field(None, description="User persona summary")
    preferences: dict = Field(default_factory=dict, description="User preferences")
    summary: str | None = Field(None, description="Long-term memory summary")
    updated_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())


# ==============================================================================
# API request/response models
# ==============================================================================


class AddMessagesRequest(BaseModel):
    """Write session messages and refine memories"""

    messages: list[dict] = Field(description="Conversation message list")
    user_id: str = Field(description="User ID")
    session_id: str | None = Field(None, description="Session ID")
    infer: bool = Field(True, description="Whether to invoke LLM to refine memories")
    app_id: str | None = Field(None, description="App/project ID (for Mem0 project dimension filtering)")
    directory: str | None = Field(
        None,
        description="Working directory; server resolves app_id (git remote/root) when app_id absent, "
        "falling back to the session's stored directory",
    )
    agent_id: str | None = Field(None, description="Agent ID")
    run_id: str | None = Field(None, description="Run ID")
    tags: list[str] | None = Field(
        None, description="Manually specified tags (merged with auto-tagging, manual takes priority)"
    )
    metadata: dict | None = Field(
        None,
        description="Additional metadata (passed through mem0 SDK). mem0 SDK has no top-level session_id param; "
        "session_id/type/source/confidence/files/branch etc. are all passed in this field",
    )
    timestamp: int | None = Field(
        None,
        description="Message recording time (epoch seconds). Used as observation date anchor during inference, "
        "anchoring relative times like yesterday/last week to this date instead of system current date "
        "(required for replaying historical sessions / benchmark scenarios)",
    )


class SearchRequest(BaseModel):
    """Search memories

    Mem0 v3 compatible: user_id can be in top-level or in filters, at least one required.
    """

    query: str = Field(description="Search query")
    user_id: str | None = Field(None, description="User ID (can also be specified in filters)")
    top_k: int = Field(10, description="Number of results to return")
    filters: dict | None = None
    search_mode: str | None = Field(
        None, description="Search mode: None=hybrid vector, 'keyword'=pure BM25 bag-of-words"
    )
    app_id: str | None = Field(
        None, description="Project scope (owner-repo); explicit value wins over directory resolution"
    )
    directory: str | None = Field(
        None, description="Working directory; server resolves app_id from git remote/root when app_id absent"
    )


class SaveArtifactRequest(BaseModel):
    """Save artifact (text via content, binary via content_base64, one of the two required)"""

    content: str | None = Field(None, description="Artifact text content")
    content_base64: str | None = Field(None, description="Base64-encoded binary content")
    type: str = Field("text", description="Artifact type")
    session_id: str = Field(description="Session ID")
    user_id: str = Field(description="User ID")
    filename: str | None = Field(None, description="Original file name")
    description: str | None = None
    tags: list[str] = Field(default_factory=list, description="Artifact tags")


class UpdateArtifactRequest(BaseModel):
    """Partially update artifact metadata (only supplied fields are changed)"""

    filename: str | None = Field(None, description="Original file name")
    description: str | None = None
    tags: list[str] | None = Field(None, description="Artifact tags (null clears tags)")


class ImportKnowledgeRequest(BaseModel):
    """Import knowledge document (RAG memory)

    Text (md/txt) via content, binary (pdf) via content_base64, one of the two required.
    Default verbatim chunking to storage (infer=False, zero LLM dependency);
    infer=True does per-chunk LLM refinement. Idempotent: skips already-imported chunks by source+chunk hash.
    """

    source: str = Field(description="Document relative path name (e.g. guide.md or ops/manual.pdf)")
    user_id: str = Field(description="User ID")
    content: str | None = Field(None, description="Document text content (md/txt)")
    content_base64: str | None = Field(None, description="Raw file base64 (pdf)")
    infer: bool = Field(False, description="Whether to LLM-refine (default False for verbatim chunking)")
    tags: list[str] = Field(default_factory=list, description="Knowledge tags (written to each chunk's metadata)")
    dry_run: bool = Field(False, description="Only return import plan, do not actually write")
