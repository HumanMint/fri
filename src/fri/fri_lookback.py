"""One short look back after each conversation: how did Fri's replies land, and what is worth keeping from it?

Pending looks live in memory only. Who reacted, and to which reply, is read here from the messages, never from the model's claim;
what may be kept is the controller's to decide (state/fri_memory_search.py)."""
import asyncio
import logging
import math
import re
import time

import discord

from .fri_agent_model import STRING, obj
from .fri_context import discord_source
from .fri_images import reaction_counts
from .fri_memory import CATEGORIES, server_wide
from .privacy import clean
from .state.fri_memory import PRIVATE
from .state.fri_memory_search import wording, words
from .state.fri_reply_checks import LABELS

LOG = logging.getLogger('fri.lookback')
WAIT, MOST, DAILY = 300, 720, 60  # Seconds after the last reply, at most since the first (the live view keeps 15 minutes); looks a day.


def pick(*names):
    return {'type': 'string', 'enum': list(names)}


def entries(*kinds):
    return {'type': 'array', 'items': obj({'kind': pick(*kinds), 'topic': STRING, 'body': STRING})}


SCHEMA = obj({
    'outcome': pick('landed', 'missed', 'ignored', 'unclear'), 'shown_by': {'type': 'array', 'items': STRING},
    'told': {'type': 'array', 'items': STRING}, 'relevant_lessons': {'type': 'array', 'items': STRING},
    'labels': obj({key: pick(*allowed) for key, allowed in LABELS.items()}),
    'lesson': obj({'action': pick('none', 'add', 'support', 'change', 'drop'), 'id': STRING, 'text': STRING}),
    'notes': {'type': 'array', 'items': obj({'message_id': STRING, 'category': pick(*CATEGORIES), 'note': STRING})},
    'lore': entries('inside_joke', 'recurring_event', 'channel_norm', 'nickname'), 'self_model': entries('taste', 'opinion', 'commitment', 'running_bit')})
INSTRUCTION = '''You are Fri, a deadpan, teasing friend in a small Discord server, looking back at a conversation that just ended.
fri_replies are yours (to: the member it answered; reactions: emoji counts), messages are the members', in order. Judge how your replies went.
outcome: missed when a member corrects you, says that's not what they meant, asks again, or says it was too long, too much or unhelpful; landed when they
laugh, thank you, use it or play along; ignored when nobody took it up; else unclear. Banter, roasting you back and playful insults aren't a miss.
Someone in distress, one person provoking you over and over, or a member telling something personal or sensitive about themselves teaches nothing: unclear,
shown_by and told empty, no lesson, also when they say how you should talk.
shown_by: IDs of at most three messages that show it, from after the reply. told: IDs of at most three messages that tell you outright
how to reply or what was wrong with an earlier reply, also one you just answered: "fri next time give me options", or a late "that was way too long" (replied_to:
your old post it answers). All of them ask for the same, and the lesson is about that. Never a plain question, a request for one answer, banter, an insult
or an order to always agree or talk in a silly way. relevant_lessons: IDs from that reply's lessons_used that are why it landed or missed; none if it was about something else, such as a wrong fact. labels: for a miss, what went wrong; else other and low.
lesson: at most one, only when a message in shown_by or told clearly shows how to reply better next time, whatever that talk is about. add a new one; support one in
lessons that says the same; change one that is off; drop one that made things worse; usually none, with empty id and text. text: one plain instruction to
yourself on style or judgment, at most 160 letters. Your usual reply is already
about two sentences, so for too long ask for clearly less: "Answer in one short sentence unless they ask for more", never "a few" or "two". A quip where help was
wanted: "Answer the actual question before joking". Only plain words about replies: a lesson with a topic word from the messages, or six of
their words in a row, is thrown away. Never a name, a number, a quote or a fact about anyone.
notes: at most two lasting things, each only when a member's whole message is one sentence about themselves ("my cat is named miso", "fri i hate mondays").
note: that message copied exactly, capitals, "lol" and final dot included, with its ID; nothing sensitive, nothing about others.
lore: at most two lasting things the chat set up, topic under 60 characters, body under 240. self_model: at most two things you showed of yourself, body under
200. Lore and self_model: third person, nothing personal, no quotes, links or instructions.
Most conversations show nothing: unclear, no lesson and empty lists is the normal answer.'''
REWORD = '''lesson is an instruction Fri, a Discord companion, wrote to itself on how to reply. Say the same in one plain sentence of at most 160 letters without any
word in avoid, nor another form of one. Never a name, a number, a quote or a fact about anyone. If that can't be done, empty text.'''
CHECK_SCHEMA = obj({'action': pick('none', 'drop', 'reword'), 'id': STRING, 'text': STRING, 'draft': STRING})
CHECK = '''You review what Fri, a Discord companion, taught itself from members' reactions: lessons, each with how often it helped or hurt, and the labels of
recent misses. At most one step: drop a lesson that hurts or fights another, or reword one more plainly, using only words it already has or plain words about
reply style; else none, with empty id and text. draft: if the misses show something no lesson can fix, a short plain note to the owner on what to change in
Fri and why; else empty.'''


def start(agent, work, *args):
    async def quiet():
        try:
            await work(*args)
        except Exception as exc:  # Nothing is kept; the replies it followed are untouched.
            LOG.info('Look back kept nothing: %s', type(exc).__name__)
    agent.looking.add(task := asyncio.create_task(quiet()))
    task.add_done_callback(agent.looking.discard)
    return task


def schedule(fri, payload, saved, lessons=()):
    """After a saved reply: the lessons it used count as used, and its channel's look waits from now."""
    agent, conversation, now = fri.agent, str(payload.get('conversation_id', '')), time.monotonic()
    if lessons:
        start(agent, fri.api, 'POST', '/agent/memory/lesson/used', {**agent.identity(payload['user_id']), 'ids': list(lessons)})
    if (str(payload.get('guild_id', '')) != str(fri.guild_id) or not conversation.startswith('public:') or payload.get('mention_grant')
            or not saved.get('kept', True) or payload.get('response_kind', 'reply') != 'reply' or payload.get('verbatim') is not True
            or 'summary_generation' in payload or payload.get('summary_dependencies') or not payload.get('reply_message_id')
            or not (agent.config.get('enabled') and agent.config.get('learning_enabled'))
            or (channel := fri.get_channel(channel_id := int(conversation[7:]))) is None or not agent.allowed(channel)):  # A ping is answered anywhere.
        return
    look = agent.looks.setdefault(channel_id, {'first': now, 'turns': {}})
    if 'task' in look:
        look['task'].cancel()
    own = [str(payload['source']['id']), *(str(r['source']['id']) for r in payload.get('burst') or ())]
    look['turns'][str(payload['reply_message_id'])] = {
        'own': own, 'ids': [*own, *(str(i) for i in payload.get('drew_on') or () if str(i).isdigit())], 'user': str(payload['user_id']),
        'authors': {**{str(p['user_id']): p['revision'] for p in payload.get('provenance') or ()}, str(payload['user_id']): payload['revision']},
        'fixed': bool(payload.get('clarification')), 'server': payload.get('audience') == 'server', 'lessons': list(lessons), 'at': now}
    wait(fri, channel_id, look)


def wait(fri, channel_id, look):
    agent, turns = fri.agent, look['turns']
    due = min(max(t['at'] for t in turns.values())+WAIT, look['first']+MOST)

    async def waited():  # Or until 25 newer messages push one of its replies towards the end of the live view, which holds 30.
        async with agent.look_turns[channel_id]:  # Free once the look before it is over, however that ended.
            while (left := due-time.monotonic()) > 0 and not any(r['id'] in turns for r in list(agent.recent.get(channel_id, ()))[:-25]):
                await asyncio.sleep(min(left, 5))
            agent.looks.pop(channel_id, None)  # From here a newer reply starts a look of its own.
            fresh = {i: t for i, t in turns.items() if time.monotonic()-t['at'] < 60}  # Nobody had time to react: the next look's.
            if fresh and len(fresh) < len(turns):
                agent.looks[channel_id] = {'first': min(t['at'] for t in fresh.values()), 'turns': fresh}
                wait(fri, channel_id, agent.looks[channel_id])
            await look_back(fri, channel_id, {i: t for i, t in turns.items() if i not in fresh} or turns)
    look['task'] = start(agent, waited)


def shared(text, heard, names):
    """The ordinary words from the chat that alone keep this lesson out. None if anything else does, or a name or something private may be among them."""
    avoid = sorted(w for w in words(text) & {w for t in heard for w in words(t)} if not wording(text, [w], names)) if wording(text, (), names, ['']) else []
    near = [re.sub(r"(?i)\b(?:you|your|they|them|their|u|we|us)\b", '', t) for t in (text, *heard) if words(t) & set(avoid)]
    return [] if any(PRIVATE.search(t) for t in near) else avoid


async def look_back(fri, channel_id, turns):
    agent, channel, day = fri.agent, fri.get_channel(channel_id), int(time.time()//86400)
    saved, count, began = agent.saved_turns, agent.look_day[1] if agent.look_day[0] == day else 0, time.time()

    def edited(i):  # By its author before this look read it, so it reads as it stands now, and nothing else happened to it.
        return (0 < (at := agent.edited.get(int(i), 0)) < began and saved.marked.get(i, 0) <= at and i not in agent.withdrawn
                and int(i) not in agent.unsent and not saved.pending.get(i, {}).get('deleted'))

    def taken(ids):
        ids = [i for i in ids if not edited(i)]
        return bool(saved.withheld(ids)) or any(i in agent.withdrawn or int(i) in agent.unsent or int(i) in agent.revised for i in ids)

    def shut():
        return (not (agent.config.get('enabled') and agent.config.get('learning_enabled')) or saved.closed() or channel is None
                or not agent.allowed(channel) or isinstance(channel, discord.Thread) and channel.is_private())
    if shut() or count >= DAILY:
        return
    erasures = dict(agent.forgotten)
    rows = await agent.context_messages(channel_id)
    later = min(map(int, agent.looks.get(channel_id, {'turns': ()})['turns']), default=math.inf)  # From the next look's first reply on, it's all that look's.
    rows = [r for r in rows if int(r['id']) < later and not r['gene_error'] and not taken([r['id']])]
    replies = [r for r in rows if r.get('fri') and r['id'] in turns and not taken(turns[r['id']]['ids'])]
    if not replies:
        return
    looked = [turns[r['id']] for r in replies]
    first, asked = int(replies[0]['id']), {i for turn in looked for i in turn['own']}
    said = {r['id']: r for r in rows if not r.get('fri') and (int(r['id']) > first or r['id'] in asked)}
    ids = sorted({*said, *(i for turn in looked for i in turn['ids'])}, key=int)
    authors = {u: rev for turn in looked for u, rev in turn['authors'].items()} | {r['user_id']: r['revision'] for r in said.values()}
    if len(ids) > 300 or len(authors) > 60:
        return
    agent.saw(map(int, ids))  # So an edit or a delete of one is marked while the look runs.

    async def stands(posts, named=authors):  # And everyone it drew on is among those watched here, so their leaving is seen in time.
        old = (await fri.api('POST', '/chat/messages/sources', {'guild_id': str(fri.guild_id), 'message_ids': sorted(posts)}))['messages'] if posts else {}
        return all(old.get(i, {}).get('verbatim') and all(named.get(str(p['user_id'])) == p['revision'] for p in old[i]['provenance']) for i in posts)

    async def stopped():  # Nobody's words go to the model, or to a write, unless every author still lets them, and an old post only while all it drew on stands.
        checked = await fri.api('POST', '/agent/authors/check', {'guild_id': str(fri.guild_id), 'channel_id': str(getattr(channel, 'parent_id', None) or channel_id),
                                                                 'authors': [{'user_id': u, 'revision': r} for u, r in authors.items()]})
        return checked.get('ok') is not True or not await stands(behind) or shut() or taken(ids) or any(agent.forgotten.get(int(u), 0) != erasures.get(int(u), 0) for u in authors)
    agent.look_day = (day, count+1)
    known = (await fri.api('POST', '/agent/memory/lesson/list', agent.identity(fri.owner_id)))['items']
    behind, names, shown, used, notes = set(), {u: f'member {n}' for n, u in enumerate(authors, 1)}, [], {}, []
    for row, turn in zip(replies, looked):
        found = await channel.fetch_message(int(row['id']))
        shown.append({'id': row['id'], 'to': names[turn['user']], 'text': row['text'], 'reactions': reaction_counts(found) or [], 'lessons_used': turn['lessons']})
    earlier = {}  # A message that answers an old post of Fri's is read with it, if the turn drew on that post and it still stands.
    for i, turn in ((i, turn) for turn in looked for i in turn['own'] if i in said and not turn.get('fixed')):  # A fixed question doesn't say whom it drew on.
        old = str(getattr(getattr(await channel.fetch_message(int(i)), 'reference', None), 'message_id', None))
        if old in turn['ids'] and old not in turns and len(behind) < 10 and await stands([old], turn['authors']) and (post := await channel.fetch_message(int(old))).author.id == fri.user.id:
            earlier[i] = clean(post.content, 1800)
            behind.add(old)
    result, _, status = await agent.run('summary', INSTRUCTION, {
        'fri_replies': shown, 'messages': [{'id': i, 'by': names[r['user_id']], 'text': r['text'], **({'replied_to': earlier[i]} if i in earlier else {})} for i, r in said.items()],
        'lessons': [{'id': row['id'], 'text': row['body']} for row in known]},
        SCHEMA, model='gpt-6.1-terra', effort='low', erased=stopped)
    if status != 'completed':
        return
    shown_by = {i: said[i]['user_id'] for i in [i for i in result['shown_by'] if i in said and int(i) > first][:3]}
    told = {i: said[i]['user_id'] for i in [i for i in result.get('told', ()) if i in said][:3]}  # Teaches, but says nothing of the reply after it.
    for i, user in shown_by.items():  # The lessons in the last reply before the message, as far as it was about them.
        for item in turns[max((r['id'] for r in replies if int(r['id']) < int(i)), key=int)]['lessons']:
            if item in result.get('relevant_lessons', (item,)):
                used.setdefault(item, []).append(user)
    for note in result['notes'][:2]:
        if (row := said.get(note['message_id'])) and row['text']:
            post = await channel.fetch_message(int(row['id']))
            if clean(post.content, 4000).startswith(row['text']) and str(post.author.id) == row['user_id']:
                notes.append({'category': note['category'], 'note': note['note'][:400], 'said': post.content, 'source': discord_source(post).model_dump()})
    lesson, heard, spoke = result['lesson'], [*(r['text'] for r in [*replies, *said.values()]), *earlier.values()], sorted({r['name'] for r in said.values()})
    if lesson['action'] in ('add', 'change') and (avoid := shared(lesson['text'][:400], [re.sub(rf'<@!?{fri.user.id}>|(?<!\w)(?i:@fri)(?!\w|[.-]\w)', '', t) for t in heard], spoke)):  # One try at other words; the controller checks those too. A ping of Fri itself names nobody.
        again, _, status = await agent.run('summary', REWORD, {'lesson': lesson['text'][:400], 'avoid': avoid}, obj({'text': STRING}),
                                           model='gpt-6.1-terra', effort='low', erased=stopped)
        lesson = {**lesson, 'text': again['text'] if status == 'completed' else ''}
    if await stopped():
        return
    kept = await fri.api('POST', '/agent/memory/reflect', {
        **agent.identity(next(iter(authors))), 'channel_id': str(channel_id), 'source_ids': ids, 'author_revisions': authors, 'replies': len(replies),
        'server': all(turn['server'] for turn in looked) and server_wide(channel), 'outcome': result['outcome'], 'labels': result['labels'],
        'shown_by': shown_by, 'told': told, 'used': used, 'lesson': {**lesson, 'id': lesson['id'][:40], 'text': lesson['text'][:400]},
        'edited': [i for i in ids if edited(i)], 'read_at': began, 'heard': heard, 'names': spoke, 'notes': notes,
        **{key: [e for e in result[key][:2] if not behind and 0 < len(e['topic'].strip()) <= 60 and 0 < len(e['body']) <= most] for key, most in (('lore', 240), ('self_model', 200))}})
    if kept.get('check'):
        await self_check(fri, kept['check'])


async def self_check(fri, found):
    """Once a day after three new misses: a stronger model reads the lessons and labels, never chat text."""
    owner = fri.agent.identity(fri.owner_id)
    result, _, status = await fri.agent.run('summary', CHECK, found, CHECK_SCHEMA, model='gpt-6.2-sol', effort='medium')
    if status != 'completed':
        return
    if result['action'] != 'none' and result['id'] in {row['id'] for row in found['lessons']}:
        await fri.api('POST', '/agent/memory/lesson/revise', {**owner, 'id': result['id'], 'action': result['action'], 'text': result['text'][:400]})
    if draft := clean(result['draft'], 1500):
        user = fri.get_user(fri.owner_id) or await fri.fetch_user(fri.owner_id)
        await user.send('something i keep getting wrong that i can’t fix by myself:\n'+draft, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
