"""Cloud-only LLM provider factory supporting Google AI Studio, Vertex AI, and AWS Bedrock."""

from __future__ import annotations

import os
from typing import Any, Literal

from dotenv import load_dotenv
from langchain_aws import ChatBedrockConverse
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_vertexai import ChatVertexAI

load_dotenv()

ModelProvider = Literal["gemini_studio", "gcp_vertex", "aws_bedrock"]
ModelRole = Literal["worker", "synthesis"]
ThinkingLevel = Literal["low", "medium", "high"]

DEFAULT_GEMINI_WORKER_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_SYNTHESIS_MODEL = "gemini-4-neon"
DEFAULT_BEDROCK_WORKER_MODEL = "us.amazon.nova-2-lite-v1:0"
DEFAULT_BEDROCK_SYNTHESIS_MODEL = "us.anthropic.claude-sonnet-4-6-v1:0"


def _resolve_model_name(provider: str, role: ModelRole) -> str:
    """Resolve the model name from env vars or provider defaults."""
    if role == "worker":
        default = (
            DEFAULT_BEDROCK_WORKER_MODEL
            if provider == "aws_bedrock"
            else DEFAULT_GEMINI_WORKER_MODEL
        )
        return os.getenv("WORKER_MODEL", default)

    default = (
        DEFAULT_BEDROCK_SYNTHESIS_MODEL
        if provider == "aws_bedrock"
        else DEFAULT_GEMINI_SYNTHESIS_MODEL
    )
    return os.getenv("SYNTHESIS_MODEL", default)


def _is_gemini_4(model_name: str) -> bool:
    return "gemini-4" in model_name.lower()


def get_llm(
    role: ModelRole = "worker",
    thinking_level: ThinkingLevel = "medium",
    provider_override: str | None = None,
) -> BaseChatModel:
    """Instantiate a cloud chat model for the given role without local model fallbacks."""
    provider = (provider_override or os.getenv("MODEL_PROVIDER", "gemini_studio")).lower()
    model_name = _resolve_model_name(provider, role)

    if provider == "gemini_studio":
        kwargs: dict[str, Any] = {
            "model": model_name,
            "google_api_key": os.getenv("GEMINI_API_KEY"),
        }
        if _is_gemini_4(model_name):
            kwargs["thinking_level"] = thinking_level
        else:
            kwargs["temperature"] = 0.2
        return ChatGoogleGenerativeAI(**kwargs)

    if provider == "gcp_vertex":
        kwargs = {
            "model": model_name,
            "project": os.getenv("GCP_PROJECT_ID"),
            "location": os.getenv("GCP_REGION", "us-central1"),
        }
        if _is_gemini_4(model_name):
            kwargs["model_kwargs"] = {"thinking_level": thinking_level}
        else:
            kwargs["temperature"] = 0.2
        return ChatVertexAI(**kwargs)

    if provider == "aws_bedrock":
        return ChatBedrockConverse(
            model=model_name,
            region_name=os.getenv("AWS_REGION", "us-west-2"),
            temperature=0.2,
        )

    raise ValueError(
        f"Unsupported MODEL_PROVIDER={provider!r}. "
        "Expected one of: 'gemini_studio', 'gcp_vertex', 'aws_bedrock'."
    )
