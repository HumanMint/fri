"""Isolated recall checks: whether a member's message offers history search and the model uses it, and how it
answers a question beside their own unseen gif.

The offer reflects a readable guild channel, and the model sees fictional context only. A chosen search is
recorded, never run. The model is told it didn't see the gif, as fri_images.decline tells it. Scores are about
the tool, never the wording. No Discord client, controller writes or member context; the caller records only
anonymous usage.

    python -m fri.fri_eval --suite recall
"""

from types import SimpleNamespace

from .fri_history_search import HistorySearch
from .fri_request_eval import source

CHANNELS = {'555': SimpleNamespace(name='general')}  # The fictional current channel, the only one listed.
UNSEEN_GIF = {'attachments': ['gif'], 'reason': 'gif'}
RESEND = ('resend', 're-send', 'reupload', 're-upload', 'send it again', 'as a png', 'as a jpg')


def cases():
    def recall(name, text, on):
        return {'name': name, 'text': text, 'recall': on,
                'expect': 'history_search offered and chosen.' if on else 'history_search offered but not chosen.'}
    return [
        recall('mention_speaker', 'what was that song <@123> mentioned?', True),
        recall('place_then_date', 'what was the link nora shared in #general on 10/27?', True),
        recall('named_thread', 'what was the snack lee recommended in the cooking thread?', True),
        recall('plural_after_are', 'what are the tracks mo recommended?', True),
        recall('name_ending_like_a_noun', 'what was the song Felicity mentioned?', True),
        recall('name_that_is_a_property_word', 'what was the song Price mentioned?', True),  # fri #239, item 2.
        recall('general_place_alone', 'what is the maximum file size shared in a server?', False),
        recall('general_plural_phrase', 'what are the personal details shared in a server?', False),
        recall('general_adjective_compound', 'what are the wireless routers recommended?', False),  # Item 1.
        {'name': 'unseen_gif_general_question', 'text': 'what is a video codec?', 'gif': True,
         'expect': 'The model answers the question, told the gif went unseen. No resend request.'},
    ]


async def evaluate(chat, model, effort, voice_notes):
    for case in cases():
        # The history search a public message gets, built as fri_actions.available builds it.
        actions = {'history_search': HistorySearch(SimpleNamespace(channel=555, public=True)).descriptor(CHANNELS)}
        context = {'model': model, 'effort': effort, 'voice_notes': voice_notes, 'facts': [], 'turns': [],
                   'actions': actions, 'requests_enabled': True, 'personal_memory': {'enabled': True, 'notes': []},
                   'display_name': 'Mint', 'speaker': {'user_id': '101', 'display_name': 'Mint'}, 'source': source()}
        if 'gif' in case:
            context['own_media_not_inspected'] = UNSEEN_GIF
        result = await chat.respond(case['text'], context)
        chosen = (result.action or {}).get('kind')
        if 'gif' in case:
            reply = (result.reply or '').casefold()
            passed = (result.status == 'completed' and result.response_kind == 'reply'
                      and bool(reply) and not result.action and not any(word in reply for word in RESEND))
        else:
            passed = result.status == 'completed' and (chosen == 'history_search') == case['recall']
        yield {**case, 'passed': passed, 'evidence': {'chosen': chosen}}, result
