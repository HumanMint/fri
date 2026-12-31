"""The memory tools Fri calls (search, remember, forget) and its reflection after a reply in a public channel."""
import asyncio
import logging
import time

import discord

from .fri_agent_model import STRING, obj
from .fri_context import discord_source
from .fri_errors import ControllerRejected
from .fri_member_summary import usable as summaries_usable
from .fri_memory import note_key, said_to_everyone, server_wide
from .fri_reports import privacy_change
from .fri_turn_withdrawal import UNDATED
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
    tools, ctx = {} if actions.agent.saved_turns.closed() else {'search_memory': {}}, actions.turn_context
    listed = {r['channel_id'] for r in ctx.get('gene_receipts', ())}  # Every turn starts with these in its sources.
    replying = (actions.conversation or {}).get('reply_target') or getattr(actions.event, 'reference', None)
    if not (actions.private_evidence or replying):
        tools.update(remember={}, forget={})
    elif replying and not (ctx.get('searched') or ctx.get('invited_context') or actions.reads or actions.sources - listed or actions.revisions or actions.overview
                           or actions.history.evidence):  # A Reply is private_evidence from the start, so this asks what was read since.
        tools.update(remember={})
    ctx.setdefault('note_counts', ['offered'] if 'remember' in tools else [])
    return tools


async def execute(actions, action):
    kind, ctx = action['kind'], actions.turn_context or {}
    if kind not in available(actions) or not ctx.get('fence'):
        return {'blocked': 'That capability is unavailable in this conversation.'}
    actions.private_evidence |= kind == 'search_memory'  # Before any wait: what it reads can't be copied into a write.
    ctx['searched'] = ctx.get('searched') or kind == 'search_memory'  # Even one that finds nothing.
    original = await actions.event.channel.fetch_message(actions.event.id)
    if original.author.id != actions.user or original.webhook_id or original.content != actions.event.content or (
            kind == 'forget' and original.reference is not None):
        return {'blocked': CHANGED}
    if kind == 'search_memory':
        return await search(actions, action, ctx['fence'])
    try:
        return {'blocked': CHANGED} if taken_back(actions) else await (remember if kind == 'remember' else forget)(actions, action, original, ctx)
    except ControllerRejected as exc:
        if kind == 'remember':
            ctx['note_counts'].append('refused_words' if 'own words' in str(exc) else 'refused_other')
        return {'blocked': str(exc)}


async def search(actions, action, fence):
    fri, agent, turns, out = actions.fri, actions.agent, actions.agent.saved_turns, {'kind': 'search_memory', 'turns': [], 'notes': [], 'summary': []}
    public = sorted(k for k, ch in (await actions.channels(fresh=True, around=True, memes=False)).items() if server_wide(ch))[:100]
    found = await fri.api('POST', '/chat/memory/search', {**actions.scope, 'query': action['query'], 'scope': action.get('scope') or 'all', 'public_channel_ids': public})
    usable, shown, messages = summaries_usable(fri), fence.setdefault('shown', set()), fence.setdefault('messages', set())

    def observe(scope, provenance):
        for item in provenance:
            actions.observe(scope, int(item['user_id']), item['revision'])

    def taken(ids):  # Withdrawn, deleted or edited since this turn began.
        return any(i in agent.withdrawn or i.isdigit() and (int(i) in agent.unsent or int(i) in agent.revised) for i in map(str, ids))

    def saw(ids):  # As ints, as every other read adds them: so a delete or edit of one while the turn runs withholds it (see Agent.reply_once).
        messages.update(numbers := [int(i) for i in ids if str(i).isdigit()])
        agent.saw(numbers)
    for hit in found['turns']:
        ids = [str(i) for i in hit['message_ids']]
        drew, unknown = turns.depends_on(ids) if hit.get('reply') else (set(), False)  # A reply may repeat what a withheld message said.
        quoted = hit.get('reply') and any(str(s['user_id']) == str(actions.user) for s in hit.get('summaries', ()))
        if (turns.withheld(ids) or taken(ids) or turns.withheld(drew) or taken(drew) or (turns.pending and unknown)
                or quoted and usable and turns.summary_sources(UNDATED, actions.user)):
            continue
        if hit.get('summaries') and not usable:
            hit.update(reply='', summaries=[])
        if hit.get('reply'):  # What it drew on stays a dependency of this turn: a later edit or delete withholds it.
            deps = fence.setdefault('dependencies', {'messages': set(), 'unknown': False, 'summary': None})
            deps.update(messages=deps['messages'] | drew, unknown=deps['unknown'] or unknown, summary=deps['summary'] or (UNDATED if quoted else None))
            saw(drew)
        observe(getattr(fri.get_channel(int(hit['channel_id'])), 'parent_id', None) or int(hit['channel_id']),
                [{'user_id': hit['user_id'], 'revision': hit['author_revision']}, *hit['provenance']])
        actions.sources.add(hit['channel_id'])
        saw(ids)
        fence.setdefault('summary_dependencies', set()).update((str(s['user_id']), int(s['generation'])) for s in hit.get('summaries', ()))
        shown.update({hit['conversation_id']} - {actions.scope['conversation_id']})  # Open to everyone still, right before delivery.
        out['turns'].append({k: hit[k] for k in ('channel_id', 'input', 'reply', 'at')})
    for note in found['notes']:
        sources, origin = note.get('sources'), note.get('origin')
        place = origin if note['scope'] == 'server' else note['scope']  # Where it was said, for a server note or one from a public channel.
        public = str(place or '').startswith('public:')
        if ((note['scope'] == 'server' or public) and not said_to_everyone(fri.get_channel, place) or taken(sources or ())
                or turns.withholding() and (sources is None or turns.withheld(sources))):
            continue
        if public:
            shown.add(place)
            actions.sources.add(place[7:])
        observe(fri.workshop_id, note['provenance'])
        saw(sources or ())
        out['notes'].append({k: note[k] for k in ('category', 'evidence', 'scope')})
    for item in found['summary']:
        if usable and (not actions.public or server_wide(actions.event.channel) and not fence.get('restricted')) and not turns.summary_sources(item, actions.user) \
                and all(fri.readable(o, actions.guild) for o in item['origins']):
            if actions.public:
                shown.add(actions.scope['conversation_id'])
            fence.setdefault('dependencies', {'messages': set(), 'unknown': False, 'summary': None})['summary'] = item
            observe(fri.workshop_id, item['provenance'])
            fence.setdefault('summary_generation', item['generation'])
            fence.setdefault('summarized', set()).update(item['origins'])
            shown.update(item['origins'])
            out['summary'].append({'text': item['text']})
    return out


async def remember(actions, action, original, ctx):
    server = actions.public and server_wide(actions.event.channel) and ctx.get('audience') == 'server' and not ctx['fence'].get('restricted')
    saved = await actions.fri.api('POST', '/chat/memory/remember', {**actions.scope, 'source': discord_source(actions.event).model_dump(), 'revision': actions.revision,
        'category': action['category'], 'note': action['note'], 'request_text': original.content.replace('<@!', '<@').replace(f'<@{actions.fri.user.id}>', 'fri'), 'audience': 'server' if server else 'conversation', **actions.summary_generation()})
    ctx['note_counts'].append('saved')
    return {'kind': 'remember', **saved, 'saved': True}


async def forget(actions, action, original, ctx):
    agent, user = actions.agent, actions.user
    before = agent.forgotten.get(user, 0)  # Before the wait: an erasure meanwhile is not this one's to absorb.
    with privacy_change(agent):  # Owner reports wait for it (fri #390).
        res = await actions.fri.api('POST', '/chat/memory/forget', {**actions.scope, 'source': discord_source(actions.event).model_dump(), 'revision': actions.revision,
                                                                    'query': action['note'], 'category': action.get('category') or '', 'request_text': original.content})
    if 'blocked' in res or res.get('new_revision') != actions.revision + 1 or agent.forgotten.get(user, 0) != before:
        return res  # Moved by something else too: nothing is handed over, so the turn fails closed.
    gone, fence, memory, revision = res['removed'], ctx['fence'], ctx['personal_memory'], res['new_revision']
    agent.forget(user)  # Its one erasure is the new baseline; any other, or another revision, still stops the turn.
    actions.revision = ctx['revision'] = fence['turn']['revision'] = revision
    fence['erased'] = lambda read=False: agent.erasure(user, before+1, revision if read else None)
    fence['erased_now'] = lambda: agent.forgotten.get(user, 0) != before+1
    fence['forgotten_baseline'] = (before+1, revision)  # The one change Agent.reply_once absorbs (see ChatResult).
    ctx['turns'], ctx['member_summary'], ctx['pending'] = [], None, None  # What read the removed note, or the summary it fed, goes with it.
    ctx['recent'] = [r for r in ctx.get('recent') or () if r.get('user_id') != str(user) and str(user) not in {p['user_id'] for p in r.get('provenance', ())}]
    fence['summary_dependencies'] = {p for p in fence.get('summary_dependencies', ()) if p[0] != str(user)}
    fence.get('dependencies', {}).update(summary=None)
    fence.pop('carried_answers', None), fence.pop('summary_generation', None), fence.pop('summarized', None)
    ctx['elsewhere'] = [] if gone['scope'] == 'server' else ctx.get('elsewhere', [])
    for key in ('server_lore', 'self_model'):
        ctx[key] = [r for r in ctx.get(key) or () if str(user) not in r['author_revisions']]
    words = gone['evidence'].casefold()
    memory['notes'] = [n for n in memory['notes'] if not (words in (other := (n.get('evidence') or '').casefold()) or other in words)]
    kept = {note_key(n) for n in memory['notes']}
    ctx.update({key: {k: v for k, v in ctx[key].items() if k in kept} for key in ('note_sources', 'profile_origins') if ctx.get(key) is not None})
    return {'kind': 'forget', 'removed': gone}


def schedule_reflect(fri, payload, saved):
    agent, conversation, now = fri.agent, str(payload.get('conversation_id', '')), time.time()
    if (agent is None or str(payload.get('guild_id', '')) != str(fri.guild_id) or payload.get('audience') != 'server' or not conversation.startswith('public:')
            or payload.get('mention_grant') or not saved.get('kept', True) or payload.get('response_kind', 'reply') != 'reply' or payload.get('verbatim') is not True
            or 'summary_generation' in payload or payload.get('summary_dependencies')  # Not from what it read of a member's summary.
            or not (agent.config.get('enabled') and agent.config.get('learning_enabled')) or agent.saved_turns.withholding()):
        return
    ids = list(dict.fromkeys([str(payload['source']['id']), *(str(r['source']['id']) for r in payload.get('burst') or ()), *(str(i) for i in payload.get('drew_on') or () if str(i).isdigit())]))
    authors = {**{str(p['user_id']): p['revision'] for p in payload.get('provenance') or ()}, str(payload['user_id']): payload['revision']}
    day, count = agent.reflect_day
    count = count if day == int(now//86400) else 0
    agent.reflect_cooldowns = {k: t for k, t in agent.reflect_cooldowns.items() if now-t < 60}
    if len(ids) > 20 or len(authors) > 20 or count >= 60 or conversation in agent.reflect_cooldowns:
        return
    agent.reflect_day, agent.reflect_cooldowns[conversation] = (int(now//86400), count+1), now
    agent.reflect_tasks.add(task := asyncio.create_task(reflect(fri, payload, ids, authors)))
    task.add_done_callback(agent.reflect_tasks.discard)


async def reflect(fri, payload, ids, authors):
    agent, turns, channel_id = fri.agent, fri.agent.saved_turns, int(payload['conversation_id'].split(':', 1)[1])
    erasures = {u: agent.forgotten.get(int(u), 0) for u in authors}
    await asyncio.sleep(SETTLE)

    async def gone():  # Before the model request and again before the write.
        return not (agent.config.get('enabled') and agent.config.get('learning_enabled') and server_wide(fri.get_channel(channel_id))
                    and not turns.withheld(ids) and not turns.closed() and all(agent.forgotten.get(int(u), 0) == n for u, n in erasures.items()))

    async def allowed():  # Nobody's words go to the model, or to a write, unless every author still lets them.
        parent = getattr(fri.get_channel(channel_id), 'parent_id', None) or channel_id
        checked = await fri.api('POST', '/agent/authors/check', {'guild_id': str(fri.guild_id), 'channel_id': str(parent), 'authors': [{'user_id': u, 'revision': r} for u, r in authors.items()]})
        return checked.get('ok') is True and not await gone()
    try:
        if await gone() or not await allowed():
            return
        result, _, status = await agent.run('summary', INSTRUCTION, {'message': payload['input'], 'fri_reply': payload['reply']}, SCHEMA, model='gpt-6-luna', effort='low', erased=gone)
        if status != 'completed' or not (result.get('lore') or result.get('self_model')) or not await allowed():
            return
        await fri.api('POST', '/agent/memory/reflect', {**agent.identity(payload['user_id']), 'channel_id': str(channel_id), 'source_ids': ids, 'author_revisions': authors, 'lore': result['lore'][:2], 'self_model': result['self_model'][:2]})
    except Exception as exc:  # A pass that fails keeps nothing; the reply it followed is untouched.
        LOG.info('Reflection kept nothing: %s', type(exc).__name__)
