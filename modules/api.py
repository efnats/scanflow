"""Shared AI API client for Claude and OpenAI."""

import os
import sys
import time

import requests


DEFAULT_MODELS = {
    "claude": "claude-opus-5-5",
    "openai": "gpt-4o",
    "ollama": None,
}

ENV_KEYS = {
    "claude": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "ollama": "OLLAMA_API_KEY",
}

MAX_RETRIES = 5


def get_api_key(provider, config):
    """Get API key: environment variable first, then config file."""
    env_var = ENV_KEYS[provider]
    key = os.environ.get(env_var)
    if key:
        return key
    if config.has_option(provider, "api_key"):
        return config.get(provider, "api_key")
    if provider == "ollama":
        return None
    raise ValueError(
        f"No API key found for '{provider}'. "
        f"Set {env_var} or add api_key to [{provider}] in the config file."
    )


def api_request_with_retry(method, url, **kwargs):
    """Send an HTTP request with retry on 429 rate limit errors."""
    for attempt in range(MAX_RETRIES):
        resp = method(url, **kwargs)
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        retry_after = resp.headers.get("retry-after")
        if retry_after:
            wait = int(retry_after)
        else:
            wait = 2 ** (attempt + 1)
        print(f"  Rate limited, waiting {wait}s... (attempt {attempt + 1}/{MAX_RETRIES})",
              file=sys.stderr)
        time.sleep(wait)
    resp.raise_for_status()
    return resp


def ask_ai(prompt, config):
    """Send a prompt to the configured AI provider and return the response text."""
    provider = config.get("general", "provider")
    if provider == "claude":
        return _call_claude(prompt, config)
    elif provider == "openai":
        return _call_openai(prompt, config)
    elif provider == "ollama":
        return _call_ollama(prompt, config)
    else:
        raise ValueError(f"Unknown provider '{provider}'")


# Models that reject output_config.effort, and models that accept server-side fallbacks
_NO_EFFORT_MODELS = ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-3")
_FALLBACK_MODELS = ("claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2")


def _call_claude(prompt, config):
    """Send prompt to Claude API."""
    api_key = get_api_key("claude", config)
    model = DEFAULT_MODELS["claude"]
    if config.has_option("general", "model"):
        model = config.get("general", "model")

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": model,
        # Thinking counts towards max_tokens on current models; leave room so the answer is not cut off
        "max_tokens": 16000,
        "messages": [
            {"role": "user", "content": prompt}
        ],
    }
    # A filename needs little reasoning: keep effort low where the model supports the setting
    if not model.startswith(_NO_EFFORT_MODELS):
        body["output_config"] = {"effort": "low"}
    # If a safety classifier declines, let the API retry on its default fallback model
    if model.startswith(_FALLBACK_MODELS):
        headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
        body["fallbacks"] = "default"

    resp = api_request_with_retry(
        requests.post,
        "https://api.anthropic.com/v1/messages",
        headers=headers,
        json=body,
        timeout=180,
    )
    data = resp.json()
    if data.get("stop_reason") == "refusal":
        category = (data.get("stop_details") or {}).get("category")
        raise ValueError(f"Claude declined the request (category: {category})")
    # Current models think before answering: the reply can start with thinking blocks,
    # so collect the text blocks instead of reading content[0].
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not text:
        raise ValueError(f"Claude returned no text (stop_reason: {data.get('stop_reason')})")
    return text


def _call_openai(prompt, config):
    """Send prompt to OpenAI API."""
    api_key = get_api_key("openai", config)
    model = DEFAULT_MODELS["openai"]
    if config.has_option("general", "model"):
        model = config.get("general", "model")

    resp = api_request_with_retry(
        requests.post,
        "https://api.openai.com/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 1024,
            "messages": [
                {"role": "user", "content": prompt}
            ],
        },
        timeout=30,
    )
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def _get_ollama_instances(config):
    """Collect and return Ollama instances sorted by priority (lowest first)."""
    instances = []
    for section in config.sections():
        if section.startswith("ollama:"):
            name = section.split(":", 1)[1]
            if not config.has_option(section, "model"):
                continue
            instances.append({
                "name": name,
                "url": config.get(section, "url", fallback="http://localhost:11434"),
                "model": config.get(section, "model"),
                "api_key": config.get(section, "api_key", fallback=None),
                "priority": config.getint(section, "priority", fallback=100),
            })
    # Legacy [ollama] section (backwards compatible)
    if config.has_section("ollama") and config.has_option("ollama", "model"):
        instances.append({
            "name": "default",
            "url": config.get("ollama", "url", fallback="http://localhost:11434"),
            "model": config.get("ollama", "model"),
            "api_key": config.get("ollama", "api_key", fallback=None),
            "priority": config.getint("ollama", "priority", fallback=100),
        })
    if not instances:
        raise ValueError("No Ollama instances configured. Add [ollama:name] sections with model = ...")
    instances.sort(key=lambda x: x["priority"])
    return instances


def _send_to_ollama(inst, prompt):
    """Send a prompt to a specific Ollama instance. Returns response text."""
    headers = {"Content-Type": "application/json"}
    if inst["api_key"]:
        headers["Authorization"] = f"Bearer {inst['api_key']}"
    resp = api_request_with_retry(
        requests.post,
        f"{inst['url'].rstrip('/')}/v1/chat/completions",
        headers=headers,
        json={
            "model": inst["model"],
            "messages": [
                {"role": "user", "content": prompt}
            ],
        },
        timeout=120,
    )
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def _call_ollama_priority(instances):
    """Try instances strictly by priority, failover on connection errors."""
    errors = []
    for inst in instances:
        try:
            requests.get(f"{inst['url'].rstrip('/')}/api/ps", timeout=2)
            return inst
        except (requests.ConnectionError, requests.Timeout):
            errors.append(inst["name"])
    raise ConnectionError(
        f"All Ollama instances unreachable: "
        + ", ".join(f"{i['name']} ({i['url']})" for i in instances)
    )


def _call_ollama_idle(instances):
    """Pick the highest-priority idle server based on response time.

    A loaded model in VRAM does not mean busy - Ollama caches models after use.
    We consider a server 'idle' if it responds quickly to a status check,
    and 'busy' only if it's unreachable or very slow to respond.
    """
    idle = []
    busy = []
    for inst in instances:
        try:
            resp = requests.get(f"{inst['url'].rstrip('/')}/api/ps", timeout=2)
            if resp.status_code == 200:
                models = resp.json().get("models", [])
                if len(models) == 0:
                    idle.append(inst)
                else:
                    # Model loaded but may not be actively processing
                    # Treat as available but prefer truly idle servers
                    busy.append(inst)
        except (requests.ConnectionError, requests.Timeout):
            pass

    if busy:
        inst = busy[0]
        print(f"  Using ollama '{inst['name']}' (model cached)", file=sys.stderr)
        return inst
    if idle:
        inst = idle[0]
        print(f"  Using ollama '{inst['name']}' (idle)", file=sys.stderr)
        return inst
    raise ConnectionError(
        f"All Ollama instances unreachable: "
        + ", ".join(f"{i['name']} ({i['url']})" for i in instances)
    )


def _call_ollama(prompt, config):
    """Send prompt to Ollama API with configurable server selection.

    Selection mode is set via [general] ollama_mode (default: idle).
    - priority: strict priority order, failover only on connection errors
    - idle: prefer idle servers, fall back to highest-priority busy server
    """
    instances = _get_ollama_instances(config)
    mode = config.get("general", "ollama_mode", fallback="idle")

    if mode == "priority":
        inst = _call_ollama_priority(instances)
        print(f"  Using ollama '{inst['name']}' (priority)", file=sys.stderr)
    elif mode == "idle":
        inst = _call_ollama_idle(instances)
    else:
        raise ValueError(f"Unknown ollama_mode '{mode}' (use 'priority' or 'idle')")

    return _send_to_ollama(inst, prompt)
