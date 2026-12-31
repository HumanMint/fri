"""The memory tools Fri calls (search, remember, forget)."""
import discord

from .fri_context import discord_source
from .fri_errors import ControllerRejected
from .fri_member_summary import usable as summaries_usable
from .fri_memory import note_key, said_to_everyone, server_wide
from .fri_reports import privacy_change
from .fri_turn_withdrawal import UNDATED
from .fri_workspace import taken_back

CHANGED = 'Your original request changed. Send a fresh message.'


def available(actions):
    if (not isinstance(actions.event, discord.Message) or actions.guild != actions.fri.guild_id or getattr(actions.invitation, 'outside', False)
            or not (actions.turn_context or {}).get('personal_memory', {}).get('enabled')):
        return {}
    tools, ctx = {} if actions.agent.saved_turns.closed() else {'search_memory': {}}, actions.turn_context
    listed = {r['channel_id'] for r in ctx.get('gene_receipts', ())}  # Every turn starts with these in its sources.
    replying = (actions.conversation or {}).get('reply_target') or getattr(actions.event, 'reference', None) or ctx.get('invited_context')  # Or a ping.
    if not (actions.private_evidence or replying):
        tools.update(remember={}, forget={})
    elif replying and not (ctx.get('searched') or actions.reads or actions.sources - listed or actions.revisions or actions.overview
                           or actions.history.evidence):  # These are private_evidence from the start, so this asks what was read since.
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
        'category': action['category'], 'note': action['note'], 'request_text': original.content, 'audience': 'server' if server else 'conversation', **actions.summary_generation()})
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
