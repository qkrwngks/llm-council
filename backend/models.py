import asyncio
import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

MODEL_NAMES = {
    "claude": "Claude",
    "gpt": "GPT",
    "gemini": "Gemini",
    "math": "Math Specialist",
}


# Latest known rate-limit state per model, refreshed on every API call.
# Providers only report this on responses, so it is always "as of" the last call.
RATE_LIMITS: dict[str, dict] = {}

# Prepaid credit guard. COUNCIL_SPEND_CEILINGS="claude=16,gpt=13,gemini=2.2" caps what
# this machine spends per provider (list price of every logged call, kept in
# SPEND_FILE across restarts). A seat at its ceiling makes no further calls, so a
# prepaid balance is never driven below zero; set the ceiling under the balance by
# the cost of the calls that may still be in flight.
SPEND_FILE = os.getenv("COUNCIL_SPEND_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "spend_ledger.json"))


def spend_ceilings() -> dict[str, float]:
    pairs = (item.split("=", 1) for item in os.getenv("COUNCIL_SPEND_CEILINGS", "").split(",") if "=" in item)
    return {seat.strip(): float(value) for seat, value in pairs}


def spent() -> dict[str, float]:
    try:
        with open(SPEND_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _add_spend(seat: str, usd: float) -> None:
    ledger = spent()
    ledger[seat] = round(ledger.get(seat, 0.0) + usd, 6)
    with open(SPEND_FILE + ".tmp", "w") as f:
        json.dump(ledger, f)
    os.replace(SPEND_FILE + ".tmp", SPEND_FILE)


def over_ceiling(seat: str) -> str | None:
    ceiling = spend_ceilings().get(seat)
    if ceiling is None:
        return None
    used = spent().get(seat, 0.0)
    return f"credit ceiling reached: spent ${used:.2f} of ${ceiling:.2f} (no credits remaining)" if used >= ceiling else None


def get_rate_limits() -> dict[str, dict]:
    return RATE_LIMITS


QUOTA_RECHECK_SECONDS = 3600


def quota_blocked(model_id: str) -> str | None:
    """Why a seat is out of quota that will not return soon (no credit, spend limit,
    per-day or zero quota), or None. Searches leave such a seat out instead of
    burning a chain on it; after QUOTA_RECHECK_SECONDS it is tried again, so adding
    credit takes effect without a restart."""
    info = RATE_LIMITS.get(model_id) or {}
    if info.get("hard_quota") and time.time() - info.get("as_of", 0) < QUOTA_RECHECK_SECONDS:
        return info.get("message") or "quota exhausted"
    return None


# Exact per-call token usage for whoever asks (e.g. the benchmark). RATE_LIMITS
# only keeps the latest call per model, which parallel calls overwrite.
_USAGE_LOGS: ContextVar[tuple[list, ...]] = ContextVar("council_usage_logs", default=())
# Sampling for the local "math" server only (temperature, seed). Hosted seats keep
# their provider defaults; this lets a bounded repair loop sample distinct retries
# reproducibly instead of regenerating one greedy answer.
GENERATION_OPTIONS: ContextVar[dict] = ContextVar("council_generation_options", default={})


@contextmanager
def track_usage():
    """`with track_usage() as usage:` collects every model call made inside the
    block, including from tasks it spawns. Nested blocks each see their calls."""
    log: list[dict] = []
    token = _USAGE_LOGS.set(_USAGE_LOGS.get() + (log,))
    try:
        yield log
    finally:
        _USAGE_LOGS.reset(token)


def _parse_duration(value: str | None) -> float | None:
    """Groq reports resets like "577ms", "5m45.6s", "2h30m" -> seconds."""
    if not value:
        return None
    total = 0.0
    found = False
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", value):
        found = True
        total += float(amount) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


def _retry_after_seconds(err: Exception) -> float | None:
    headers = getattr(getattr(err, "response", None), "headers", None)
    if headers:
        for key in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
            seconds = _parse_duration(headers.get(key))
            if seconds:
                return seconds
    # Gemini reports the wait inside the error text instead of a header.
    match = re.search(r"retry[^0-9]{0,30}?(\d+(?:\.\d+)?)\s*(?:s|seconds)", str(err), re.I)
    return float(match.group(1)) if match else None


def _is_rate_limit(err: Exception) -> bool:
    name = type(err).__name__
    return "RateLimit" in name or "ResourceExhausted" in name or "429" in str(err)


class ProviderUnavailable(RuntimeError):
    """A model provider call failed (rate limit, quota, overload, network, timeout,
    empty answer). It says nothing about the task itself. The message is the
    provider's; the original exception is chained as __cause__."""

    def __init__(self, seat: str, err: Exception):
        super().__init__(str(err))
        self.seat = seat
        self.rate_limited = _is_rate_limit(err)
        self.retry_after = _retry_after_seconds(err)
        self.exhausted = _quota_exhausted(err, self.rate_limited, self.retry_after)


def _quota_exhausted(err: Exception, rate_limited: bool, retry_after: float | None) -> bool:
    """Quota that will not come back within a run: a per-day limit, a spend limit the
    account owner set, or no credit. Structured fields first; providers that send
    these as plain 400s (Anthropic spend limits, credit balance) only say so in text."""
    if getattr(err, "code", None) == "insufficient_quota":  # OpenAI
        return True
    text = str(err).lower()
    # "limit: 0": a model the plan has no free quota for at all (Gemini); "no credits
    # remaining": an OpenAI account without prepaid credit.
    if any(marker in text for marker in ("usage limits", "regain access", "credit balance", "insufficient_quota",
                                         "no credits remaining", "credits are depleted", "limit: 0")):
        return True
    return rate_limited and ("perday" in text or "per day" in text or (retry_after or 0) > 900)


class ProviderTimeout(ProviderUnavailable, TimeoutError):
    """The provider call hit call_timeout(); still a TimeoutError for existing callers."""


# Env variable and default model name per seat; gpt is served by OpenAI or Groq.
_MODEL_ENV = {"claude": ("CLAUDE_MODEL", "claude-fable-5-2"), "gpt": ("OPENAI_MODEL", "gpt-6.2-astra"),
              "groq": ("GROQ_MODEL", "openai/gpt-oss-120b"), "gemini": ("GEMINI_MODEL", "gemini-4-argon"),
              "math": ("MATH_MODEL_NAME", "")}
_GPT_KEYS = {"openai": "OPENAI_API_KEY", "groq": "GROQ_API_KEY"}


# Hard math needs long reasoning and long written proofs, so the defaults are
# the providers' most capable reasoning models at high effort. Every value can
# be overridden in backend/.env without code changes.
def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def max_output_tokens() -> int:
    return env_int("COUNCIL_MAX_OUTPUT_TOKENS", 64000)


def sampling_options() -> dict:
    """The temperature/seed a local OpenAI-compatible server should apply to this call."""
    return {k: v for k, v in GENERATION_OPTIONS.get().items() if k in ("temperature", "seed")}


def call_timeout() -> int:
    """Seconds one model call may take; high-effort reasoning can run many minutes."""
    return env_int("COUNCIL_CALL_TIMEOUT", 3600)


def tools_enabled() -> bool:
    return os.getenv("COUNCIL_CODE_TOOLS", "1").lower() not in ("0", "false", "no", "off")


MAX_PAUSE_CONTINUATIONS = 8
TRUNCATED_NOTICE = (
    "\n\n[출력 길이 한도에 도달해 답변이 잘렸습니다. COUNCIL_MAX_OUTPUT_TOKENS를 늘리세요.]"
)


class ModelClient:
    """Thin wrapper so the orchestrator can call any model the same way:
    await client.complete(system, user) -> str
    Falls back to a mock response when the relevant API key is missing,
    so the discussion flow can be exercised without live keys.
    Each provider method returns (text, truncated); limits, timeouts and the
    truncation notice are handled once in complete().
    """

    def __init__(self, model_id: str, gpt_backend: str | None = None, *,
                 api_model: str | None = None, effort: str | None = None):
        """gpt_backend pins the gpt seat to 'openai' or 'groq' (e.g. free Groq only);
        by default paid OpenAI is used when its key is set, else Groq.
        api_model/effort override the seat's configured model and reasoning effort
        for this client only, e.g. a cheaper reader for literature."""
        if gpt_backend not in (None, *_GPT_KEYS):
            raise ValueError(f"Unknown gpt backend: {gpt_backend}")
        self.model_id = model_id
        self.name = MODEL_NAMES[model_id] + (f" ({api_model})" if api_model else "")
        self._pinned_backend = gpt_backend
        self._api_model = api_model
        self._effort = effort

    @property
    def is_mock(self) -> bool:
        if self.model_id == "math":
            return not (os.getenv("MATH_MODEL_BASE_URL") and os.getenv("MATH_MODEL_NAME"))
        if self.model_id == "gpt":
            return self.gpt_backend is None
        key = {
            "claude": "ANTHROPIC_API_KEY",
            "gemini": "GOOGLE_API_KEY",
        }[self.model_id]
        return not os.getenv(key)

    @property
    def gpt_backend(self) -> str | None:
        """Where the "gpt" seat is served: the pinned backend if its key is set,
        otherwise paid OpenAI first, else free Groq."""
        if self._pinned_backend:
            return self._pinned_backend if os.getenv(_GPT_KEYS[self._pinned_backend]) else None
        if os.getenv("OPENAI_API_KEY"):
            return "openai"
        return "groq" if os.getenv("GROQ_API_KEY") else None

    @property
    def _on_groq(self) -> bool:
        return self.model_id == "gpt" and self.gpt_backend == "groq"

    def _output_cap(self) -> int:
        """Largest output one request may ask this model for."""
        if self.model_id == "math":
            # A small local model has a far smaller context than the API models.
            return env_int("MATH_MODEL_MAX_TOKENS", 4096)
        if self._on_groq:
            return 32000  # gpt-oss
        return {"claude": 128000, "gpt": 128000, "gemini": 65536}[self.model_id]

    def api_model(self) -> str:
        """The provider model this seat calls, as configured (env) or by default."""
        if self._api_model:
            return self._api_model
        env, default = _MODEL_ENV["groq" if self._on_groq else self.model_id]
        return os.getenv(env, default)

    async def complete(self, system: str, user: str, *, tools: bool = False) -> str:
        """tools=True lets the model run Python in the provider's own sandbox
        (no code runs on this machine) to compute and check small cases."""
        if self.is_mock:
            return await self._mock(system, user)
        if reason := over_ceiling(self.model_id):
            failure = ProviderUnavailable(self.model_id, RuntimeError(reason))
            self._record(exhausted=True, hard_quota=True, message=reason)
            raise failure
        provider = {"claude": self._claude, "gpt": self._gpt,
                    "gemini": self._gemini, "math": self._math}[self.model_id]
        max_tokens = min(max_output_tokens(), self._output_cap())
        try:
            async with asyncio.timeout(call_timeout()):
                text, truncated = await provider(system, user, tools and tools_enabled(), max_tokens)
        except Exception as e:
            failure = (ProviderTimeout if isinstance(e, TimeoutError) else ProviderUnavailable)(self.model_id, e)
            if failure.rate_limited or failure.exhausted:
                self._record(exhausted=True, hard_quota=failure.exhausted,
                             retry_after_seconds=failure.retry_after, message=str(e)[:300])
            raise failure from e
        return text + TRUNCATED_NOTICE if truncated else text

    def _log_usage(self, model: str, input_tokens, output_tokens) -> None:
        entry = {"seat": self.model_id, "model": model,
                 "input_tokens": input_tokens or 0, "output_tokens": output_tokens or 0}
        if self.model_id in spend_ceilings():
            import pricing
            _add_spend(self.model_id, pricing.cost_of([entry]) or 0.0)
        for log in _USAGE_LOGS.get():
            log.append(entry)

    def _record(self, **info) -> None:
        RATE_LIMITS[self.model_id] = {
            "model_id": self.model_id,
            "model_name": self.name,
            "as_of": time.time(),
            "exhausted": False,
            **info,
        }

    async def _mock(self, system: str, user: str) -> str:
        await asyncio.sleep(0.3)
        preview = user.strip().replace("\n", " ")[:120]
        return (
            f"[MOCK-{self.name}] API 키가 설정되지 않아 실제 응답 대신 "
            f"모의 응답을 반환합니다. 받은 프롬프트 요약: \"{preview}...\""
        )

    async def _claude(self, system, user, tools, max_tokens):
        from anthropic import AsyncAnthropic

        # Streaming keeps long, high-effort reasoning runs clear of HTTP timeouts.
        client = AsyncAnthropic()
        params = dict(
            model=self.api_model(),
            max_tokens=max_tokens,
            system=system,
            thinking={"type": "adaptive"},
            output_config={"effort": self._effort or os.getenv("CLAUDE_EFFORT", "high")},
            # If a safety classifier declines (rare for math), the API reruns the
            # request on Anthropic's recommended fallback model instead of failing.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if tools:
            params["tools"] = [{"type": "code_execution_20260521", "name": "code_execution"}]
        messages = [{"role": "user", "content": user}]
        used_in = used_out = 0
        for _ in range(MAX_PAUSE_CONTINUATIONS + 1):
            async with client.beta.messages.stream(messages=messages, **params) as stream:
                resp = await stream.get_final_message()
            used_in += resp.usage.input_tokens
            used_out += resp.usage.output_tokens
            if resp.stop_reason != "pause_turn":
                break
            # Server-side tool loop hit its iteration limit; resend to resume.
            messages = [messages[0], {"role": "assistant", "content": resp.content}]
        self._record(used_tokens=used_in + used_out)
        self._log_usage(params["model"], used_in, used_out)
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude가 요청을 거절했습니다 (fallback 모델 포함).")
        text = "\n".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        return text, resp.stop_reason == "max_tokens"

    async def _gpt(self, system, user, tools, max_tokens):
        from openai import AsyncOpenAI

        # Non-streaming requests: the SDK's default 10-minute timeout would cut
        # long reasoning short, so let the outer call_timeout() be the limit.
        timeout = call_timeout()
        # A paid OpenAI key gets the flagship reasoning model through the
        # Responses API (needed for the code tool). Groq's free gpt-oss remains
        # as the fallback when only a Groq key is configured.
        if self.gpt_backend == "openai":
            client = AsyncOpenAI(timeout=timeout, max_retries=1)
            params = dict(
                model=self.api_model(),
                instructions=system,
                input=user,
                reasoning={"effort": self._effort or os.getenv("OPENAI_REASONING_EFFORT", "medium")},
                max_output_tokens=max_tokens,
            )
            if tools:
                params["tools"] = [{"type": "code_interpreter", "container": {"type": "auto"}}]
            raw = await client.responses.with_raw_response.create(**params)
            resp = raw.parse()
            output, truncated = resp.output_text, getattr(resp, "status", None) == "incomplete"
            u = getattr(resp, "usage", None)
            self._log_usage(params["model"], getattr(u, "input_tokens", None), getattr(u, "output_tokens", None))
        else:
            client = AsyncOpenAI(
                api_key=os.getenv("GROQ_API_KEY"),
                base_url="https://api.groq.com/openai/v1",
                timeout=timeout,
            )
            model = self.api_model()
            raw = await client.chat.completions.with_raw_response.create(
                model=model,
                max_completion_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            resp = raw.parse()
            choice = resp.choices[0]
            output, truncated = choice.message.content, choice.finish_reason == "length"
            u = getattr(resp, "usage", None)
            self._log_usage(model, getattr(u, "prompt_tokens", None), getattr(u, "completion_tokens", None))
        h = raw.headers

        def as_int(name):
            try:
                return int(h.get(name))
            except (TypeError, ValueError):
                return None

        self._record(
            used_tokens=getattr(u, "total_tokens", None),
            remaining_tokens=as_int("x-ratelimit-remaining-tokens"),
            limit_tokens=as_int("x-ratelimit-limit-tokens"),
            reset_tokens_seconds=_parse_duration(h.get("x-ratelimit-reset-tokens")),
            remaining_requests=as_int("x-ratelimit-remaining-requests"),
            limit_requests=as_int("x-ratelimit-limit-requests"),
            reset_requests_seconds=_parse_duration(h.get("x-ratelimit-reset-requests")),
        )
        return output, truncated

    async def _math(self, system, user, tools, max_tokens):
        """User-configured OpenAI-compatible server; no provider keys are forwarded."""
        from openai import AsyncOpenAI

        model = self.api_model()
        async with AsyncOpenAI(
            base_url=os.environ["MATH_MODEL_BASE_URL"],
            api_key=os.getenv("MATH_MODEL_API_KEY") or "local-no-key",
            timeout=call_timeout(),
            max_retries=0,
        ) as client:
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens,
                **sampling_options(),
            )
        choice = response.choices[0]
        if not choice.message.content:
            raise ValueError("수학 모델이 빈 응답을 반환했습니다.")
        u = getattr(response, "usage", None)
        self._record(used_tokens=getattr(u, "total_tokens", None))
        self._log_usage(model, getattr(u, "prompt_tokens", None),
                        getattr(u, "completion_tokens", None))
        return choice.message.content, getattr(choice, "finish_reason", None) == "length"

    async def _gemini(self, system, user, tools, max_tokens):
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"))
        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=max_tokens,
            thinking_config=types.ThinkingConfig(
                thinking_level=self._effort or os.getenv("GEMINI_THINKING_LEVEL", "high")
            ),
            tools=[types.Tool(code_execution=types.ToolCodeExecution())] if tools else None,
        )
        model = self.api_model()
        resp = await client.aio.models.generate_content(model=model, contents=user, config=config)
        # Gemini exposes no remaining-quota headers, only what this call used.
        usage = getattr(resp, "usage_metadata", None)
        self._record(used_tokens=getattr(usage, "total_token_count", None))
        n = lambda field: getattr(usage, field, None) or 0  # noqa: E731
        self._log_usage(model, n("prompt_token_count") + n("tool_use_prompt_token_count"),
                        n("candidates_token_count") + n("thoughts_token_count"))
        if not resp.text:
            raise ValueError("Gemini가 빈 응답을 반환했습니다.")
        candidates = getattr(resp, "candidates", None) or []
        reason = getattr(candidates[0], "finish_reason", None) if candidates else None
        return resp.text, str(getattr(reason, "name", reason)) == "MAX_TOKENS"


def get_clients() -> dict[str, ModelClient]:
    # Only models with an API key join the council. With no keys at all,
    # fall back to every model in mock mode so the flow is still testable.
    clients = {mid: ModelClient(mid) for mid in MODEL_NAMES}
    live = {mid: c for mid, c in clients.items() if not c.is_mock}
    # An unconfigured custom model is not advertised, even in demo mode.
    return live or {mid: client for mid, client in clients.items() if mid != "math"}


READER_SEATS = {"claude-": "claude", "gemini-": "gemini", "gpt-": "gpt"}


# Cheaper reading models per seat family; a family without one reads with its own seat ("").
CHEAP_READERS = {"claude": "claude-opus-5-5"}


def cheap_reader(seat: str) -> str:
    return CHEAP_READERS.get(seat, "")


def reader_client(api_model: str, effort: str = "low") -> "ModelClient":
    """A client for bulk reading (papers, abstracts) on a cheaper model than the
    planner's. The seat follows the model name, so it uses that provider's key."""
    seat = next((s for prefix, s in READER_SEATS.items() if api_model.startswith(prefix)), None)
    if seat is None:
        raise ValueError(f"읽기 모델을 알 수 없습니다: {api_model}")
    return ModelClient(seat, api_model=api_model, effort=effort)
