"""Project persisted tool citations into provider input without changing raw output."""


def citation_output(item: dict):
    """Keep legacy output unchanged; append frozen citation text on a new value."""
    output = item.get('output', [])
    context = item.get('citation_context')
    if not isinstance(context, str) or not context:
        return output
    if isinstance(output, str):
        return f'{output}\n\n{context}'
    if isinstance(output, list):
        return [*output, {'type': 'input_text', 'text': f'\n\n{context}'}]
    return output


def limit_tool_inputs(payload: dict, limit: int | None) -> None:
    """Bound text on a detached provider request. Saved outputs and media stay intact."""
    if type(limit) is not int or limit <= 0:
        return

    def bounded(value):
        if isinstance(value, str):
            if len(value) <= limit:
                return value
            return value[:limit] + f'\n\n[Truncated: {len(value)} characters, limit {limit}]'
        if not isinstance(value, list):
            return value
        remaining = limit
        parts = []
        clipped = False
        for part in value:
            if not isinstance(part, dict) or not isinstance(part.get('text'), str):
                parts.append(part)
                continue
            text = part['text']
            if remaining:
                parts.append({**part, 'text': text[:remaining]})
            clipped |= len(text) > remaining
            remaining = max(0, remaining - len(text))
        if clipped:
            parts.append({'type': 'input_text', 'text': f'\n\n[Truncated: limit {limit}]'})
        return parts

    for message in payload.get('messages') or []:
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'tool' and 'content' in message:
            message['content'] = bounded(message['content'])
        output = message.get('output')
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict) and item.get('type') == 'function_call_output':
                    item['output'] = bounded(item.get('output', []))
