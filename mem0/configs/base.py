import os
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from mem0.configs.rerankers.config import RerankerConfig
from mem0.embeddings.configs import EmbedderConfig
from mem0.llms.configs import LlmConfig
from mem0.vector_stores.configs import VectorStoreConfig

# Set up the directory path
home_dir = os.path.expanduser("~")
mem0_dir = os.environ.get("MEM0_DIR") or os.path.join(home_dir, ".mem0")


def _get_env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var; accepts 1/0, true/false, yes/no (case-insensitive)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _get_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


class MemoryItem(BaseModel):
    id: str = Field(..., description="The unique identifier for the text data")
    memory: str = Field(
        ..., description="The memory deduced from the text data"
    )  # TODO After prompt changes from platform, update this
    hash: Optional[str] = Field(None, description="The hash of the memory")
    # The metadata value can be anything and not just string. Fix it
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata for the text data")
    score: Optional[float] = Field(None, description="The score associated with the text data")
    created_at: Optional[str] = Field(None, description="The timestamp when the memory was created")
    updated_at: Optional[str] = Field(None, description="The timestamp when the memory was updated")


class MemoryConfig(BaseModel):
    vector_store: VectorStoreConfig = Field(
        description="Configuration for the vector store",
        default_factory=VectorStoreConfig,
    )
    llm: LlmConfig = Field(
        description="Configuration for the language model",
        default_factory=LlmConfig,
    )
    embedder: EmbedderConfig = Field(
        description="Configuration for the embedding model",
        default_factory=EmbedderConfig,
    )
    history_db_path: str = Field(
        description="Path to the history database",
        default=os.path.join(mem0_dir, "history.db"),
    )
    reranker: Optional[RerankerConfig] = Field(
        description="Configuration for the reranker",
        default=None,
    )
    version: str = Field(
        description="The version of the API",
        default="v1.1",
    )
    custom_instructions: Optional[str] = Field(
        description="Custom instructions for fact extraction",
        default=None,
    )
    # --- Two-step extraction (episode -> eventlog atomic facts) ---
    atomic_fact: bool = Field(
        description="Enable two-step extraction: persist an episode then derive atomic facts.",
        default_factory=lambda: _get_env_bool("ATOMIC_FACT", True),
    )
    search_scope: str = Field(
        description="Retrieval scope: 'episode' (default), 'atomic', or 'all'.",
        default_factory=lambda: os.environ.get("SEARCH_SCOPE", "episode"),
    )
    extraction_retries: int = Field(
        description="LLM extraction retry count on transient failure.",
        default_factory=lambda: _get_env_int("EXTRACTION_RETRIES", 2),
    )
    store_raw_input: bool = Field(
        description="Persist raw input alongside the episode payload.",
        default_factory=lambda: _get_env_bool("STORE_RAW_INPUT", True),
    )
    sync_add_wait_for_completion: bool = Field(
        description="Synchronous add waits for eventlog fanout to finish before returning.",
        default_factory=lambda: _get_env_bool("SYNC_ADD_WAIT_FOR_COMPLETION", True),
    )
    extraction_max_workers: int = Field(
        description="Max worker threads for the eventlog fanout pool (>= number of enabled fact strategies + 1).",
        default_factory=lambda: _get_env_int("EXTRACTION_MAX_WORKERS", 4),
    )
    rrf_keyword_weight: float = Field(
        description="BM25 keyword weight in RRF fusion (semantic fixed 1.0). <=0 disables BM25 (semantic-only).",
        default_factory=lambda: float(os.getenv("RRF_KEYWORD_WEIGHT", "0") or 0),
    )
    retrieval_semantic_weight: float = Field(
        description="Three-factor rerank semantic weight (>=0.5).",
        default_factory=lambda: float(os.getenv("RETRIEVAL_SEMANTIC_WEIGHT", "1.0") or 1.0),
    )
    retrieval_time_weight: float = Field(
        description="Three-factor rerank time decay weight.",
        default_factory=lambda: float(os.getenv("RETRIEVAL_TIME_WEIGHT", "0.0") or 0.0),
    )
    retrieval_relevance_weight: float = Field(
        description="Three-factor rerank relevance weight (per-product gate; <=0 disables).",
        default_factory=lambda: float(os.getenv("RETRIEVAL_RELEVANCE_WEIGHT", "0.0") or 0.0),
    )
    retrieval_time_halflife_days: float = Field(
        description="Time decay half-life in days.",
        default_factory=lambda: float(os.getenv("RETRIEVAL_TIME_HALFLIFE_DAYS", "7") or 7),
    )
    retrieval_overfetch_max: float = Field(
        description="Candidate overfetch multiplier (ceil(limit * overfetch_max)).",
        default_factory=lambda: float(os.getenv("RETRIEVAL_OVERFETCH_MAX", "3.0") or 3.0),
    )
    profile_default_strategy: str = Field(
        description="Optional strategy id for profile default strategy prompt override (empty=disabled).",
        default_factory=lambda: os.getenv("PROFILE_DEFAULT_STRATEGY", "") or "",
    )
    sensitive_input_max_bytes: int = Field(
        description="脱敏前输入及处理后上下文的最大 UTF-8 字节数,支持热加载,超过整体返回 413,不截断接收。",
        default_factory=lambda: _get_env_int("SENSITIVE_INPUT_MAX_BYTES", 4 * 1024 * 1024),
        ge=1,
        validate_default=True,
    )
    retry_empty_extraction: bool = Field(
        description="Retry when LLM extraction returns an empty result.",
        default_factory=lambda: _get_env_bool("RETRY_EMPTY_EXTRACTION", True),
    )
    extraction_compensation_enabled: bool = Field(
        description="Enable the failure compensation scanner loop.",
        default_factory=lambda: _get_env_bool("EXTRACTION_COMPENSATION_ENABLED", True),
    )
    profile_enabled: bool = Field(
        description="Enable profile generation scheduling (publisher scans + enqueues review tasks).",
        default_factory=lambda: _get_env_bool("PROFILE_ENABLED", True),
    )
    summary_enabled: bool = Field(
        description="Enable summary generation scheduling (publisher scans + enqueues review tasks).",
        default_factory=lambda: _get_env_bool("SUMMARY_ENABLED", True),
    )
    add_timing_logging: bool = Field(
        description="Log per-stage timing for the add pipeline.",
        default_factory=lambda: _get_env_bool("ADD_TIMING_LOGGING", False),
    )


class AzureConfig(BaseModel):
    """
    Configuration settings for Azure.

    Args:
        api_key (str): The API key used for authenticating with the Azure service.
        azure_deployment (str): The name of the Azure deployment.
        azure_endpoint (str): The endpoint URL for the Azure service.
        api_version (str): The version of the Azure API being used.
        default_headers (Dict[str, str]): Headers to include in requests to the Azure API.
    """

    api_key: str = Field(
        description="The API key used for authenticating with the Azure service.",
        default=None,
    )
    azure_deployment: str = Field(description="The name of the Azure deployment.", default=None)
    azure_endpoint: str = Field(description="The endpoint URL for the Azure service.", default=None)
    api_version: str = Field(description="The version of the Azure API being used.", default=None)
    default_headers: Optional[Dict[str, str]] = Field(
        description="Headers to include in requests to the Azure API.", default=None
    )
