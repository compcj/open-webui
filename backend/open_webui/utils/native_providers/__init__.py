"""Pure native provider conversion, with opaque signed history replay.

This module deliberately has no application, database, transport, or SDK imports.
"""

import codecs
import copy
import hashlib
import json
import re
import time
from urllib.parse import quote, unquote_plus, urlencode, urlsplit, urlunsplit

from .streaming import AnthropicStream, GeminiStream

NATIVE_API_TYPES = frozenset({'gemini', 'anthropic'})
_FORMAT = 'open-webui-native-v1'


def validate_connection(config: dict) -> dict:
    result = copy.deepcopy(config)
    kind = result.get('api_type')
    if kind not in (None, '', 'chat_completions', 'responses', *NATIVE_API_TYPES):
        raise ValueError('Unsupported connection api_type')
    if kind in NATIVE_API_TYPES and (
        any(result.get(k) for k in ('azure', 'azure_deployment', 'azure_endpoint'))
        or result.get('provider') == 'azure'
        or result.get('auth_type') in ('azure_ad', 'microsoft_entra_id')
    ):
        raise ValueError('Native providers cannot use Azure configuration')
    if result.get('auth_type') == 'api_key' and kind not in NATIVE_API_TYPES:
        raise ValueError('api_key authentication requires a native provider')
    return result


def _kind(api_type):
    if api_type not in NATIVE_API_TYPES:
        raise ValueError('Unsupported native provider')
    return api_type


def endpoint_url(base_url: str, path: str, **query) -> str:
    """Append a provider path before gateway query parameters, replacing protocol-owned keys."""
    base = urlsplit(base_url)
    fields = [field for field in base.query.split('&') if field and unquote_plus(field.partition('=')[0]) not in query]
    fields.extend(urlencode({key: value}) for key, value in query.items() if value is not None)
    return urlunsplit((base.scheme, base.netloc, base.path.rstrip('/') + '/' + path, '&'.join(fields), ''))


def make_binding(api_type: str, base_url: str, model: str) -> dict:
    _kind(api_type)
    parsed = urlsplit(base_url.rstrip('/'))
    # Credentials and query strings are neither replay identity nor safe metadata.
    host = parsed.hostname or ''
    if parsed.port:
        host += f':{parsed.port}'
    normalized = urlunsplit((parsed.scheme.lower(), host.lower(), parsed.path.rstrip('/'), '', ''))
    canonical_model = model.removeprefix('models/') if api_type == 'gemini' else model
    return {'protocol': api_type, 'model': canonical_model, 'url_hash': hashlib.sha256(normalized.encode()).hexdigest()}


def prepare_payload(api_type: str, payload: dict) -> dict:
    _kind(api_type)
    result = copy.deepcopy(payload)
    if 'max_completion_tokens' in result:
        result.setdefault('max_tokens', result.pop('max_completion_tokens'))
    if api_type == 'anthropic':
        result.setdefault('max_tokens', 4096)
    if result.get('response_format') is None:
        result.pop('response_format', None)
    for name in ('generationConfig', 'thinkingConfig', 'thinking', 'output_config', 'toolConfig', 'response_format'):
        if name in result and not isinstance(result[name], dict):
            raise ValueError(f'{name} must be an object')
    if api_type == 'gemini' and 'maxOutputTokens' in result.get('generationConfig', {}):
        # Consume native spelling once, before budgeting, so a later budget reduction
        # cannot be overridden when the transport body is rebuilt.
        result['max_tokens'] = result['generationConfig'].pop('maxOutputTokens')
    for name in ('max_tokens',):
        if name in result and (type(result[name]) is not int or result[name] <= 0):
            raise ValueError(f'{name} must be a positive integer')
    thinking = result.get('thinking')
    if thinking is not None:
        if thinking.get('type') not in ('enabled', 'disabled', 'adaptive', 'between_tools'):
            raise ValueError('Unsupported native thinking type')
        if thinking['type'] == 'enabled' and (
            type(thinking.get('budget_tokens')) is not int or thinking['budget_tokens'] < 1024
        ):
            raise ValueError('Enabled Anthropic thinking requires budget_tokens >= 1024')
        if (
            api_type == 'anthropic'
            and thinking['type'] == 'enabled'
            and thinking['budget_tokens'] >= result['max_tokens']
        ):
            raise ValueError('Anthropic thinking budget_tokens must be less than max_tokens')
    for parent in (result, result.get('generationConfig', {})):
        if 'thinkingConfig' not in parent:
            continue
        config = parent['thinkingConfig']
        if not isinstance(config, dict):
            raise ValueError('thinkingConfig must be an object')
        if 'thinkingBudget' in config and (type(config['thinkingBudget']) is not int or config['thinkingBudget'] < -1):
            raise ValueError('thinkingBudget must be an integer >= -1')
        if 'includeThoughts' in config and type(config['includeThoughts']) is not bool:
            raise ValueError('includeThoughts must be a boolean')
        if 'thinkingLevel' in config and 'thinkingBudget' in config:
            raise ValueError('Gemini thinkingLevel and thinkingBudget cannot be combined')
    response_format = result.get('response_format', {})
    if response_format.get('type') == 'json_schema':
        schema = response_format.get('json_schema')
        if not isinstance(schema, dict) or not isinstance(schema.get('schema'), dict):
            raise ValueError('response_format.json_schema.schema must be an object')
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _block_integrity(blocks):
    canonical = json.dumps(blocks, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _function(call):
    return call.get('provider_function') or call.get('function', {})


def _projection(message):
    return {
        'content': message.get('content') or '',
        'tool_calls': [
            {
                'id': c.get('id'),
                'name': _function(c).get('name'),
                'arguments': _arguments(_function(c).get('arguments', '{}')),
            }
            for c in message.get('tool_calls', [])
        ],
    }


def _arguments(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError) as exc:
        raise ValueError('Invalid tool call JSON arguments') from exc
    if not isinstance(parsed, dict):
        raise ValueError('Tool call arguments must be an object')
    return parsed


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_thinking(blocks):
    for block in blocks:
        if block.get('type') == 'thinking' and not _nonblank(block.get('signature')):
            raise ValueError('Native thinking block is missing its required signature')
        if block.get('type') == 'redacted_thinking' and not _nonblank(block.get('data')):
            raise ValueError('Native redacted thinking block is missing its required data')


def _replay(message, binding):
    for detail in message.get('reasoning_details') or []:
        if not isinstance(detail, dict) or detail.get('type') != 'reasoning.native' or detail.get('format') != _FORMAT:
            continue
        data = detail.get('data')
        if not isinstance(data, dict):
            raise ValueError('Invalid native reasoning envelope')
        if data.get('binding') != binding:
            continue
        blocks = copy.deepcopy(data.get('blocks'))
        if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
            raise ValueError('Invalid native reasoning blocks')
        projection = data.get('projection')
        if not isinstance(projection, dict) or not isinstance(projection.get('tool_calls'), list):
            raise ValueError('Invalid native reasoning block projection')
        for position in data.get('signed_parts', []):
            if (
                type(position) is not int
                or position < 0
                or position >= len(blocks)
                or not _nonblank(blocks[position].get('thoughtSignature'))
            ):
                raise ValueError('Native Gemini replay is missing a required thought signature')
        if data.get('block_integrity') is not None and data['block_integrity'] != _block_integrity(blocks):
            raise ValueError('Native reasoning block integrity mismatch')
        derived = _projection(_message(binding['protocol'], blocks, binding, data.get('source_id')))
        if binding['protocol'] == 'gemini' and not data.get('canonical_call_ids'):
            # Older envelopes hashed JSON in insertion order, which may change in storage.
            # Only a call with no wire ID can use the saved synthetic pairing identity.
            functions = [block['functionCall'] for block in blocks if 'functionCall' in block]
            for fc, actual, expected in zip(functions, derived['tool_calls'], projection['tool_calls']):
                if (
                    not fc.get('id')
                    and isinstance(expected, dict)
                    and re.fullmatch(r'call_gemini_[0-9a-f]{24}', str(expected.get('id')))
                ):
                    actual['id'] = expected['id']
        if derived != projection:
            raise ValueError('Native reasoning block projection mismatch')
        if 'execution_call_ids' in data:
            ids = data['execution_call_ids']
            if (
                not isinstance(ids, list)
                or len(ids) != len(derived['tool_calls'])
                or not all(_nonblank(i) for i in ids)
                or len(set(ids)) != len(ids)
            ):
                raise ValueError('Invalid native execution call IDs')
            for call, call_id in zip(derived['tool_calls'], ids):
                call['id'] = call_id
        if derived != _projection(message):
            if any(b.get('thoughtSignature') or b.get('type') in ('thinking', 'redacted_thinking') for b in blocks):
                raise ValueError('Native signed assistant content or tool calls were edited')
            return None
        if binding['protocol'] == 'anthropic':
            _validate_thinking(blocks)
        return blocks
    return None


def _image(url, kind):
    if url.startswith('data:'):
        try:
            header, data = url.split(',', 1)
            media = header[5:].removesuffix(';base64')
            if not header.endswith(';base64') or not media.startswith('image/') or not data:
                raise ValueError()
        except ValueError as exc:
            raise ValueError('Images require a base64 image data URL') from exc
        return (
            {'inlineData': {'mimeType': media, 'data': data}}
            if kind == 'gemini'
            else {'type': 'image', 'source': {'type': 'base64', 'media_type': media, 'data': data}}
        )
    if urlsplit(url).scheme not in ('https', 'http', 'gs'):
        raise ValueError('Unsupported image URL')
    if kind == 'anthropic':
        if not url.startswith(('http://', 'https://')):
            raise ValueError('Anthropic image URLs require HTTP(S)')
        return {'type': 'image', 'source': {'type': 'url', 'url': url}}
    return {'fileData': {'fileUri': url}}


def _content(content, kind):
    if content is None:
        return []
    if isinstance(content, str):
        if not content:
            return []
        return [{'text': content}] if kind == 'gemini' else [{'type': 'text', 'text': content}]
    if not isinstance(content, list):
        raise ValueError('Message content must be text or a list')
    result = []
    for part in content:
        if not isinstance(part, dict):
            raise ValueError('Message content parts must be objects')
        if part.get('type') in ('text', 'input_text'):
            converted = _content(part['text'], kind)
        elif part.get('type') in ('image_url', 'input_image'):
            image_url = part['image_url']
            converted = [_image(image_url if isinstance(image_url, str) else image_url['url'], kind)]
        else:
            raise ValueError(f'Unsupported message content type: {part.get("type")}')
        if kind == 'anthropic' and converted and 'cache_control' in part:
            converted[-1]['cache_control'] = copy.deepcopy(part['cache_control'])
        result.extend(converted)
    return result


def _messages(kind, messages, binding):
    system, output, calls = [], [], {}
    prefix = True
    for message in messages:
        role = message.get('role')
        if prefix and role in ('system', 'developer'):
            parts = _content(message.get('content'), kind)
            if any(('text' not in p) for p in parts):
                raise ValueError('System instructions must be text')
            system.extend(parts)
            continue
        prefix = False
        if role in ('system', 'developer'):
            text = '\n'.join(p['text'] for p in _content(message.get('content'), kind))
            parts = _content('[System reminder]\n' + text, kind)
            role = 'user'
        elif role == 'tool':
            call_id = message.get('tool_call_id')
            if call_id not in calls:
                raise ValueError(f'Tool result has no matching call: {call_id}')
            name, provider_id = calls.pop(call_id)
            content = _content(message.get('content'), kind)
            if kind == 'anthropic':
                parts = [{'type': 'tool_result', 'tool_use_id': provider_id, 'content': content}]
                if message.get('is_error') is True:
                    parts[0]['is_error'] = True
            else:
                text = '\n'.join(p['text'] for p in content if 'text' in p)
                response = {'name': name, 'response': {'result': text}}
                if provider_id:
                    response['id'] = provider_id
                images = [p for p in content if 'inlineData' in p or 'fileData' in p]
                if images:
                    response['parts'] = images
                parts = [{'functionResponse': response}]
            role = 'user'
        elif role in ('user', 'assistant'):
            parts = _replay(message, binding) if role == 'assistant' else None
            replayed = parts is not None
            if parts is None:
                parts = _content(message.get('content'), kind)
            else:
                wire_ids = [
                    part.get('functionCall', part).get('id')
                    for part in parts
                    if 'functionCall' in part or part.get('type') == 'tool_use'
                ]
            for index, call in enumerate(message.get('tool_calls', [])):
                if call.get('type', 'function') != 'function':
                    raise ValueError('Unsupported tool call type')
                function = _function(call)
                provider_id = wire_ids[index] if replayed else call.get('id')
                if call['id'] in calls:
                    raise ValueError('Duplicate unresolved native tool call ID')
                calls[call['id']] = (function['name'], provider_id)
                if not replayed:
                    if kind == 'gemini':
                        fc = {'name': function['name'], 'args': _arguments(function.get('arguments', '{}'))}
                        if provider_id:
                            fc['id'] = provider_id
                        parts.append({'functionCall': fc})
                    else:
                        parts.append(
                            {
                                'type': 'tool_use',
                                'id': call['id'],
                                'name': function['name'],
                                'input': _arguments(function.get('arguments', '{}')),
                            }
                        )
        else:
            raise ValueError(f'Unsupported message role: {role}')
        native_role = 'model' if kind == 'gemini' and role == 'assistant' else role
        key = 'parts' if kind == 'gemini' else 'content'
        # Consecutive tool results form one user turn; no loss of result boundaries.
        if output and output[-1]['role'] == native_role:
            output[-1][key].extend(parts)
        else:
            output.append({'role': native_role, key: parts})
    return system, output


def _close_anthropic_objects(schema):
    """Set Claude's required object boundary on a detached schema, never on examples or property names."""
    if not isinstance(schema, dict):
        return
    types = schema.get('type')
    if types == 'object' or (isinstance(types, list) and 'object' in types) or 'properties' in schema:
        if schema.setdefault('additionalProperties', False) is not False:
            raise ValueError('Anthropic strict schemas require additionalProperties: false on objects')
    for key in ('properties', '$defs', 'definitions'):
        children = schema.get(key)
        if isinstance(children, dict):
            for child in children.values():
                _close_anthropic_objects(child)
    for key in ('items', 'anyOf', 'oneOf', 'allOf', 'prefixItems'):
        children = schema.get(key)
        if isinstance(children, list):
            for child in children:
                _close_anthropic_objects(child)
        elif isinstance(children, dict):
            _close_anthropic_objects(children)


def _tools(kind, tools, compatibility=None):
    result = []
    for tool in tools:
        if tool.get('type') != 'function':
            raise ValueError('Unsupported native tool type')
        function = tool['function']
        item = {'name': function['name']}
        if 'description' in function:
            item['description'] = function['description']
        schema = function.get('parametersJsonSchema', function.get('parameters', {'type': 'object', 'properties': {}}))
        schema_key = 'input_schema'
        if kind == 'gemini':
            schema_key = (
                'parameters'
                if compatibility == 'gemini' and 'parametersJsonSchema' not in function
                else 'parametersJsonSchema'
            )
        else:
            if 'strict' in function:
                item['strict'] = function['strict']
            if 'cache_control' in tool or 'cache_control' in function:
                item['cache_control'] = copy.deepcopy(tool.get('cache_control', function.get('cache_control')))
        item[schema_key] = copy.deepcopy(schema)
        if item.get('strict') is True:
            _close_anthropic_objects(item[schema_key])
        result.append(item)
    return [{'functionDeclarations': result}] if kind == 'gemini' else result


def build_request(api_type: str, base_url: str, payload: dict, binding: dict) -> tuple[str, dict]:
    kind = _kind(api_type)
    payload = prepare_payload(kind, payload)
    model = payload.get('model', '')
    if not isinstance(model, str) or not model or any(p in ('.', '..', '') for p in model.split('/')):
        raise ValueError('Invalid native model path')
    if binding.get('model') != (model.removeprefix('models/') if kind == 'gemini' else model):
        raise ValueError('Native binding model does not match request')
    system, messages = _messages(kind, payload.get('messages', []), binding)
    effort = payload.get('reasoning_effort')
    response_format = payload.get('response_format', {})
    if kind == 'gemini':
        model_path = quote(model.removeprefix('models/'), safe='/')
        method = 'streamGenerateContent' if payload.get('stream') else 'generateContent'
        url = endpoint_url(base_url, f'models/{model_path}:{method}', alt='sse' if payload.get('stream') else None)
        body = {'contents': messages}
        if system:
            body['systemInstruction'] = {'parts': system}
        generation = {}
        for source, target in (
            ('temperature', 'temperature'),
            ('top_p', 'topP'),
            ('top_k', 'topK'),
            ('max_tokens', 'maxOutputTokens'),
            ('stop', 'stopSequences'),
            ('seed', 'seed'),
            ('frequency_penalty', 'frequencyPenalty'),
            ('presence_penalty', 'presencePenalty'),
        ):
            if source in payload:
                generation[target] = copy.deepcopy(payload[source])
        if isinstance(generation.get('stopSequences'), str):
            generation['stopSequences'] = [generation['stopSequences']]
        if response_format:
            if response_format.get('type') == 'json_object':
                generation['responseMimeType'] = 'application/json'
            elif response_format.get('type') == 'json_schema':
                generation.update(
                    responseMimeType='application/json', responseJsonSchema=response_format['json_schema']['schema']
                )
            elif response_format.get('type') != 'text':
                raise ValueError('Unsupported Gemini response format')
        generation.update(copy.deepcopy(payload.get('generationConfig', {})))
        if 'thinkingConfig' in payload:
            generation['thinkingConfig'] = copy.deepcopy(payload['thinkingConfig'])
        if effort in ('minimal', 'low', 'medium', 'high', 'xhigh'):
            config = generation.setdefault('thinkingConfig', {})
            if 'thinkingBudget' not in config:
                config.setdefault('thinkingLevel', effort.upper())
        if generation:
            body['generationConfig'] = generation
        for key in ('safetySettings', 'cachedContent', 'toolConfig'):
            if key in payload:
                body[key] = copy.deepcopy(payload[key])
    else:
        url = endpoint_url(base_url, 'messages')
        body = {'model': model, 'messages': messages, 'max_tokens': payload['max_tokens']}
        if system:
            body['system'] = system
        for key in (
            'stream',
            'temperature',
            'top_p',
            'top_k',
            'thinking',
            'output_config',
            'service_tier',
            'cache_control',
            'stop_sequences',
        ):
            if key in payload:
                body[key] = copy.deepcopy(payload[key])
        if effort in ('low', 'medium', 'high', 'xhigh', 'max'):
            body.setdefault('output_config', {}).setdefault('effort', effort)
        if response_format and 'format' not in body.get('output_config', {}):
            if response_format.get('type') == 'json_schema':
                schema = copy.deepcopy(response_format['json_schema']['schema'])
                _close_anthropic_objects(schema)
                body.setdefault('output_config', {})['format'] = {'type': 'json_schema', 'schema': schema}
            elif response_format.get('type') != 'text':
                raise ValueError('Unsupported Anthropic response format. Use json_schema with explicit properties.')
        if 'stop' in payload and 'stop_sequences' not in body:
            body['stop_sequences'] = [payload['stop']] if isinstance(payload['stop'], str) else payload['stop']
    if payload.get('tools'):
        body['tools'] = _tools(kind, payload['tools'], payload.get('_native_tool_schema_compatibility'))
    choice = payload.get('tool_choice')
    if choice is not None:
        if isinstance(choice, str):
            if choice not in ('auto', 'none', 'required'):
                raise ValueError('Unsupported tool choice')
            converted = (
                {'mode': {'auto': 'AUTO', 'none': 'NONE', 'required': 'ANY'}[choice]}
                if kind == 'gemini'
                else {'type': {'auto': 'auto', 'none': 'none', 'required': 'any'}[choice]}
            )
        elif isinstance(choice, dict) and choice.get('type') == 'function':
            name = choice['function']['name']
            converted = (
                {'mode': 'ANY', 'allowedFunctionNames': [name]} if kind == 'gemini' else {'type': 'tool', 'name': name}
            )
        else:
            raise ValueError('Unsupported tool choice')
        if kind == 'gemini':
            body.setdefault('toolConfig', {})['functionCallingConfig'] = converted
        else:
            if converted['type'] != 'none' and payload.get('parallel_tool_calls') is False:
                converted['disable_parallel_tool_use'] = True
            body['tool_choice'] = converted
    elif kind == 'anthropic' and payload.get('parallel_tool_calls') is False and payload.get('tools'):
        body['tool_choice'] = {'type': 'auto', 'disable_parallel_tool_use': True}
    return url, body


def _usage(kind, data):
    result = {}
    usage = data.get('usageMetadata' if kind == 'gemini' else 'usage') or {}
    if not isinstance(usage, dict):
        raise ValueError('Invalid native usage data')
    if kind == 'gemini':
        prompt = usage.get('promptTokenCount')
        if prompt is not None:
            prompt += usage.get('toolUsePromptTokenCount') or 0
        thought = usage.get('thoughtsTokenCount')
        output = usage.get('candidatesTokenCount')
        if thought is not None:
            output = (output or 0) + thought
        cached = usage.get('cachedContentTokenCount')
        if usage.get('totalTokenCount') is not None:
            result['total_tokens'] = usage['totalTokenCount']
    else:
        cached = usage.get('cache_read_input_tokens')
        written = usage.get('cache_creation_input_tokens')
        if written is not None:
            result['cache_creation_input_tokens'] = written
        prompt = usage.get('input_tokens')
        if prompt is not None:
            prompt += (cached or 0) + (written or 0)
        output = usage.get('output_tokens')
        details = usage.get('output_tokens_details') or {}
        if not isinstance(details, dict):
            raise ValueError('Invalid Anthropic output token details')
        thought = details.get('thinking_tokens')
    if prompt is not None:
        result['prompt_tokens'] = prompt
    if output is not None:
        result['completion_tokens'] = output
    if prompt is not None and output is not None:
        result.setdefault('total_tokens', prompt + output)
    if cached is not None:
        result['prompt_tokens_details'] = {'cached_tokens': cached}
    if thought is not None:
        result['completion_tokens_details'] = {'reasoning_tokens': thought}
    return result


def _finish(kind, reason, has_calls=False):
    if has_calls:
        required = 'STOP' if kind == 'gemini' else 'tool_use'
        if reason != required:
            raise ValueError(f'Incomplete {kind} tool response: expected {required}, got {reason}')
        return 'tool_calls'
    if kind == 'gemini':
        if reason in ('MAX_TOKENS', 'CONTINUATION'):
            return 'length'
        if reason in (
            'SAFETY',
            'RECITATION',
            'LANGUAGE',
            'BLOCKLIST',
            'PROHIBITED_CONTENT',
            'SPII',
            'IMAGE_SAFETY',
            'IMAGE_PROHIBITED_CONTENT',
            'IMAGE_RECITATION',
            'ESCALATION',
        ):
            return 'content_filter'
        if reason not in ('STOP', None):
            raise ValueError(f'Gemini completion failed: {reason}')
    else:
        if reason in ('max_tokens', 'model_context_window_exceeded'):
            return 'length'
        if reason == 'refusal':
            return 'content_filter'
        if reason not in ('end_turn', 'stop_sequence', None):
            raise ValueError(f'Anthropic completion failed: {reason}')
    return 'stop'


def _call_id(binding, ordinal, call, source_id=None):
    return 'call_gemini_' + _block_integrity([binding, source_id, ordinal, call])[:24]


def _message(kind, blocks, binding, source_id=None):
    message = {'role': 'assistant', 'content': ''}
    thoughts, calls = [], []
    if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
        raise ValueError('Invalid native content blocks')
    for block in blocks:
        if kind == 'gemini':
            if 'thoughtSignature' in block and not _nonblank(block['thoughtSignature']):
                raise ValueError('Invalid Gemini thought signature')
            if set(block) - {'text', 'thought', 'thoughtSignature', 'functionCall', 'partMetadata'} or (
                'text' in block and 'functionCall' in block
            ):
                raise ValueError('Unsupported Gemini output part')
            if 'text' in block:
                if block.get('thought'):
                    thoughts.append(block['text'])
                else:
                    message['content'] += block['text']
            elif 'functionCall' in block:
                fc = block['functionCall']
                if not isinstance(fc, dict):
                    raise ValueError('Gemini function call arguments and name require an object')
                if 'partialArgs' in fc or 'willContinue' in fc:
                    raise ValueError('Unsupported Gemini function call fragment fields')
                if not _nonblank(fc.get('name')):
                    raise ValueError('Gemini function call requires a nonempty name')
                if 'args' in fc and not isinstance(fc['args'], dict):
                    raise ValueError('Gemini function call arguments must be an object')
                if 'id' in fc and not _nonblank(fc['id']):
                    raise ValueError('Invalid Gemini function call ID')
                call_id = fc.get('id') or _call_id(binding, len(calls), fc, source_id)
                calls.append(
                    {
                        'id': call_id,
                        'type': 'function',
                        'function': {'name': fc['name'], 'arguments': _json(fc.get('args', {}))},
                    }
                )
            elif set(block) - {'thoughtSignature', 'thought', 'partMetadata'}:
                raise ValueError('Unsupported Gemini output part')
        else:
            typ = block.get('type')
            if typ == 'text':
                message['content'] += block['text']
            elif typ == 'thinking':
                thoughts.append(block.get('thinking', ''))
            elif typ == 'tool_use':
                if not all(_nonblank(block.get(key)) for key in ('id', 'name')):
                    raise ValueError('Anthropic tool use requires a nonempty ID and name')
                if not isinstance(block.get('input'), dict):
                    raise ValueError('Anthropic tool use input must be an object')
                calls.append(
                    {
                        'id': block['id'],
                        'type': 'function',
                        'function': {'name': block['name'], 'arguments': _json(block['input'])},
                    }
                )
            elif typ == 'redacted_thinking':
                pass
            elif typ == 'refusal':
                message['refusal'] = block.get('refusal', '')
            else:
                raise ValueError(f'Unsupported Anthropic output block: {typ}')
    if thoughts:
        message['reasoning_content'] = ''.join(thoughts)
    if calls:
        if len({call['id'] for call in calls}) != len(calls):
            raise ValueError('Duplicate native tool call ID in one response')
        if kind == 'anthropic':
            _validate_thinking(blocks)
        message['tool_calls'] = calls
    if blocks:
        message['reasoning_details'] = [
            {
                'type': 'reasoning.native',
                'format': _FORMAT,
                'index': 0,
                'data': {
                    'binding': copy.deepcopy(binding),
                    'blocks': copy.deepcopy(blocks),
                    'projection': _projection(message),
                    'source_id': source_id,
                    **({'canonical_call_ids': True} if kind == 'gemini' and calls else {}),
                    'block_integrity': _block_integrity(blocks),
                    'signed_parts': [i for i, block in enumerate(blocks) if block.get('thoughtSignature')],
                },
            }
        ]
    return message


def normalize_response(api_type: str, data: dict, model: str, binding: dict) -> dict:
    kind = _kind(api_type)
    if not isinstance(data, dict):
        raise ValueError('Invalid native provider response')
    if 'error' in data:
        raise ValueError(f'Native provider error: {_json(data["error"])}')
    if kind == 'gemini':
        candidates = data.get('candidates', [])
        if not isinstance(data.get('promptFeedback', {}), dict):
            raise ValueError('Invalid Gemini prompt feedback')
        if data.get('promptFeedback', {}).get('blockReason'):
            candidates = [{'finishReason': 'SAFETY'}]
        if not isinstance(candidates, list) or not candidates:
            raise ValueError('Gemini response has no candidates')
        choices = []
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict) or not isinstance(candidate.get('content', {}), dict):
                raise ValueError('Invalid Gemini candidate')
            if 'content' not in candidate and not candidate.get('finishReason'):
                raise ValueError('Empty Gemini candidate')
            message = _message(kind, candidate.get('content', {}).get('parts', []), binding, data.get('responseId'))
            choices.append(
                {
                    'index': candidate.get('index', index),
                    'message': message,
                    'finish_reason': _finish(kind, candidate.get('finishReason'), bool(message.get('tool_calls'))),
                }
            )
    else:
        message = _message(kind, data.get('content'), binding)
        choices = [
            {
                'index': 0,
                'message': message,
                'finish_reason': _finish(kind, data.get('stop_reason'), bool(message.get('tool_calls'))),
            }
        ]
    return {
        'id': data.get('id') or data.get('responseId') or 'chatcmpl-native',
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': model,
        'choices': choices,
        'usage': _usage(kind, data),
    }


def normalize_models(api_type: str, data: dict) -> dict:
    kind = _kind(api_type)
    result = []
    for item in data.get('models' if kind == 'gemini' else 'data', []):
        if not isinstance(item, dict):
            raise ValueError('Invalid native model entry')
        model_id = item.get('name' if kind == 'gemini' else 'id')
        if not isinstance(model_id, str) or not model_id.removeprefix('models/').strip():
            raise ValueError('Invalid native model ID')
        if kind == 'gemini':
            methods = item.get('supportedGenerationMethods')
            if methods is not None and (not isinstance(methods, list) or not all(isinstance(m, str) for m in methods)):
                raise ValueError('Invalid Gemini generation methods')
            if methods is not None and 'generateContent' not in methods:
                continue
            model_id = model_id.removeprefix('models/')
        name = item.get('display_name', item.get('displayName'))
        if name is not None and not isinstance(name, str):
            raise ValueError('Invalid native model name')
        result.append(
            {
                'id': model_id,
                'name': name or model_id,
                'object': 'model',
                'created': 0,
                'owned_by': kind,
            }
        )
    return {'object': 'list', 'data': result}


async def _events(chunks):
    decoder = codecs.getincrementaldecoder('utf-8')()
    line, lines, after_cr = '', [], False
    async for chunk in chunks:
        for char in decoder.decode(chunk):
            if after_cr and char == '\n':
                after_cr = False
                continue
            after_cr = char == '\r'
            if char in ('\r', '\n'):
                if line == '':
                    if lines:
                        yield '\n'.join(lines)
                        lines = []
                elif line.startswith('data:'):
                    lines.append(line[5:].removeprefix(' '))
                line = ''
            else:
                line += char
    tail = decoder.decode(b'', final=True)
    if line or lines or tail:
        raise ValueError('Native SSE stream truncated in a frame')


def _sse(model, delta, finish=None, usage=None, response_id='chatcmpl-native'):
    data = {
        'id': response_id,
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }
    if usage is not None:
        data['usage'] = usage
    return ('data: ' + _json(data) + '\n\n').encode()


async def stream_response(api_type: str, chunks, model: str, binding: dict):
    kind = _kind(api_type)
    stream = GeminiStream() if kind == 'gemini' else AnthropicStream()
    async for frame in _events(chunks):
        if frame == '[DONE]':
            break
        data = json.loads(frame)
        if not isinstance(data, dict):
            raise ValueError('Invalid native provider stream event')
        if 'error' in data or data.get('type') == 'error':
            raise ValueError(f'Native provider stream error: {_json(data)}')
        for delta in stream.feed(data):
            response_id = stream.response.get('id') or stream.response.get('responseId') or 'chatcmpl-native'
            yield _sse(model, delta, response_id=response_id)
        if kind == 'anthropic' and stream.stopped:
            break

    if kind == 'anthropic' and not stream.stopped:
        raise ValueError('Native provider stream truncated before completion')

    # Do not release even a syntactically valid call until the entire batch is safe.
    response = normalize_response(kind, stream.response, model, binding)
    if kind == 'gemini' and not stream.candidate.get('finishReason'):
        raise ValueError('Native provider stream truncated before completion')
    choice = response['choices'][0]
    message, response_id = choice['message'], response['id']
    if calls := message.get('tool_calls'):
        yield _sse(
            model, {'tool_calls': [{'index': i, **call} for i, call in enumerate(calls)]}, response_id=response_id
        )
    if message.get('reasoning_details'):
        yield _sse(model, {'reasoning_details': message['reasoning_details']}, response_id=response_id)
    yield _sse(model, {}, choice['finish_reason'], response['usage'], response_id)
    yield b'data: [DONE]\n\n'
