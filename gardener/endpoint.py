"""Claude Code pointed at an Anthropic-compatible endpoint, with no wrapper script.

Claude Code talks to whatever serves the Anthropic Messages API at
`ANTHROPIC_BASE_URL`: the Anthropic API itself, a self-hosted model server
with a built-in `/v1/messages` route (llama.cpp's `llama-server`, for one),
or a translating proxy in front of an OpenAI-style backend (LiteLLM, say).
An `AnthropicEndpoint` is what gardener needs to run Claude Code against
one: the URL, the *name* of the environment variable that holds its key,
the model ids, and the context window. `dispatch.run_claude` turns it into
the child's environment with `child_env`; the routing package's
`anthropic-endpoint` provider kind builds it from `routing.json`.

Two rules here are load-bearing:

- **The key is never stored, only named.** It is read from the operator's
  environment when the child is started and goes nowhere else: not into
  this value (whose repr, a `HarnessConfig`, a run record or an error
  message would otherwise carry it), not into argv. Error messages name
  the variable, never its contents.
- **The subscription login is never used by accident.** Claude Code
  prefers `ANTHROPIC_AUTH_TOKEN`, then `ANTHROPIC_API_KEY`, over a helper
  or an OAuth login, and without one of them it would fall back to the
  operator's Claude subscription and send that login to the configured
  URL. So a missing key is a refusal (`readiness_problem`, and `child_env`
  raises), and every inherited `ANTHROPIC_*` variable and every other way
  of selecting credentials or a cloud provider is dropped from the child's
  environment before gardener sets its own.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping, Optional
from urllib.parse import urlsplit

#: `auth_header` values: how the key is sent, i.e. which variable Claude Code reads it from.
AUTH_HEADERS = {
    "x-api-key": "ANTHROPIC_API_KEY",      # `x-api-key: <key>`, what the Anthropic API expects
    "bearer": "ANTHROPIC_AUTH_TOKEN",      # `Authorization: Bearer <key>`, what most proxies expect
}
DEFAULT_AUTH_HEADER = "x-api-key"

#: Inherited variables that would pick other credentials or another backend, or override what
#: gardener sets, besides every `ANTHROPIC_*` one. Dropped from the child's environment.
INHERITED_DROPPED = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
})

#: Claude Code's model-alias variables. Each is set to the endpoint's model so that no request
#: asks it for a Claude model id it doesn't serve (the "haiku" ones to `small_model` if given).
MAIN_MODEL_VARS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                   "CLAUDE_CODE_SUBAGENT_MODEL")
SMALL_MODEL_VARS = ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")

#: Claude Code retries a failed request itself, a rejected key included: against a stub endpoint
#: answering 401, Claude Code 2.1 made 11 requests over about three minutes before giving up with
#: "Invalid API key". An endpoint run sets a small retry count instead, so a rejected key fails in
#: seconds and routing can escalate (`dispatch.endpoint_key_rejected`); a brief blip is still
#: retried. A value the operator sets in gardener's own environment is kept.
MAX_RETRIES_VAR = "CLAUDE_CODE_MAX_RETRIES"
DEFAULT_MAX_RETRIES = 2

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def base_url_problem(url) -> Optional[str]:
    """Why `url` can't be an endpoint's base URL, or None. Claude Code appends `/v1/messages`
    itself, so a URL ending in `/v1` is refused rather than silently doubled."""
    if not isinstance(url, str) or not url:
        return "base_url must be a non-empty string"
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        return "base_url is not a valid URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "base_url must be an http:// or https:// URL with a host"
    if parts.username is not None or parts.password is not None:
        return "base_url must not carry credentials (name the key's variable in api_key_env)"
    if parts.query or parts.fragment:
        return "base_url must not have a query string or fragment"
    if parts.path.rstrip("/").endswith("/v1"):
        return "base_url must not end in /v1: Claude Code adds /v1/messages itself"
    return None


def env_name_problem(name) -> Optional[str]:
    """Why `name` can't be `api_key_env`, or None. It is a variable's *name*: anything else
    (a key pasted in by mistake, say) is refused, and the message doesn't repeat it."""
    if not isinstance(name, str) or not _ENV_NAME_RE.match(name):
        return "api_key_env must be the NAME of an environment variable (letters, digits, _), not a key"
    return None


@dataclass(frozen=True)
class AnthropicEndpoint:
    base_url: str
    api_key_env: str
    auth_header: str = DEFAULT_AUTH_HEADER
    model: Optional[str] = None
    small_model: Optional[str] = None
    context_tokens: Optional[int] = None

    def describe(self) -> str:
        """For logs and errors: where it points, never the key."""
        return f"{self.base_url} (key from ${self.api_key_env})"

    def readiness_problem(self, env: Optional[Mapping] = None) -> Optional[str]:
        """Why a run can't start on this endpoint right now, or None."""
        env = os.environ if env is None else env
        problem = base_url_problem(self.base_url) or env_name_problem(self.api_key_env)
        if problem:
            return problem
        if self.auth_header not in AUTH_HEADERS:
            return f"auth_header must be one of {sorted(AUTH_HEADERS)}"
        if not (env.get(self.api_key_env) or "").strip():
            return (f"${self.api_key_env} is not set: the endpoint {self.base_url} needs a key, and "
                    "without one Claude Code would fall back to the subscription login")
        return None

    def child_env(self, env: Optional[Mapping] = None) -> dict:
        """The environment to start Claude Code with: `env` (default: gardener's own) minus
        anything that selects other credentials, a cloud provider or another model, plus this
        endpoint's settings. Raises ValueError (naming the variable only) when the key is missing."""
        env = os.environ if env is None else env
        problem = self.readiness_problem(env)
        if problem:
            raise ValueError(problem)
        child = {k: v for k, v in env.items()
                 if not k.startswith("ANTHROPIC_") and k not in INHERITED_DROPPED}
        child["ANTHROPIC_BASE_URL"] = self.base_url
        child[AUTH_HEADERS[self.auth_header]] = env[self.api_key_env].strip()
        if self.model:
            for var in MAIN_MODEL_VARS:
                child[var] = self.model
        small = self.small_model or self.model
        if small:
            for var in SMALL_MODEL_VARS:
                child[var] = small
        child.setdefault(MAX_RETRIES_VAR, str(DEFAULT_MAX_RETRIES))
        if self.context_tokens:
            # Claude Code reads it for a model id it doesn't recognise, which is every
            # self-hosted one; it would otherwise guess the window and compact at the wrong time.
            child["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(int(self.context_tokens))
        return child
