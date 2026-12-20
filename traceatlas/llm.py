"""Provider-agnostic, zero-dependency LLM client for hybrid evidence research."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# Approximate list pricing in USD per 1M tokens (input, output).
MODEL_PRICING: dict[str, tuple[float, float]] = {
    'gpt-4o-mini': (0.15, 0.60),
    'gpt-4o': (2.50, 10.00),
    'gpt-4.1-mini': (0.40, 1.60),
    'gpt-4.1': (2.00, 8.00),
    'claude-3-5-haiku-latest': (0.80, 4.00),
    'claude-sonnet-4-20250514': (3.00, 15.00),
    'claude-3-7-sonnet-latest': (3.00, 15.00),
    'gemini-2.5-flash': (0.30, 2.50),
    'gemini-2.5-pro': (1.25, 10.00),
    'google/gemini-2.5-flash': (0.30, 2.50),
    'google/gemini-2.5-flash-lite': (0.10, 0.40),
    'google/gemini-2.0-flash-001': (0.10, 0.40),
    'google/gemini-3-flash-preview': (0.50, 3.00),
    'google/gemini-3.1-flash-lite': (0.25, 1.50),
    'anthropic/claude-haiku-4.5': (1.00, 5.00),
    'anthropic/claude-haiku-5.5': (0.10, 0.50),
    'anthropic/claude-3.5-haiku': (0.80, 4.00),
    'openai/gpt-4o-mini': (0.15, 0.60),
    'openai/gpt-4.1-mini': (0.40, 1.60),
    'deepseek/deepseek-chat': (0.27, 1.10),
    'deepseek/deepseek-chat-v3.1': (0.25, 0.95),
    'deepseek/deepseek-v3.2': (0.26, 0.38),
}

DEFAULT_MODELS: dict[str, str] = {
    'openai': 'gpt-4o-mini',
    'anthropic': 'claude-3-5-haiku-latest',
    'gemini': 'gemini-2.5-flash',
    'openrouter': 'google/gemini-3.1-flash-lite',
    'ollama': 'llama3.2',
    'openai_compatible': 'gpt-4o-mini',
}

USER_AGENT = 'TraceAtlas/0.7 (+https://github.com/tanish19078/traceatlas)'


class LLMError(RuntimeError):
    """Typed LLM transport/protocol error without leaking secrets."""


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    model: str
    api_key: str = ''
    base_url: str = ''


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    model: str = ''
    provider: str = ''


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int, provider: str = '') -> float:
    if provider == 'ollama':
        return 0.0
    rates = MODEL_PRICING.get(model)
    if rates is None:
        # Match suffix for provider-prefixed OpenRouter IDs.
        short = model.split('/', 1)[-1]
        rates = MODEL_PRICING.get(short)
    if rates is None:
        return 0.0
    in_rate, out_rate = rates
    return round((prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0, 6)


def resolve_llm_config(provider: str = 'auto', model: str | None = None) -> LLMConfig | None:
    """Resolve an LLM provider config from explicit flags and environment variables."""
    chosen = (provider or 'auto').strip().casefold()
    if chosen in ('none', 'off', 'disabled'):
        return None

    env_provider = os.environ.get('TRACEATLAS_LLM_PROVIDER', '').strip().casefold()
    env_model = os.environ.get('TRACEATLAS_LLM_MODEL', '').strip() or None
    if chosen == 'auto' and env_provider:
        if env_provider in ('none', 'off', 'disabled'):
            return None
        chosen = env_provider

    selected_model = model or env_model

    if chosen == 'auto':
        if os.environ.get('OPENAI_API_KEY', '').strip():
            chosen = 'openai'
        elif os.environ.get('ANTHROPIC_API_KEY', '').strip():
            chosen = 'anthropic'
        elif (os.environ.get('GEMINI_API_KEY', '').strip() or os.environ.get('GOOGLE_API_KEY', '').strip()):
            chosen = 'gemini'
        elif os.environ.get('OPENROUTER_API_KEY', '').strip():
            chosen = 'openrouter'
        elif os.environ.get('TRACEATLAS_LLM_BASE_URL', '').strip():
            chosen = 'openai_compatible'
        else:
            return None

    if chosen == 'openai':
        key = os.environ.get('OPENAI_API_KEY', '').strip()
        if not key:
            return None
        base = os.environ.get('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/')
        return LLMConfig(provider='openai', model=selected_model or DEFAULT_MODELS['openai'], api_key=key, base_url=base)

    if chosen == 'anthropic':
        key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
        if not key:
            return None
        base = os.environ.get('ANTHROPIC_BASE_URL', 'https://api.anthropic.com').rstrip('/')
        return LLMConfig(provider='anthropic', model=selected_model or DEFAULT_MODELS['anthropic'], api_key=key, base_url=base)

    if chosen == 'gemini':
        key = (os.environ.get('GEMINI_API_KEY', '') or os.environ.get('GOOGLE_API_KEY', '')).strip()
        if not key:
            return None
        base = os.environ.get('GEMINI_BASE_URL', 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
        return LLMConfig(provider='gemini', model=selected_model or DEFAULT_MODELS['gemini'], api_key=key, base_url=base)

    if chosen == 'openrouter':
        key = os.environ.get('OPENROUTER_API_KEY', '').strip()
        if not key:
            return None
        base = os.environ.get('OPENROUTER_BASE_URL', 'https://openrouter.ai/api/v1').rstrip('/')
        return LLMConfig(provider='openrouter', model=selected_model or DEFAULT_MODELS['openrouter'], api_key=key, base_url=base)

    if chosen == 'ollama':
        host = os.environ.get('OLLAMA_HOST', 'http://localhost:11434').rstrip('/')
        base = host if host.endswith('/v1') else host + '/v1'
        return LLMConfig(provider='ollama', model=selected_model or DEFAULT_MODELS['ollama'], api_key='', base_url=base)

    if chosen == 'openai_compatible':
        base = os.environ.get('TRACEATLAS_LLM_BASE_URL', '').rstrip('/')
        if not base:
            return None
        key = os.environ.get('TRACEATLAS_LLM_API_KEY', '').strip()
        return LLMConfig(
            provider='openai_compatible',
            model=selected_model or DEFAULT_MODELS['openai_compatible'],
            api_key=key,
            base_url=base,
        )

    raise ValueError(f'unknown_llm_provider:{chosen}')


def _default_transport(url: str, headers: dict[str, str], payload: dict, timeout: float) -> tuple[int, bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(4_000_000)
    except urllib.error.HTTPError as exc:
        err_body = exc.read(65536) if exc.fp else b''
        return exc.code, err_body


def _parse_json_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {'value': parsed}
        except json.JSONDecodeError:
            return {}
    return {}


class LLMClient:
    """Unified chat + tool-calling client across OpenAI, Anthropic, Gemini, OpenRouter, and Ollama."""

    def __init__(self, config: LLMConfig, transport=None, max_retries: int = 2):
        self.config = config
        self.transport = transport or _default_transport
        self.max_retries = max_retries

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        timeout: float = 45.0,
    ) -> LLMResponse:
        provider = self.config.provider
        if provider == 'anthropic':
            url, headers, payload = self._build_anthropic(messages, tools, temperature, max_tokens)
            parser = self._parse_anthropic
        elif provider == 'gemini':
            url, headers, payload = self._build_gemini(messages, tools, temperature, max_tokens)
            parser = self._parse_gemini
        else:
            url, headers, payload = self._build_openai_style(messages, tools, temperature, max_tokens)
            parser = self._parse_openai_style

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                status, raw_body = self.transport(url, headers, payload, timeout)
            except (OSError, TimeoutError, urllib.error.URLError) as exc:
                last_err = LLMError(f'llm_network_error:{type(exc).__name__}')
                if attempt < self.max_retries:
                    time.sleep(min(4.0, 0.75 * (2 ** attempt)))
                    continue
                raise last_err from exc
            if status in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                time.sleep(min(6.0, 1.0 * (2 ** attempt)))
                continue
            if status == 402 and b'in-flight' in raw_body.lower() and attempt < self.max_retries:
                time.sleep(min(8.0, 2.0 * (2 ** attempt)))
                continue
            if status != 200:
                detail = ''
                try:
                    err_obj = json.loads(raw_body.decode('utf-8', errors='replace'))
                    if isinstance(err_obj, dict):
                        err_inner = err_obj.get('error')
                        if isinstance(err_inner, dict):
                            detail = str(err_inner.get('message', ''))[:160]
                        elif isinstance(err_inner, str):
                            detail = err_inner[:160]
                except json.JSONDecodeError:
                    pass
                # Scrub key if echoed back.
                if self.config.api_key:
                    detail = detail.replace(self.config.api_key, '[REDACTED]')
                raise LLMError(f'llm_http_{status}:{detail}' if detail else f'llm_http_{status}')
            try:
                data = json.loads(raw_body.decode('utf-8', errors='replace'))
            except json.JSONDecodeError as exc:
                raise LLMError('llm_invalid_json') from exc
            return parser(data)
        raise last_err or LLMError('llm_request_failed')

    def _build_openai_style(self, messages, tools, temperature, max_tokens):
        base = self.config.base_url.rstrip('/')
        url = base if base.endswith('/chat/completions') else base + '/chat/completions'
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': USER_AGENT,
        }
        if self.config.api_key:
            headers['Authorization'] = f'Bearer {self.config.api_key}'
        if self.config.provider == 'openrouter':
            headers['HTTP-Referer'] = 'https://github.com/tanish19078/traceatlas'
            headers['X-Title'] = 'TraceAtlas'

        converted_messages = []
        for msg in messages:
            role = msg['role']
            if role == 'assistant' and msg.get('tool_calls'):
                converted_messages.append({
                    'role': 'assistant',
                    'content': msg.get('content') or '',
                    'tool_calls': [
                        {
                            'id': tc['id'],
                            'type': 'function',
                            'function': {
                                'name': tc['name'],
                                'arguments': json.dumps(tc.get('arguments', {}), ensure_ascii=False),
                            },
                        }
                        for tc in msg['tool_calls']
                    ],
                })
            elif role == 'tool':
                converted_messages.append({
                    'role': 'tool',
                    'tool_call_id': msg['tool_call_id'],
                    'content': msg['content'],
                })
            else:
                converted_messages.append({'role': role, 'content': msg.get('content', '')})

        payload: dict = {
            'model': self.config.model,
            'messages': converted_messages,
            'temperature': temperature,
            'max_tokens': max_tokens,
        }
        if tools:
            payload['tools'] = [
                {
                    'type': 'function',
                    'function': {
                        'name': t['name'],
                        'description': t.get('description', ''),
                        'parameters': t.get('parameters', {'type': 'object', 'properties': {}}),
                    },
                }
                for t in tools
            ]
            payload['tool_choice'] = 'auto'
        return url, headers, payload

    def _parse_openai_style(self, data: dict) -> LLMResponse:
        choices = data.get('choices') or []
        if not choices or not isinstance(choices[0], dict):
            raise LLMError('llm_empty_choices')
        message = choices[0].get('message') or {}
        content = message.get('content') or ''
        if isinstance(content, list):
            content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
        tool_calls = []
        for idx, tc in enumerate(message.get('tool_calls') or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get('function') or {}
            name = fn.get('name') or ''
            if not name:
                continue
            tool_calls.append(ToolCall(
                id=str(tc.get('id') or f'call_{idx}'),
                name=name,
                arguments=_parse_json_args(fn.get('arguments')),
            ))
        usage = data.get('usage') or {}
        prompt_tokens = int(usage.get('prompt_tokens') or 0)
        completion_tokens = int(usage.get('completion_tokens') or 0)
        model = str(data.get('model') or self.config.model)
        cost = estimate_cost_usd(model, prompt_tokens, completion_tokens, self.config.provider)
        return LLMResponse(
            text=str(content),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            model=model,
            provider=self.config.provider,
        )

    def _build_anthropic(self, messages, tools, temperature, max_tokens):
        url = self.config.base_url.rstrip('/') + '/v1/messages'
        headers = {
            'Content-Type': 'application/json',
            'x-api-key': self.config.api_key,
            'anthropic-version': '2023-06-01',
            'User-Agent': USER_AGENT,
        }
        system_parts = []
        converted = []
        for msg in messages:
            role = msg['role']
            if role == 'system':
                system_parts.append(msg.get('content', ''))
            elif role == 'assistant':
                blocks = []
                if msg.get('content'):
                    blocks.append({'type': 'text', 'text': msg['content']})
                for tc in msg.get('tool_calls') or []:
                    blocks.append({
                        'type': 'tool_use',
                        'id': tc['id'],
                        'name': tc['name'],
                        'input': tc.get('arguments', {}),
                    })
                converted.append({'role': 'assistant', 'content': blocks or [{'type': 'text', 'text': ''}]})
            elif role == 'tool':
                result_block = {
                    'type': 'tool_result',
                    'tool_use_id': msg['tool_call_id'],
                    'content': msg['content'],
                }
                if converted and converted[-1]['role'] == 'user' and isinstance(converted[-1]['content'], list):
                    converted[-1]['content'].append(result_block)
                else:
                    converted.append({'role': 'user', 'content': [result_block]})
            else:
                converted.append({'role': 'user', 'content': [{'type': 'text', 'text': msg.get('content', '')}]})

        payload: dict = {
            'model': self.config.model,
            'messages': converted,
            'temperature': temperature,
            'max_tokens': max_tokens,
        }
        if system_parts:
            payload['system'] = '\n\n'.join(system_parts)
        if tools:
            payload['tools'] = [
                {
                    'name': t['name'],
                    'description': t.get('description', ''),
                    'input_schema': t.get('parameters', {'type': 'object', 'properties': {}}),
                }
                for t in tools
            ]
        return url, headers, payload

    def _parse_anthropic(self, data: dict) -> LLMResponse:
        text_parts = []
        tool_calls = []
        for block in data.get('content') or []:
            if not isinstance(block, dict):
                continue
            btype = block.get('type')
            if btype == 'text':
                text_parts.append(str(block.get('text', '')))
            elif btype == 'tool_use':
                tool_calls.append(ToolCall(
                    id=str(block.get('id') or f'call_{len(tool_calls)}'),
                    name=str(block.get('name', '')),
                    arguments=_parse_json_args(block.get('input')),
                ))
        usage = data.get('usage') or {}
        prompt_tokens = int(usage.get('input_tokens') or 0)
        completion_tokens = int(usage.get('output_tokens') or 0)
        model = str(data.get('model') or self.config.model)
        cost = estimate_cost_usd(model, prompt_tokens, completion_tokens, 'anthropic')
        return LLMResponse(
            text='\n'.join(p for p in text_parts if p),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            model=model,
            provider='anthropic',
        )

    def _build_gemini(self, messages, tools, temperature, max_tokens):
        url = f'{self.config.base_url.rstrip("/")}/models/{self.config.model}:generateContent?key={self.config.api_key}'
        headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
        system_parts = []
        contents = []
        for msg in messages:
            role = msg['role']
            if role == 'system':
                system_parts.append(msg.get('content', ''))
            elif role == 'assistant':
                parts = []
                if msg.get('content'):
                    parts.append({'text': msg['content']})
                for tc in msg.get('tool_calls') or []:
                    parts.append({'functionCall': {'name': tc['name'], 'args': tc.get('arguments', {})}})
                contents.append({'role': 'model', 'parts': parts or [{'text': ''}]})
            elif role == 'tool':
                try:
                    response_obj = json.loads(msg['content'])
                    if not isinstance(response_obj, dict):
                        response_obj = {'result': response_obj}
                except json.JSONDecodeError:
                    response_obj = {'result': msg['content']}
                part = {'functionResponse': {'name': msg.get('name', 'tool'), 'response': response_obj}}
                if contents and contents[-1]['role'] == 'user' and any('functionResponse' in p for p in contents[-1]['parts']):
                    contents[-1]['parts'].append(part)
                else:
                    contents.append({'role': 'user', 'parts': [part]})
            else:
                contents.append({'role': 'user', 'parts': [{'text': msg.get('content', '')}]})

        payload: dict = {
            'contents': contents,
            'generationConfig': {'temperature': temperature, 'maxOutputTokens': max_tokens},
        }
        if system_parts:
            payload['systemInstruction'] = {'parts': [{'text': '\n\n'.join(system_parts)}]}
        if tools:
            payload['tools'] = [{
                'functionDeclarations': [
                    {
                        'name': t['name'],
                        'description': t.get('description', ''),
                        'parameters': t.get('parameters', {'type': 'object', 'properties': {}}),
                    }
                    for t in tools
                ]
            }]
        return url, headers, payload

    def _parse_gemini(self, data: dict) -> LLMResponse:
        candidates = data.get('candidates') or []
        if not candidates:
            raise LLMError('llm_empty_candidates')
        parts = (candidates[0].get('content') or {}).get('parts') or []
        text_parts = []
        tool_calls = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if 'text' in part:
                text_parts.append(str(part['text']))
            elif 'functionCall' in part:
                fc = part['functionCall'] or {}
                name = str(fc.get('name', ''))
                if name:
                    tool_calls.append(ToolCall(
                        id=f'gemini_call_{idx}',
                        name=name,
                        arguments=_parse_json_args(fc.get('args')),
                    ))
        usage = data.get('usageMetadata') or {}
        prompt_tokens = int(usage.get('promptTokenCount') or 0)
        completion_tokens = int(usage.get('candidatesTokenCount') or 0)
        cost = estimate_cost_usd(self.config.model, prompt_tokens, completion_tokens, 'gemini')
        return LLMResponse(
            text='\n'.join(p for p in text_parts if p),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            model=self.config.model,
            provider='gemini',
        )
