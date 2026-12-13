from fastapi import Depends, FastAPI

from matching import match
from schemas import MatchRequest, MatchResponse
import logging
from llm import call_groq
from match_llm import match_llm

logging.basicConfig(level=logging.INFO)

app = FastAPI()

def get_call_model():
    return call_groq

# Next.js: app/api/health/route.ts -> export async function GET()
@app.get("/health")
def health():
    # Returning a dict is enough: FastAPI turns it into a JSON response.
    return {"status": "ok"}


# Next.js: app/api/match/route.ts -> export async function POST(request)
# `body: MatchRequest` = parseBody(request, schema): invalid input never reaches this function, FastAPI
# answers 422 with the field errors. response_model keeps the output exactly the contract's shape.
@app.post("/match", response_model=MatchResponse)
def post_match(body: MatchRequest, call_model=Depends(get_call_model)):
    # LLM match with the keyword baseline as its fallback; the response says which one answered.
    # match_llm returns a MatchOutcome (answer + log/eval details): only the answer goes to the client.
    return match_llm(body, call_model).response


# Keyword matching only, never the LLM: the fixed reference the evals compare the LLM version against.
@app.post("/match/baseline", response_model=MatchResponse)
def post_match_baseline(body: MatchRequest):
    return match(body)
