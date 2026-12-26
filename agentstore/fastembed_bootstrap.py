"""fastembed bootstrap: stable cache location + ModelScope fallback download.

fastembed 0.9.x only knows HuggingFace Hub and defaults its cache to
``$TMPDIR/fastembed_cache`` - volatile and often a small root/tmpfs, where a
~2.3 GB model has no business living. This module runs right before mem0
initializes the fastembed embedder and does two things:

1. Points ``FASTEMBED_CACHE_PATH`` at a persistent home location, unless the
   user already set it (shell env or the ``env:`` section of config.yaml).
2. When the model is not cached yet and the hub (huggingface.co, or the
   ``HF_ENDPOINT`` host when set) is unreachable, downloads the same model
   repo from ModelScope and materializes the HF-hub cache layout, so
   fastembed's ``local_files_only`` cache check picks it up with zero hub
   traffic. ModelScope hosts the identical ``Qdrant/*-onnx`` repos and is
   reachable where huggingface.co is not.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import urllib.parse
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_DIR = ".cache/agentstore-fastembed"
_HF_HOST = "huggingface.co"
_PROBE_TIMEOUT_SECONDS = 4.0
# Revision directory name used for the materialized ModelScope snapshot.
_MS_REVISION = "modelscope"
# ModelScope repo id when it differs from the HF repo id (currently identical).
_MODELSCOPE_REPO_IDS: dict[str, str] = {}

# Files every fastembed text model needs on top of the ONNX weights -
# the tokenizer is loaded from the same snapshot directory.
_ALWAYS_REQUIRED = ("tokenizer.json",)


def ensure_fastembed_model(embedder_config: dict) -> None:
    """Make sure the configured fastembed model can load without huggingface.co.

    Idempotent and side-effect-free when the model is already cached or the
    hub is reachable. Raises RuntimeError with an actionable message only when
    the fallback itself cannot produce a complete snapshot.
    """
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(Path.home() / _DEFAULT_CACHE_DIR))
    cache_dir = os.environ["FASTEMBED_CACHE_PATH"]

    desc = _model_description(embedder_config.get("model"))
    if desc is None:
        return  # unknown/custom model - fastembed's own error path explains it better
    hf_repo, model_files = desc
    required = [*model_files, *_ALWAYS_REQUIRED]

    if _cache_complete(cache_dir, hf_repo, required):
        return
    if _hub_reachable():
        return  # normal hub path; fastembed downloads on first use
    _modelscope_fallback(cache_dir, hf_repo, required)


def _model_description(model_name: str | None) -> tuple[str, list[str]] | None:
    """Resolve a fastembed model name to (hf_repo_id, [onnx files]) via the registry."""
    if not model_name:
        return None
    try:
        from fastembed import TextEmbedding

        for entry in TextEmbedding.list_supported_models():
            if entry.get("model") != model_name:
                continue
            hf_repo = (entry.get("sources") or {}).get("hf")
            if not hf_repo:
                return None
            files = [entry["model_file"], *entry.get("additional_files", [])]
            return hf_repo, files
    except Exception:  # fastembed import/registry problems are not ours to mask
        logger.debug("fastembed model registry lookup failed for %r", model_name, exc_info=True)
    return None


def _repo_dir(cache_dir: str, repo_id: str) -> Path:
    return Path(cache_dir) / f"models--{repo_id.replace('/', '--')}"


def _single_snapshot(cache_dir: str, repo_id: str) -> Path | None:
    snapshots = _repo_dir(cache_dir, repo_id) / "snapshots"
    try:
        revisions = [p for p in snapshots.iterdir() if p.is_dir()]
    except OSError:
        return None
    return revisions[0] if len(revisions) == 1 else None


def _cache_snapshot(cache_dir: str, repo_id: str, required: list[str]) -> Path | None:
    """Return a complete snapshot, preferring refs/main then any valid revision."""
    repo = _repo_dir(cache_dir, repo_id)
    ref = repo / "refs" / "main"
    try:
        target = ref.read_text(encoding="utf-8") if ref.exists() else ""
    except OSError:
        target = ""
    candidates = []
    if target:
        candidates.append(repo / "snapshots" / target)
    try:
        candidates.extend(p for p in (repo / "snapshots").iterdir() if p.is_dir())
    except OSError:
        pass
    for snapshot in candidates:
        if all((snapshot / name).exists() for name in required):
            return snapshot
    return None


def _cache_complete(cache_dir: str, repo_id: str, required: list[str]) -> bool:
    return _cache_snapshot(cache_dir, repo_id, required) is not None


def _hub_reachable() -> bool:
    endpoint = os.environ.get("HF_ENDPOINT", "").strip()
    host = urllib.parse.urlparse(endpoint).hostname if endpoint else _HF_HOST
    if not host:
        host = _HF_HOST
    try:
        with socket.create_connection((host, 443), timeout=_PROBE_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


def default_cache_dir() -> str:
    """Persistent default location for fastembed model weights."""
    return str(Path.home() / _DEFAULT_CACHE_DIR)


def model_cache_status(model_name: str | None, cache_dir: str | None = None) -> dict:
    """Report whether a fastembed model snapshot is complete in ``cache_dir``."""
    cache = cache_dir or os.environ.get("FASTEMBED_CACHE_PATH") or default_cache_dir()
    desc = _model_description(model_name)
    if desc is None:
        return {
            "model": model_name,
            "cache_dir": cache,
            "hf_repo": None,
            "required": [],
            "snapshot": None,
            "complete": False,
            "known": False,
        }
    hf_repo, model_files = desc
    required = [*model_files, *_ALWAYS_REQUIRED]
    snapshot = _cache_snapshot(cache, hf_repo, required)
    complete = snapshot is not None
    return {
        "model": model_name,
        "cache_dir": cache,
        "hf_repo": hf_repo,
        "required": required,
        "snapshot": str(snapshot) if snapshot else None,
        "complete": complete,
        "known": True,
    }


def _download_hf(cache_dir: str, repo_id: str) -> str:
    """Download all files for ``repo_id`` into a standard HF cache layout."""
    from huggingface_hub import snapshot_download

    return snapshot_download(repo_id=repo_id, cache_dir=cache_dir)


def prefetch_model(
    model_name: str | None,
    cache_dir: str | None = None,
    *,
    source: str = "auto",
    endpoint: str | None = None,
    offline: bool = False,
) -> dict:
    """Ensure a fastembed model is present locally, downloading when allowed.

    ``source`` is ``auto`` (HF then ModelScope), ``hf``, or ``modelscope``.
    ``offline`` performs a cache check only and never touches the network.
    Returns a status dict; raises RuntimeError/ValueError on actionable failures.
    """
    if source not in {"auto", "hf", "modelscope"}:
        raise ValueError(f"unsupported source {source!r}; expected auto|hf|modelscope")
    cache = cache_dir or os.environ.get("FASTEMBED_CACHE_PATH") or default_cache_dir()
    os.environ["FASTEMBED_CACHE_PATH"] = cache
    if endpoint:
        os.environ["HF_ENDPOINT"] = endpoint

    status = model_cache_status(model_name, cache)
    if not status["known"]:
        try:
            import fastembed  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "fastembed is not installed in this runtime; use the portable package or install agentstore[fastembed]"
            ) from exc
        raise ValueError(f"Unknown fastembed model {model_name!r}; set embedder.config.model to a supported model")
    if status["complete"]:
        return {**status, "status": "cached", "source": None}
    if offline:
        raise RuntimeError(f"fastembed model {model_name!r} is not cached at {cache} and offline mode was requested")

    used_source = None
    if source in {"auto", "hf"}:
        if source == "hf" or _hub_reachable():
            try:
                _download_hf(cache, status["hf_repo"])
                used_source = "hf"
            except Exception as exc:
                if source == "hf":
                    raise RuntimeError(f"fastembed HF download failed: {exc}") from exc
                logger.warning("HF fastembed download failed, trying ModelScope: %s", exc)
        elif source == "auto":
            logger.warning("HF hub unreachable, using ModelScope for fastembed model download")

    if used_source is None:
        _modelscope_fallback(cache, status["hf_repo"], status["required"])
        used_source = "modelscope"

    final = model_cache_status(model_name, cache)
    if not final["complete"]:
        missing = [name for name in final["required"] if not (Path(final["snapshot"] or cache) / name).exists()]
        raise RuntimeError(f"fastembed model download incomplete at {cache}; missing: {missing}")
    return {**final, "status": "downloaded", "source": used_source}


def _modelscope_fallback(cache_dir: str, hf_repo: str, required: list[str]) -> None:
    ms_repo = _MODELSCOPE_REPO_IDS.get(hf_repo, hf_repo)
    logger.warning(
        "HuggingFace hub unreachable - downloading embedding model %s from ModelScope instead "
        "(equivalent mirror; set HF_ENDPOINT=https://hf-mirror.com to prefer the HF mirror)",
        ms_repo,
    )
    try:
        from modelscope.hub.snapshot_download import snapshot_download as ms_snapshot_download
    except ImportError as e:
        raise RuntimeError(
            f"Embedding model {hf_repo} is not cached and huggingface.co is unreachable. "
            "The modelscope package is not installed either, so no fallback source remains. "
            "Fix: install modelscope, set HF_ENDPOINT=https://hf-mirror.com in the env section "
            "of config.yaml, or pre-seed the cache (FASTEMBED_CACHE_PATH)."
        ) from e

    cache = Path(cache_dir)
    staging = cache / "_modelscope_staging"
    local_tree = Path(ms_snapshot_download(ms_repo, cache_dir=str(staging)))

    repo_dir = _repo_dir(cache_dir, hf_repo)
    snapshot = repo_dir / "snapshots" / _MS_REVISION
    snapshot.mkdir(parents=True, exist_ok=True)
    for src in local_tree.rglob("*"):
        if not src.is_file():
            continue
        dest = snapshot / src.relative_to(local_tree)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        os.link(src, dest)  # hardlink: staging removal below frees no data
    shutil.rmtree(staging, ignore_errors=True)

    # huggingface_hub offline acceptance (>=1.30): refs/main -> commit dir must exist
    # under snapshots/, and the refs file is read WITHOUT strip() - a trailing newline
    # makes the snapshot lookup miss. No trees/ cache is written on purpose: when the
    # tree listing is absent the completeness check is skipped (verified against
    # huggingface_hub 1.33 _raise_if_incomplete_snapshot).
    refs = repo_dir / "refs"
    refs.mkdir(exist_ok=True)
    (refs / "main").write_text(_MS_REVISION, encoding="utf-8")

    missing = [name for name in required if not (snapshot / name).exists()]
    if missing:
        raise RuntimeError(
            f"ModelScope repo {ms_repo} downloaded but lacks files fastembed needs: {missing}. "
            "Try HF_ENDPOINT=https://hf-mirror.com instead, or pre-seed the cache manually."
        )
    logger.warning("ModelScope fallback complete - model snapshot ready at %s", snapshot)
