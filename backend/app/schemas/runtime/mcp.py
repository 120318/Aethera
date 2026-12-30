from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema, field_validator

from app.schemas.domain.action import ActionStatus
from app.schemas.domain.download import TaskStatus
from app.schemas.domain.library import LibraryFileArtifactStatus, LibraryFileArtifactType
from app.schemas.domain.media_types import MediaType
from app.schemas.media_id import MediaID

McpToolArgValue = str | int | float | bool | list[int] | list[str] | None
McpMediaId = Annotated[MediaID, WithJsonSchema({"type": "string"})]


class McpClientRootsCapability(BaseModel):
    model_config = ConfigDict(extra="allow")
    listChanged: bool | None = None


class McpClientCapabilities(BaseModel):
    model_config = ConfigDict(extra="allow")
    roots: McpClientRootsCapability | None = None


class McpClientInfo(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str | None = None
    version: str | None = None


class McpInitializeParams(BaseModel):
    model_config = ConfigDict(extra="allow")
    protocolVersion: str | None = None
    capabilities: McpClientCapabilities | None = None
    clientInfo: McpClientInfo | None = None


class McpToolCallParams(BaseModel):
    name: str = Field(..., min_length=1)
    arguments: dict[str, McpToolArgValue] = Field(default_factory=dict)


class McpRpcEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    jsonrpc: Literal["2.0"]
    id: int | str | None = None
    method: str = Field(..., min_length=1)


class SearchMediaToolInput(BaseModel):
    query: str = Field(..., min_length=1, description="Media title or keyword to search")
    media_type: MediaType | None = Field(default=None, description="Optional filter: movie or tv")
    year: int | None = Field(default=None, ge=1900, le=2100, description="Optional release year filter")
    limit: int = Field(default=10, ge=1, le=25, description="Maximum number of results to return")


class MediaStatusToolInput(BaseModel):
    media_id: McpMediaId = Field(..., description="Canonical media ID string (movie or TV series)")
    season_number: int | None = Field(default=None, gt=0, description="Season number (required for TV shows)")


class EmptyToolInput(BaseModel):
    pass


class ListActiveTasksToolInput(BaseModel):
    media_id: McpMediaId | None = Field(default=None, description="Optional canonical media ID string filter")
    season_number: int | None = Field(default=None, gt=0, description="Optional season number filter for TV shows")
    limit: int = Field(default=20, ge=1, le=100, description="Maximum number of tasks to return")


class ListRecentActionsToolInput(BaseModel):
    media_id: McpMediaId | None = Field(default=None, description="Optional canonical media ID string filter")
    season_number: int | None = Field(default=None, gt=0, description="Optional season number filter for TV shows")
    action_name: str | None = Field(default=None, description="Optional action name such as danmu.generate")
    status: ActionStatus | None = Field(default=None, description="Optional action status filter")
    limit: int = Field(default=20, ge=1, le=100, description="Maximum number of actions to return")


class ListRecentEventsToolInput(BaseModel):
    media_id: McpMediaId | None = Field(default=None, description="Optional canonical media ID string filter")
    season_number: int | None = Field(default=None, gt=0, description="Optional season number filter for TV shows")
    keyword: str | None = Field(default=None, description="Optional keyword filter")
    limit: int = Field(default=20, ge=1, le=100, description="Maximum number of events to return")


class SetSubscriptionStateToolInput(BaseModel):
    media_id: McpMediaId = Field(..., description="Canonical media ID string")
    season_number: int | None = Field(default=None, gt=0, description="Required for TV shows")
    active: bool | None = Field(default=None, description="Enable or disable automatic download subscription")
    followed: bool | None = Field(default=None, description="Enable or disable follow/reminder state")


class RunSubscriptionToolInput(BaseModel):
    sub_id: str = Field(..., min_length=1, description="Subscription ID to execute immediately")


class GenerateDanmuToolInput(BaseModel):
    media_id: McpMediaId = Field(..., description="Canonical media ID string")
    season_number: int | None = Field(default=None, gt=0, description="Season number (required for TV shows)")
    episode_numbers: list[int] | None = Field(
        default=None,
        description="Optional episode numbers to target (e.g. [7, 8]); omit to run for all files in the media/season",
    )


class FillMissingSubtitlesToolInput(BaseModel):
    media_id: McpMediaId = Field(..., description="Canonical media ID string")
    season_number: int | None = Field(default=None, gt=0, description="Optional season number filter for TV shows")


class TriggerSchedulerJobToolInput(BaseModel):
    job_id: str = Field(..., min_length=1, description="Scheduler job ID such as danmu.backfill")


class McpToolAnnotations(BaseModel):
    title: str
    readOnlyHint: bool
    destructiveHint: bool = False
    idempotentHint: bool = False
    openWorldHint: bool = False


class McpTextContent(BaseModel):
    type: str = "text"
    text: str


class McpToolCallResult(BaseModel):
    content: list[McpTextContent]
    isError: bool = False


class McpServerInfo(BaseModel):
    name: str = "aethera"
    version: str = "1.0.0"


class McpToolsCapability(BaseModel):
    listChanged: bool = False


class McpCapabilities(BaseModel):
    tools: McpToolsCapability = Field(default_factory=McpToolsCapability)


class McpInitializeResult(BaseModel):
    protocolVersion: str
    capabilities: McpCapabilities = Field(default_factory=McpCapabilities)
    serverInfo: McpServerInfo = Field(default_factory=McpServerInfo)


class McpArtifactStatusItem(BaseModel):
    artifact_type: str
    status: LibraryFileArtifactStatus
    last_error: str | None = None
    updated_at: float | None = None
    expected_path: str

    @field_validator("artifact_type", mode="before")
    @classmethod
    def _normalize_artifact_type(cls, value: LibraryFileArtifactType | str) -> str:
        if type(value) is LibraryFileArtifactType:
            return value.value
        return str(value)


class McpLibraryFileStatusItem(BaseModel):
    file_id: str
    file_name: str
    episode_number: int | None = None
    season_number: int | None = None
    file_exists: bool
    created_at: float | None = None
    artifacts: list[McpArtifactStatusItem] = Field(default_factory=list)


class McpTaskSummaryItem(BaseModel):
    task_id: str
    media_id: str
    season_number: int | None = None
    title: str
    status: TaskStatus
    progress: float
    error_key: str | None = None
    updated_at: str


class McpSubscriptionItem(BaseModel):
    sub_id: str
    media_id: str
    title: str | None = None
    season_number: int | None = None
    active: bool
    followed: bool
    directory_id: str | None = None


class McpMediaStatusResult(BaseModel):
    media_id: str
    season_number: int | None = None
    subscription_active: bool
    subscription_followed: bool
    subscription_id: str | None = None
    file_count: int
    files: list[McpLibraryFileStatusItem]
    tasks: list[McpTaskSummaryItem]


class McpDanmuConfigResult(BaseModel):
    enabled: bool
    providers: list[str]
    directory_ids: list[str]
    backfill_enabled: bool
    backfill_interval_seconds: int
    backfill_recent_days: int
    backfill_missing_window_days: int
    output_ass: bool
    duration_tolerance_seconds: int


class McpGenerateDanmuResult(BaseModel):
    media_id: str
    season_number: int | None = None
    matched_file_count: int
    generated_count: int


class McpTriggerJobResult(BaseModel):
    job_id: str
    triggered: bool = True
