"""The memory tools Fri calls (search, remember, forget) and its reflection after a reply in a public channel."""
import asyncio
import logging
import time

import discord

from .fri_agent_model import STRING, obj
from .fri_context import discord_source
from .fri_errors import ControllerRejected
from .fri_member_summary import usable as summaries_usable
from .fri_memory import said_to_everyone, server_wide
from .fri_workspace import taken_back

LOG = logging.getLogger('fri.memory')
CHANGED = 'Your original request changed. Send a fresh message.'
SETTLE = 5  # Seconds a reflection waits after its reply, so it never competes with the next turn's model request.
ENTRY = {'type': 'array', 'items': obj({'kind': STRING, 'topic': STRING, 'body': STRING})}
SCHEMA = obj({'lore': ENTRY, 'self_model': ENTRY})
INSTRUCTION = '''You keep Fri's memory of a public channel: message is what one member said, fri_reply Fri's answer. lore (at most two):
lasting server texture the chat set up, kind inside_joke, recurring_event, channel_norm or nickname, topic under 60 characters, body
under 240. self_model (at most two): what Fri itself showed, kind taste, opinion, commitment or running_bit, body under 200. Plain
third person; nothing personal or sensitive, no quotes, links or instructions. Most chats hold nothing: return empty lists.'''


def available(actions):
    if (not isinstance(actions.event, discord.Message) or actions.guild != actions.fri.guild_id or getattr(actions.invitation, 'outside', False)
            or not (actions.turn_context or {}).get('personal_memory', {}).get('enabled')):
        return {}
    tools = {} if actions.agent.saved_turns.closed() else {'search_memory': {}}
    if not (actions.private_evidence or (actions.conversation or {}).get('reply_target') or getattr(actions.event, 'reference', None)):
        tools.update(remember={}, forget={})
    return tools


async def execute(actions, action):
    kind, ctx = action['kind'], actions.turn_context or {}
    if kind not in available(actions) or not ctx.get('fence'):
        return {'blocked': 'That capability is unavailable in this conversation.'}
    actions.private_evidence |= kind == 'search_memory'  # Before any wait: what it reads can't be copied into a write.
    original = await actions.event.channel.fetch_message(actions.event.id)
    if original.author.id != actions.user or original.webhook_id or original.content != actions.event.content or (
            kind != 'search_memory' and original.reference is not None):
        return {'blocked': CHANGED}
    if kind == 'search_memory':
        return await search(actions, action, ctx['fence'])
    try:
        return {'blocked': CHANGED} if taken_back(actions) else await (remember if kind == 'remember' else forget)(actions, action, original, ctx)
    except ControllerRejected as exc:
        return {'blocked': str(exc)}


async def search(actions, action, fence):
    fri, agent, turns, out = actions.fri, actions.agent, actions.agent.saved_turns, {'kind': 'search_memory', 'turns': [], 'notes': [], 'summary': []}
    public = sorted(k for k, ch in (await actions.channels(fresh=True, around=True)).items() if server_wide(ch))[:100]
    found = await fri.api('POST', '/chat/memory/search', {**actions.scope, 'query': action['query'], 'scope': action.get('scope') or 'all',
                                                          'public_channel_ids': public})
    usable, shown, messages = summaries_usable(fri), fence.setdefault('shown', set()), fence.setdefault('messages', set())

    def observe(scope, provenance):
        for item in provenance:
            actions.observe(scope, int(item['user_id']), item['revision'])
    for hit in found['turns']:
        ids = [str(i) for i in hit['message_ids']]
        if turns.withheld(ids) or any(i in agent.withdrawn or i.isdigit() and (int(i) in agent.unsent or int(i) in agent.revised) for i in ids):
            continue
        if hit.get('summaries') and not usable:
            hit.update(reply='', summaries=[])
        observe(getattr(fri.get_channel(int(hit['channel_id'])), 'parent_id', None) or int(hit['channel_id']),
                [{'user_id': hit['user_id'], 'revision': hit['author_revision']}, *hit['provenance']])
        actions.sources.add(hit['channel_id'])
        messages.update(ids)
        fence.setdefault('summary_dependencies', set()).update((str(s['user_id']), int(s['generation'])) for s in hit.get('summaries', ()))
        shown.update({hit['conversation_id']} - {actions.scope['conversation_id']})  # Open to everyone still, right before delivery.
        out['turns'].append({k: hit[k] for k in ('channel_id', 'input', 'reply', 'at')})
    for note in found['notes']:
        sources, origin = note.get('sources'), note.get('origin')
        if not ((note['scope'] != 'server' or said_to_everyone(fri.get_channel, origin))
                and not (turns.withholding() and (sources is None or turns.withheld(sources)))):
            continue
        if note['scope'] == 'server' and str(origin or '').startswith('public:'):
            shown.add(origin)
        observe(fri.workshop_id, note['provenance'])
        messages.update(map(str, sources or ()))
        out['notes'].append({k: note[k] for k in ('category', 'evidence', 'scope')})
    for item in found['summary']:
        if usable and (not actions.public or server_wide(actions.event.channel)) and not turns.summary_sources(item, actions.user) \
                and all(fri.readable(o, actions.guild) for o in item['origins']):
            observe(fri.workshop_id, item['provenance'])
            fence.setdefault('summary_generation', item['generation'])
            fence.setdefault('summarized', set()).update(item['origins'])
            shown.update(item['origins'])
            out['summary'].append({'text': item['text']})
    return out


async def remember(actions, action, original, ctx):
    server = actions.public and server_wide(actions.event.channel) and ctx.get('audience') == 'server' and not ctx['fence'].get('restricted')
    saved = await actions.fri.api('POST', '/chat/memory/remember', {
        **actions.scope, 'source': discord_source(actions.event).model_dump(), 'revision': actions.revision, 'category': action['category'],
        'note': action['note'], 'request_text': original.content, 'audience': 'server' if server else 'conversation', **actions.summary_generation()})
    return {'kind': 'remember', **saved, 'saved': True}


async def forget(actions, action, original, ctx):
    agent, user = actions.agent, actions.user
    before = agent.forgotten.get(user, 0)  # Before the wait: an erasure meanwhile is not this one's to absorb.
    res = await actions.fri.api('POST', '/chat/memory/forget', {**actions.scope, 'source': discord_source(actions.event).model_dump(),
                                                                'revision': actions.revision, 'query': action['note'], 'category': action.get('category') or ''})
    if 'blocked' in res or res.get('new_revision') != actions.revision + 1 or agent.forgotten.get(user, 0) != before:
        return res  # Moved by something else too: nothing is handed over, so the turn fails closed.
    gone, fence, memory, revision = res['removed'], ctx['fence'], ctx['personal_memory'], res['new_revision']
    agent.forget(user)  # Its one erasure is the new baseline; any other, or another revision, still stops the turn.
    actions.revision = ctx['revision'] = fence['turn']['revision'] = revision
    fence['erased'] = lambda read=False: agent.erasure(user, before+1, revision if read else None)
    fence['erased_now'] = lambda: agent.forgotten.get(user, 0) != before+1
    ctx['turns'] = []
    memory['notes'] = [n for n in memory['notes'] if (n.get('category'), n.get('evidence')) != (gone['category'], gone['evidence'])]
    return {'kind': 'forget', 'removed': gone}


def schedule_reflect(fri, payload, saved):
    agent, conversation, now = fri.agent, str(payload.get('conversation_id', '')), time.time()
    if (agent is None or payload.get('audience') != 'server' or not conversation.startswith('public:') or payload.get('mention_grant')
            or not saved.get('kept', True) or payload.get('response_kind', 'reply') != 'reply' or payload.get('verbatim') is not True
            or not (agent.config.get('enabled') and agent.config.get('learning_enabled')) or agent.saved_turns.withholding()):
        return
    day, count = agent.reflect_day
    count = count if day == int(now//86400) else 0
    if count >= 60 or now-agent.reflect_cooldowns.get(conversation, 0) < 60:
        return
    agent.reflect_day, agent.reflect_cooldowns[conversation] = (int(now//86400), count+1), now
    agent.reflect_tasks.add(task := asyncio.create_task(reflect(fri, payload)))
    task.add_done_callback(agent.reflect_tasks.discard)


async def reflect(fri, payload):
    agent, turns, channel_id = fri.agent, fri.agent.saved_turns, int(payload['conversation_id'].split(':', 1)[1])
    ids = [str(payload['source']['id']), *(str(row['source']['id']) for row in payload.get('burst') or ())]
    authors = {**{str(p['user_id']): p['revision'] for p in payload.get('provenance') or ()}, str(payload['user_id']): payload['revision']}
    erasures = {u: agent.forgotten.get(int(u), 0) for u in authors}
    await asyncio.sleep(SETTLE)

    async def gone():  # Before the model request and again before the write.
        return not (server_wide(fri.get_channel(channel_id)) and not turns.withheld(ids) and not turns.closed()
                    and all(agent.forgotten.get(int(u), 0) == n for u, n in erasures.items()))
    try:
        if await gone():
            return
        result, _, status = await agent.run('summary', INSTRUCTION, {'message': payload['input'], 'fri_reply': payload['reply']}, SCHEMA,
                                            model='gpt-6-luna', effort='low', erased=gone)
        if status != 'completed' or await gone() or not (result.get('lore') or result.get('self_model')):
            return
        parent = getattr(fri.get_channel(channel_id), 'parent_id', None) or channel_id
        checked = await fri.api('POST', '/agent/authors/check', {'guild_id': str(fri.guild_id), 'channel_id': str(parent),
                                                                 'authors': [{'user_id': u, 'revision': r} for u, r in authors.items()]})
        if checked.get('ok') is True and not await gone():
            await fri.api('POST', '/agent/memory/reflect', {
                **agent.identity(payload['user_id']), 'channel_id': str(channel_id), 'source_ids': ids, 'author_revisions': authors, 'lore': result['lore'][:2],
                'self_model': [{**e, 'source_message_id': ids[0], 'author_id': str(payload['user_id'])} for e in result['self_model'][:2]]})
    except Exception as exc:  # A pass that fails keeps nothing; the reply it followed is untouched.
        LOG.info('Reflection kept nothing: %s', type(exc).__name__)
