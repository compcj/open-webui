"""Accumulate native SSE responses while forwarding display text immediately.

Tool inputs are tentative until the entire response has a valid terminal reason.
The completed response takes the same validation and replay path as a JSON reply.
"""

import json


def _update_usage(snapshot, usage):
    # Counts are cumulative. A missing/null field in a later event is not a reset.
    if usage is not None and not isinstance(usage, dict):
        raise ValueError('Invalid native usage data')
    snapshot.update({k: v for k, v in (usage or {}).items() if v is not None})


class AnthropicStream:
    def __init__(self):
        self.response = {'content': [], 'usage': {}}
        self.started = False
        self.stopped = False
        self.open_index = None
        self.partial_json = []

    def feed(self, event):
        typ = event.get('type')
        blocks = self.response['content']
        if typ == 'message_start':
            if self.started or blocks or 'stop_reason' in self.response:
                raise ValueError('Unexpected Anthropic message_start')
            self.started = True
            message = event['message']
            if not isinstance(message, dict):
                raise ValueError('Invalid Anthropic message')
            if message.get('content'):
                raise ValueError('Unexpected initial Anthropic content')
            self.response['id'] = message.get('id')
            _update_usage(self.response['usage'], message.get('usage'))
        elif typ == 'message_delta':
            if self.open_index is not None:
                raise ValueError('Anthropic message ended with an incomplete content block')
            if not isinstance(event.get('delta'), dict):
                raise ValueError('Invalid Anthropic message delta')
            reason = event['delta'].get('stop_reason')
            if reason:
                if self.response.get('stop_reason', reason) != reason:
                    raise ValueError('Conflicting Anthropic stop reasons')
                self.response['stop_reason'] = reason
            _update_usage(self.response['usage'], event.get('usage'))
        elif typ == 'message_stop':
            if self.open_index is not None or not self.response.get('stop_reason'):
                raise ValueError('Anthropic stream truncated before completion')
            self.stopped = True
        elif typ in ('content_block_start', 'content_block_delta', 'content_block_stop'):
            yield from self._content(event)
        # Pings and future metadata events do not affect the message.

    def _content(self, event):
        typ, index = event['type'], event.get('index')
        blocks = self.response['content']
        if type(index) is not int or 'stop_reason' in self.response:
            raise ValueError('Invalid Anthropic block sequence')
        if typ == 'content_block_start':
            if self.open_index is not None or index != len(blocks):
                raise ValueError('Invalid Anthropic block sequence')
            block = event['content_block']
            self.open_index = index
            blocks.append(block)
            if block['type'] == 'text' and block.get('text'):
                yield {'content': block['text']}
            elif block['type'] == 'thinking' and block.get('thinking'):
                yield {'reasoning_content': block['thinking']}
            return

        if self.open_index != index:
            raise ValueError('Anthropic event without matching open block')
        block = blocks[index]
        if typ == 'content_block_stop':
            if event.get('incomplete'):
                raise ValueError('Incomplete Anthropic content block')
            if self.partial_json:
                block['input'] = json.loads(''.join(self.partial_json))
                self.partial_json.clear()
            self.open_index = None
            return

        delta = event['delta']
        pair = block['type'], delta['type']
        if pair == ('text', 'text_delta'):
            block['text'] = block.get('text', '') + delta['text']
            yield {'content': delta['text']}
        elif pair == ('thinking', 'thinking_delta'):
            block['thinking'] = block.get('thinking', '') + delta['thinking']
            yield {'reasoning_content': delta['thinking']}
        elif pair == ('thinking', 'signature_delta'):
            block['signature'] = delta['signature']
        elif pair == ('tool_use', 'input_json_delta'):
            if not isinstance(delta.get('partial_json'), str):
                raise ValueError('Anthropic tool input fragment must be a string')
            if delta['partial_json']:
                self.partial_json.append(delta['partial_json'])
        elif pair == ('text', 'citations_delta'):
            block.setdefault('citations', []).append(delta['citation'])
        else:
            raise ValueError('Unsupported or mismatched Anthropic content delta')


class GeminiStream:
    def __init__(self):
        self.candidate = {'content': {'parts': []}}
        self.response = {'candidates': [self.candidate], 'usageMetadata': {}}

    def feed(self, event):
        _update_usage(self.response['usageMetadata'], event.get('usageMetadata'))
        if response_id := event.get('responseId'):
            if self.response.get('responseId', response_id) != response_id:
                raise ValueError('Gemini stream changed response ID')
            self.response['responseId'] = response_id
        if not isinstance(event.get('promptFeedback', {}), dict):
            raise ValueError('Invalid Gemini prompt feedback')
        if event.get('promptFeedback', {}).get('blockReason'):
            self.candidate['finishReason'] = 'SAFETY'
        candidates = event.get('candidates', [])
        if not isinstance(candidates, list):
            raise ValueError('Invalid Gemini stream candidates')
        if len(candidates) > 1:
            raise ValueError('Streaming multiple Gemini candidates is unsupported')
        for candidate in candidates:
            if not isinstance(candidate, dict) or not isinstance(candidate.get('content', {}), dict):
                raise ValueError('Invalid Gemini stream candidate')
            index = candidate.get('index', 0)
            if self.candidate.setdefault('index', index) != index:
                raise ValueError('Gemini stream changed candidate index')
            for part in candidate.get('content', {}).get('parts', []):
                if not isinstance(part, dict):
                    raise ValueError('Invalid Gemini stream part')
                if 'finishReason' in self.candidate and not (
                    part.get('thoughtSignature') and not part.get('text') and 'functionCall' not in part
                ):
                    raise ValueError('Gemini content after completion')
                # Keep each signature on its original Part, including empty final parts.
                self.candidate['content']['parts'].append(part)
                if 'text' in part:
                    yield {'reasoning_content' if part.get('thought') else 'content': part['text']}
            if reason := candidate.get('finishReason'):
                if self.candidate.get('finishReason', reason) != reason:
                    raise ValueError('Conflicting Gemini finish reasons')
                self.candidate['finishReason'] = reason
