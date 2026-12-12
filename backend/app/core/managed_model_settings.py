"""Deployment-owned route metadata, independent of cloud credential resolution."""

from __future__ import annotations

import re
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

ManagedProvider = Literal["bedrock", "azure", "vertex_ai"]
ManagedCapability = Literal["chat", "stream", "tools", "embedding"]
_BEDROCK_PUBLISHERS = (
    "ai21",
    "amazon",
    "anthropic",
    "cohere",
    "deepseek",
    "meta",
    "mistral",
    "nvidia",
    "openai",
    "qwen",
    "writer",
)


class ManagedModelSetting(BaseModel):
    """One explicitly enabled regional deployment and its approved operations."""

    model_config = {"extra": "forbid", "frozen": True, "hide_input_in_errors": True}

    id: str
    provider: ManagedProvider
    region: str
    deployment: str
    capabilities: frozenset[ManagedCapability] = Field(min_length=1)
    azure_resource: str | None = None
    azure_api_version: str | None = None
    vertex_project: str | None = None
    embedding_dimensions: int | None = Field(default=None, gt=0)
    model_space_revision: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def _validate_route(self) -> Self:
        prefix = "managed-" + self.provider.replace("_", "-")
        if not re.fullmatch(rf"{prefix}/[a-zA-Z0-9][a-zA-Z0-9_.-]{{0,63}}", self.id):
            raise ValueError("Managed model ID must start with the route's provider")
        if "tools" in self.capabilities and "stream" not in self.capabilities:
            raise ValueError("Tool capability requires streaming")
        if "embedding" in self.capabilities:
            if self.embedding_dimensions is None or not (
                self.model_space_revision and self.model_space_revision.strip()
            ):
                raise ValueError("Embedding routes require dimensions and a model-space revision")
        elif self.embedding_dimensions is not None or self.model_space_revision is not None:
            raise ValueError("Embedding metadata requires the embedding capability")
        if self.provider != "azure" and (self.azure_resource or self.azure_api_version):
            raise ValueError("Azure resource and API version require the Azure provider")
        if self.provider != "vertex_ai" and self.vertex_project:
            raise ValueError("Vertex project requires the Vertex provider")

        if self.provider == "bedrock":
            if not re.fullmatch(
                r"[a-z]{2}(?:-[a-z0-9]+)+-\d+", self.region
            ) or self.region.startswith(("cn-", "us-gov-", "us-iso-", "us-isob-", "eu-isoe-")):
                raise ValueError("Bedrock requires an explicit commercial AWS region")
            publisher, _, model_name = self.deployment.partition(".")
            if publisher not in _BEDROCK_PUBLISHERS or not re.fullmatch(
                r"[a-z0-9][a-z0-9.-]*:\d+", model_name
            ):
                raise ValueError("Bedrock requires a regional, versioned foundation model ID")
        elif self.provider == "azure":
            if not re.fullmatch(r"[a-z][a-z0-9]{2,23}", self.region) or self.region == "global":
                raise ValueError("Azure requires an explicitly selected regional deployment")
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", self.azure_resource or ""):
                raise ValueError("Azure requires an explicit public resource name")
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:-preview)?", self.azure_api_version or ""):
                raise ValueError("Azure requires an explicit dated API version")
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", self.deployment):
                raise ValueError("Azure requires a named deployment")
        else:
            if not re.fullmatch(r"[a-z]+(?:-[a-z]+)+\d", self.region):
                raise ValueError("Vertex requires an explicit regional location")
            if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.vertex_project or ""):
                raise ValueError("Vertex requires an explicit project ID")
            if not re.fullmatch(r"(?:gemini-[a-z0-9.-]+|text-[a-z0-9.-]+)", self.deployment):
                raise ValueError("Vertex requires a named Google chat or embedding model")
        return self

    def embedding_identity(self) -> dict[str, object]:
        """All route inputs that can change vectors, without credentials or alias."""
        return self.model_dump(
            include={
                "provider",
                "region",
                "deployment",
                "embedding_dimensions",
                "model_space_revision",
                "azure_resource",
                "azure_api_version",
                "vertex_project",
            },
            mode="json",
        )
