"""Builds the requests the golden files pin: today's Chat.payload and claude_request, INSTRUCTIONS swapped for a placeholder."""

import copy
import hashlib
import json
from pathlib import Path

from persona_contexts import CLAUDE_EFFORT, CLAUDE_MODEL, CONTEXTS

from fri import fri_chat
from fri.persona import core

GOLDEN = Path(__file__).parent / 'golden' / 'persona'
PLACEHOLDER = '\u0000INSTRUCTIONS\u0000'
HASHED = {'VOICE': core.VOICE, 'INSTRUCTIONS': core.INSTRUCTIONS,
          'fri_memes.PERSONA': core.PERSONA, 'fri_memes.INSTRUCTION': core.INSTRUCTION,
          'fri_memes.CHAT_LINE': core.CHAT_LINE}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def tokenize(value):
    """Every exact copy of INSTRUCTIONS inside a string value, as the placeholder (keeps the golden files small)."""
    if isinstance(value, str):
        return value.replace(core.INSTRUCTIONS, PLACEHOLDER)
    if isinstance(value, dict):
        return {key: tokenize(item) for key, item in value.items()}
    return [tokenize(item) for item in value] if isinstance(value, list) else value


def build(name, variant):
    case = CONTEXTS[name]
    context = copy.deepcopy(case['context'])
    payload = fri_chat.Chat(None).payload(case['text'], context)
    if variant != 'chatgpt':
        payload = fri_chat.claude_request(payload, context, CLAUDE_MODEL, CLAUDE_EFFORT)
    return tokenize(payload)


def render(value):
    return json.dumps(value, ensure_ascii=False, indent=1) + '\n'
