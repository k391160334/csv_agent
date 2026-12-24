from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass

import httpx
from pydantic import ValidationError

from . import prompts


class ModelError(RuntimeError):
    def __init__(self, message, presented=False):
        super().__init__(message)
        self.presented = presented


class BudgetExhausted(ModelError):
    pass


class ResponseRejected(ModelError):
    """The server answered but the response failed a local contract check."""


class OutputTruncated(ResponseRejected):
    """The server ran out of output tokens. Discard the whole response."""


def rejection_reason(error):
    # Only static explanations go into the application trace or back to the model.
    if isinstance(error, ModelError):
        return "The model server did not return a usable response."
    if isinstance(error, ValidationError):
        return "The response does not satisfy the required schema or argument types."
    if isinstance(error, json.JSONDecodeError):
        return "The response is not a complete JSON document."
    reasons = {
        "request quote/Unicode offsets do not match the request":
            "The quoted text must equal user_request[start:end] with Unicode offsets and an exclusive end.",
        "only the registered input handle is available":
            "inspect_csv accepts only the handle input.",
        "unknown or duplicate evidence reference":
            "Use each existing evidence ID at most once.",
        "model output did not finish normally":
            "The response was incomplete. Return a shorter complete object.",
        "duplicate JSON key": "Every JSON key must be unique.",
        "nonfinite JSON number": "Nonfinite numbers are not allowed in JSON.",
    }
    return reasons.get(str(error), "The response failed a local check of the JSON, references, or arguments.")


@dataclass
class ModelReply:
    content: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    finished: bool = True
    limited: bool = False


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def nonfinite(value):
        raise ValueError("nonfinite JSON number")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite)


class OpenAICompatibleAdapter:
    def __init__(self, config):
        self.config = config

    def complete(self, system, payload, response_model, timeout, max_tokens):
        deadline = time.monotonic() + timeout
        body = {"model": self.config.model_id,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                "max_tokens": max_tokens, **self.config.generation_parameters}
        if self.config.structured_output == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": response_model.__name__, "strict": True, "schema": response_model.model_json_schema()}}
        else:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        secret = os.environ.get(self.config.api_key_env)
        if secret:
            headers["Authorization"] = "Bearer " + secret
        received = False
        try:
            with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
                with client.stream("POST", self.config.base_url.rstrip("/") + "/chat/completions", json=body, headers=headers) as response:
                    if response.status_code != 200:
                        raise ModelError(f"model HTTP status {response.status_code}")
                    received = True
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        if time.monotonic() > deadline:
                            raise ModelError("model response exceeded the request deadline")
                        content.extend(chunk)
                        if len(content) > max(1048576, max_tokens * 32):
                            raise ModelError("model HTTP response exceeds size limit")
            data = strict_json(content.decode("utf-8"))
            choice = data["choices"][0]
            normal_finish = choice.get("finish_reason") in {"stop", None}
            message = choice["message"]["content"]
            if not isinstance(message, str):
                raise ModelError("model response content must be text")
            usage = data.get("usage") or {}
            incoming, outgoing = usage.get("prompt_tokens"), usage.get("completion_tokens")
            for value in (incoming, outgoing):
                if value is not None and (type(value) is not int or value < 0):
                    raise ModelError("invalid token usage")
            return ModelReply(message, incoming, outgoing, normal_finish, choice.get("finish_reason") == "length")
        except ModelError as error:
            error.presented = error.presented or received
            raise
        except (httpx.HTTPError, UnicodeError, ValueError, KeyError, IndexError, TypeError) as error:
            raise ModelError(f"model transport/response error ({type(error).__name__})", presented=received) from None


class TokenCounter:
    def __init__(self, path=None):
        self.tokenizer = None
        self.method = "conservative_estimate_ascii_div3_utf8_div2_plus256"
        if path:
            try:
                from pathlib import Path
                from tokenizers import Tokenizer
                target = Path(path)
                self.tokenizer = Tokenizer.from_file(str(target / "tokenizer.json" if target.is_dir() else target))
                self.method = "local_tokenizer_serialized_payload_plus256"
            except Exception as error:
                # Tokenizer failure is explicitly recorded; no remote model code is loaded.
                self.method += f"_tokenizer_unavailable_{type(error).__name__}"

    def count(self, text):
        if self.tokenizer is not None:
            return len(self.tokenizer.encode(text, add_special_tokens=False).ids) + 256
        ascii_count = sum(ord(c) < 128 for c in text)
        nonascii = sum(len(c.encode("utf-8")) for c in text if ord(c) >= 128)
        return math.ceil(ascii_count / 3 + nonascii / 2) + 256


class ModelSession:
    def __init__(self, config, adapter=None, started=None, trace=None):
        self.config = config
        self.adapter = adapter if adapter is not None else OpenAICompatibleAdapter(config.model)
        self.started = time.monotonic() if started is None else started
        self.counter = TokenCounter(config.model.tokenizer_path)
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.usage_known = True
        self.trace = trace if trace is not None else []
        self.last_request_presented = False

    @property
    def remaining_seconds(self):
        limit = self.config.budget.max_elapsed_seconds
        return math.inf if limit is None else limit - (time.monotonic() - self.started)

    def system(self, role):
        policy = self.config.model.system_policy
        return prompts.ROLES[role] + ("\n" + policy if policy else "")

    def size(self, role, payload, response_model):
        return self.counter.count(json.dumps({"system": self.system(role), "payload": payload,
                                              "response_schema": response_model.model_json_schema()}, ensure_ascii=False))

    def fits(self, role, payload, response_model):
        return self.size(role, payload, response_model) <= self.config.budget.max_prompt_tokens_per_call

    def call(self, role, payload, response_model, validate=None):
        self.last_request_presented = False
        original = payload
        last_error = "invalid model response"
        for attempt in range(self.config.budget.max_response_retries + 1):
            if self.calls >= self.config.budget.max_llm_calls or self.remaining_seconds <= 0:
                raise BudgetExhausted("model call or elapsed-time budget exhausted")
            if not self.fits(role, payload, response_model):
                raise BudgetExhausted("prompt exceeds per-call token budget")
            self.calls += 1
            began = time.monotonic()
            self.trace.append({"event": "model_request", "role": role, "attempt": attempt,
                               "prompt_version": prompts.VERSION, "estimated_prompt_tokens": self.size(role, payload, response_model)})
            try:
                reply = self.adapter.complete(self.system(role), payload, response_model,
                                              timeout=min(self.config.model.request_timeout_seconds, self.remaining_seconds),
                                              max_tokens=self.config.budget.max_output_tokens_per_call)
                self.last_request_presented = True
                self.trace.append({"event": "model_usage", "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens})
                if reply.input_tokens is None or reply.output_tokens is None:
                    self.usage_known = False
                else:
                    self.input_tokens += reply.input_tokens
                    self.output_tokens += reply.output_tokens
                if not reply.finished:
                    if role == "batch" and (reply.limited or reply.output_tokens == self.config.budget.max_output_tokens_per_call):
                        raise OutputTruncated("Output token limit reached. Discarding incomplete block.", presented=True)
                    raise ValueError("model output did not finish normally")
                if reply.input_tokens is not None and reply.input_tokens > self.config.budget.max_prompt_tokens_per_call:
                    raise ValueError("input exceeded prompt-token budget")
                if reply.output_tokens is not None and reply.output_tokens > self.config.budget.max_output_tokens_per_call:
                    raise ValueError("response exceeded output-token budget")
                if self.counter.count(reply.content) - 256 > self.config.budget.max_output_tokens_per_call:
                    raise ValueError("model content exceeds the tokenizer/estimated output-token budget")
                result = response_model.model_validate(strict_json(reply.content))
                if validate:
                    validate(result)
                if self.remaining_seconds < 0:
                    raise BudgetExhausted("model response arrived after analysis deadline")
                self.trace.append({"event": "model_response", "role": role, "valid": True, "elapsed_seconds": time.monotonic() - began})
                return result
            except OutputTruncated as exc:
                self.trace.append({"event": "model_response", "role": role, "valid": False,
                                   "error_type": type(exc).__name__, "reason": str(exc),
                                   "elapsed_seconds": time.monotonic() - began})
                raise
            except BudgetExhausted:
                self.trace.append({"event": "model_response", "role": role, "valid": False,
                                   "error_type": "BudgetExhausted", "reason": "Analysis deadline exceeded.",
                                   "elapsed_seconds": time.monotonic() - began})
                raise
            except (ModelError, ValueError, ValidationError, TypeError, KeyError, TimeoutError) as error:
                if isinstance(error, ModelError):
                    self.usage_known = False
                    self.last_request_presented = self.last_request_presented or error.presented
                last_error = type(error).__name__
                reason = rejection_reason(error)
                self.trace.append({"event": "model_response", "role": role, "valid": False, "error_type": last_error,
                                   "reason": reason, "elapsed_seconds": time.monotonic() - began})
                if self.remaining_seconds <= 0:
                    raise BudgetExhausted("Analysis deadline reached while waiting for the model.") from None
                if not isinstance(error, ModelError) and (
                    not self.config.budget.retry_rejected_response or attempt == self.config.budget.max_response_retries
                ):
                    raise ResponseRejected(reason, presented=True) from None
                payload = {**original, "validation_feedback": "Previous response rejected: " + reason}
        raise ModelError("model transport failed after bounded retries: " + last_error)
