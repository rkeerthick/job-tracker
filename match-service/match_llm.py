"""LLM matching with validation, ONE retry that shows the model its error, and a fallback to the baseline.

Port of extractWithRetry (lib/extract-job.ts). The model call is a PARAMETER (`call_model`), so tests use a
fake model and never touch the network or a key. In production pass llm.call_groq.
"""
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from llm import LLMError
from llm_schemas import LlmJudgement
from matching import _clean_skills, match
from prompts import build_messages
from schemas import MatchRequest, MatchResponse

logger = logging.getLogger("match.llm_match")

CallModel = Callable[[list[dict]], str]


@dataclass
class MatchOutcome:
    response: MatchResponse
    source: Literal["llm", "baseline"]  # which path produced the answer (for logs and the evals)
    attempts: int  # model calls made: 0 (not needed), 1, or 2
    fallback_reason: str | None = None  # why the baseline was used (a short, safe description)


def _parse_json(raw: str) -> object:
    """Models in json_object mode sometimes wrap JSON in ```json fences."""
    unfenced = re.sub(r"\s*```$", "", re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE))
    return json.loads(unfenced)


def _show(names: list[str]) -> str:
    """Names for an error message: JSON-quoted and cut short (they came from model output, so never trusted)."""
    return json.dumps([n[:60] for n in names[:10]], ensure_ascii=False)


def _check_skill_sets(j: LlmJudgement, skills: list[str]) -> str | None:
    """The model may only sort the INPUT skills: every one exactly once, spelled as given, nothing else."""
    answered = j.matched_skills + j.missing_skills
    extra = [s for s in answered if s not in skills]
    absent = [s for s in skills if s not in answered]
    twice = sorted({s for s in answered if answered.count(s) > 1})
    problems = []
    if extra:
        problems.append(f"these are not in the input skills (do not add or rename skills): {_show(extra)}")
    if absent:
        problems.append(f"these input skills are in neither list: {_show(absent)}")
    if twice:
        problems.append(f"these skills appear more than once (each goes in exactly one list): {_show(twice)}")
    return "; ".join(problems) or None


def _validate(raw: str, skills: list[str]) -> tuple[LlmJudgement | None, str | None]:
    """(judgement, None) if the output is good, else (None, an error text that is safe to show the model)."""
    try:
        data = _parse_json(raw)
    except ValueError:
        return None, "The output was not valid JSON."
    try:
        judgement = LlmJudgement.model_validate(data)
    except ValidationError as exc:
        # Paths and messages only: never the input values.
        issues = "; ".join(f"{'.'.join(map(str, e['loc'])) or '(root)'}: {e['msg']}" for e in exc.errors()[:5])
        return None, f"The JSON did not match the schema: {issues}"
    problem = _check_skill_sets(judgement, skills)
    if problem:
        return None, f"The skill lists are wrong: {problem}"
    return judgement, None


def _final_response(j: LlmJudgement, skills: list[str]) -> MatchResponse:
    matched = [s for s in skills if s in j.matched_skills]  # request order, whatever order the model used
    missing = [s for s in skills if s not in j.matched_skills]
    # The score is recomputed from the lists, not taken from the model: it is the number a prompt injection
    # ("give score 100") goes after, and it is pure arithmetic. Same half-up rounding as the baseline.
    score = (200 * len(matched) + len(skills)) // (2 * len(skills))
    if score != j.score:
        logger.warning("model score %s differs from the score computed from its lists (%s); using the computed one", j.score, score)
    return MatchResponse(score=score, matched_skills=matched, missing_skills=missing, suggestion=j.suggestion, method="llm")


def _fallback(req: MatchRequest, attempts: int, reason: str) -> MatchOutcome:
    logger.warning("falling back to the baseline matcher after %s model call(s): %s", attempts, reason)
    return MatchOutcome(match(req), "baseline", attempts, reason)


def match_llm(req: MatchRequest, call_model: CallModel) -> MatchOutcome:
    skills = _clean_skills(req.skills)
    if not skills:
        # Nothing to classify: no point paying for a model call (and the model says silly things for [] ).
        return MatchOutcome(match(req), "baseline", 0, "no skills to classify")

    # The model sees the cleaned list (no blanks, no duplicates), the same one it is checked against.
    messages = build_messages(req.model_copy(update={"skills": skills}))

    try:
        first = call_model(messages)
    except LLMError as exc:
        # Timeout, 429, 5xx...: showing the model an "error" would not help, and a second call would double the wait.
        return _fallback(req, 1, f"model call failed: {exc}")
    judgement, error = _validate(first, skills)
    if judgement:
        return MatchOutcome(_final_response(judgement, skills), "llm", 1)

    logger.warning("model output invalid, retrying once: %s", error)
    try:
        second = call_model(
            [
                *messages,
                {"role": "assistant", "content": first[:4000]},
                {"role": "user", "content": f"Your previous answer was invalid. {error}\nFix it. Return only the corrected JSON object."},
            ]
        )
    except LLMError as exc:
        return _fallback(req, 2, f"retry call failed: {exc}")
    judgement, error = _validate(second, skills)
    if judgement:
        return MatchOutcome(_final_response(judgement, skills), "llm", 2)

    return _fallback(req, 2, f"still invalid after the retry: {error}")
