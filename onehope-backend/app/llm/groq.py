"""
app/llm/groq.py
───────────────
Talks to the AI models hosted by Groq.

  • complete()  — one JSON answer, trying each model in GROQ_MODELS in turn;
  • stream()    — the answer as it is generated, a few words at a time;
  • rewrite()   — turns a short follow-up ("tell me more about the second
                  one") into a full question, so search can find it.
"""

import logging
import re
from typing import Iterator, Optional

from fastapi import HTTPException
from groq import Groq

from app.config import Settings

logger = logging.getLogger(__name__)

BUSY_MESSAGE = "The AI service is busy right now. Please try again in a moment."
REWRITE_PROMPT = (
    "You rewrite the user's latest message as one standalone search query, using the conversation "
    "to fill in what it refers to. Keep names of programmes and resources exactly as written. "
    "Reply with the query only — no quotes, no explanation."
)


# The answer and the model's hidden "thinking" share this allowance (in tokens,
# roughly ¾ of a word each), so it is generous enough for a long walk-through.
ANSWER_MAX_TOKENS = 3000


def _reasoning_options(model: str) -> dict:
    """GPT-OSS models think before answering, and that thinking counts against
    max_tokens. "low" keeps it short, so long answers aren't cut off and fewer
    of Groq's free per-minute tokens are used."""
    if model.startswith("openai/gpt-oss"):
        return {"reasoning_effort": "low"}
    return {}

class LLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Optional[Groq] = None

    @property
    def models(self) -> list:
        return self.settings.groq_models

    def client(self) -> Groq:
        if not self.settings.groq_api_key:
            raise HTTPException(status_code=503, detail="The AI service is not configured.")
        if self._client is None:
            self._client = Groq(api_key=self.settings.groq_api_key,
                                timeout=self.settings.groq_timeout, max_retries=1)
        return self._client

    # ── one complete answer (JSON) ────────────────────────────────────────────

    def complete(self, messages: list, max_tokens: int = ANSWER_MAX_TOKENS) -> str:
        client = self.client()
        last_error = None
        for model in self.models:
            # Ask for JSON mode first; if a model rejects it, retry once without.
            for json_mode in (True, False):
                kwargs = dict(model=model, messages=messages, max_tokens=max_tokens,
                              temperature=self.settings.temperature, **_reasoning_options(model))
                if json_mode:
                    kwargs["response_format"] = {"type": "json_object"}
                try:
                    response = client.chat.completions.create(**kwargs)
                    content = (response.choices[0].message.content or "").strip()
                    if not content:
                        raise ValueError("empty response")
                    if model != self.models[0]:
                        logger.info(f"Used fallback Groq model: {model}")
                    return content
                except Exception as e:
                    last_error = e
                    msg = str(e).lower()
                    if json_mode and ("response_format" in msg or "json" in msg):
                        continue
                    logger.warning(f"Groq model {model} failed: {e}")
                    break
        logger.error(f"All Groq models failed. Last error: {last_error}")
        raise HTTPException(status_code=502, detail=BUSY_MESSAGE)

    # ── streamed answer (plain text) ──────────────────────────────────────────

    def stream(self, messages: list, max_tokens: int = ANSWER_MAX_TOKENS) -> Iterator[str]:
        """Yields pieces of the answer. If a model fails before producing any
        text, the next model is tried; once text has been sent, a failure is
        raised so the caller can tell the user the answer was cut short."""
        client = self.client()
        last_error = None
        for model in self.models:
            produced = False
            try:
                stream = client.chat.completions.create(
                    model=model, messages=messages, max_tokens=max_tokens,
                    temperature=self.settings.temperature, stream=True, **_reasoning_options(model))
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    piece = chunk.choices[0].delta.content or ""
                    if piece:
                        produced = True
                        yield piece
                if produced:
                    if model != self.models[0]:
                        logger.info(f"Used fallback Groq model: {model}")
                    return
                raise ValueError("empty response")
            except Exception as e:
                if produced:
                    logger.error(f"Groq stream from {model} broke off: {e}")
                    raise
                last_error = e
                logger.warning(f"Groq model {model} failed: {e}")
        logger.error(f"All Groq models failed. Last error: {last_error}")
        raise HTTPException(status_code=502, detail=BUSY_MESSAGE)

    # ── follow-up question rewriting ──────────────────────────────────────────

    def rewrite(self, history: list, message: str) -> Optional[str]:
        """A standalone version of a short follow-up, or None (then the caller
        falls back to joining it with the previous question)."""
        model = self.settings.query_rewrite_model
        if not model or not self.settings.groq_api_key or not history:
            return None
        recent = history[-4:]
        convo = "\n".join(f"{'User' if t['role'] == 'user' else 'Assistant'}: {t['content'][:500]}"
                          for t in recent)
        extra = _reasoning_options(model)
        try:
            response = self.client().chat.completions.create(
                model=model, max_tokens=400, temperature=0, timeout=10,
                messages=[{"role": "system", "content": REWRITE_PROMPT},
                          {"role": "user", "content": f"Conversation:\n{convo}\n\nLatest message: {message}"}],
                **extra)
            query = (response.choices[0].message.content or "").strip()
        except Exception as e:
            logger.warning(f"Follow-up rewrite failed, using the simple fallback: {e}")
            return None
        query = re.sub(r"<think>.*?</think>", "", query, flags=re.DOTALL).strip().strip('"').strip()
        if not query or len(query) > 300 or "\n" in query:
            return None
        return query
