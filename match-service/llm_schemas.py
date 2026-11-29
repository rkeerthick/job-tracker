"""What the MODEL is asked to return. Not MatchResponse: the model never chooses `method` (the server sets it)."""
from pydantic import BaseModel, ConfigDict, Field


class LlmJudgement(BaseModel):
    """Untrusted model output. Validated here, then turned into a MatchResponse by match_llm."""

    model_config = ConfigDict(extra="forbid")  # an unexpected key means the model did not follow the schema

    score: int = Field(ge=0, le=100)
    matched_skills: list[str]
    missing_skills: list[str]
    suggestion: str = Field(min_length=1, max_length=500)
