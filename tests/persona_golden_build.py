"""Builds the requests the golden files pin: today's Chat.payload and claude_request, INSTRUCTIONS swapped for a placeholder.

Each golden file is the tokenized request; HASHES.json pins the raw, untokenized one."""

import copy
import hashlib
import json
from pathlib import Path

from persona_contexts import CLAUDE_EFFORT, CLAUDE_MODEL, CONTEXTS

HAIKU_MODEL = 'claude-haiku-5-5'

from fri import fri_chat, fri_memes

GOLDEN = Path(__file__).parent / 'golden' / 'persona'
PLACEHOLDER = '\u0000INSTRUCTIONS\u0000'
HASHED = {'VOICE': fri_chat.VOICE, 'INSTRUCTIONS': fri_chat.INSTRUCTIONS,
          'fri_memes.PERSONA': fri_memes.PERSONA, 'fri_memes.INSTRUCTION': fri_memes.INSTRUCTION,
          'fri_memes.CHAT_LINE': fri_memes.CHAT_LINE}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def tokenize(value):
    """Every exact copy of INSTRUCTIONS inside a string value, as the placeholder (keeps the golden files small)."""
    if isinstance(value, str):
        return value.replace(fri_chat.INSTRUCTIONS, PLACEHOLDER)
    if isinstance(value, dict):
        return {key: tokenize(item) for key, item in value.items()}
    return [tokenize(item) for item in value] if isinstance(value, list) else value


def build(name, variant, raw=False):
    """The request for one golden file; raw=True leaves INSTRUCTIONS in place, for the hash of what is really sent."""
    case = CONTEXTS[name]
    context = copy.deepcopy(case['context'])
    payload = fri_chat.Chat(None).payload(case['text'], context)
    if variant != 'chatgpt':
        payload = fri_chat.claude_request(payload, context, HAIKU_MODEL if variant == 'claude_haiku' else CLAUDE_MODEL,
                                          CLAUDE_EFFORT, flat=variant == 'claude_flat')
    return payload if raw else tokenize(payload)


def render(value):
    return json.dumps(value, ensure_ascii=False, indent=1) + '\n'
