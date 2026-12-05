"""Builds the requests the golden files pin: today's Chat.payload and claude_request, INSTRUCTIONS swapped for a token."""

import copy
import hashlib
import json
from pathlib import Path

from persona_contexts import CLAUDE_EFFORT, CLAUDE_MODEL, CONTEXTS

from fri import fri_chat, fri_memes

GOLDEN = Path(__file__).parent / 'golden' / 'persona'
TOKEN = '\u0000INSTRUCTIONS\u0000'
HASHED = {'VOICE': fri_chat.VOICE, 'INSTRUCTIONS': fri_chat.INSTRUCTIONS,
          'fri_memes.PERSONA': fri_memes.PERSONA, 'fri_memes.INSTRUCTION': fri_memes.INSTRUCTION}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def tokenize(value):
    """Every exact copy of INSTRUCTIONS inside a string value, as the token (keeps the golden files small)."""
    if isinstance(value, str):
        return value.replace(fri_chat.INSTRUCTIONS, TOKEN)
    if isinstance(value, dict):
        return {key: tokenize(item) for key, item in value.items()}
    return [tokenize(item) for item in value] if isinstance(value, list) else value


def build(name, variant):
    case = CONTEXTS[name]
    context = copy.deepcopy(case['context'])
    payload = fri_chat.Chat(None).payload(case['text'], context)
    if variant == 'chatgpt':
        return tokenize(payload)
    return tokenize(fri_chat.claude_request(payload, context, CLAUDE_MODEL, CLAUDE_EFFORT, flat=variant == 'claude_flat'))


def render(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=1) + '\n'
