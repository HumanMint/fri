"""End-to-end synthetic replay scenarios."""

import json

from .harness import (
    FRI,
    GAMING,
    GUILD,
    OUTSIDE,
    OWNER,
    Check,
    Deny,
    FailNextDelivery,
    Inspect,
    Say,
    Scenario,
    Wait,
    act,
    placeholder,
    quiet,
    react,
    reply,
    web,
)

BO, ASH, KIT = 20, 30, 40
PING = f'<@{FRI}>'


def route(replay, label):
    return replay.step(label).route()


def first_call(replay, label):
    return replay.step(label).conversation()[0]


def answered(replay, label):
    return replay.step(label).answered()


def placeholder_only(replay, label):
    return all(placeholder(turn['reply']) for turn in replay.retained(label))


CLOSING = Scenario(
    'closing_after_completed_answer',
    'A completed answer followed by an exact closing gets a local reaction, not another model call.',
    [Say(BO, 'fri how do i see whats queued', label='ask'), Wait(20), Say(BO, 'gotcha', label='close')],
    {'conversation': [reply('say "fri controls" and hit queue', allow_closing=True)]},
    [Check('question gets a model text reply', lambda r: route(r, 'ask')['kind'] == 'model' and answered(r, 'ask')),
     Check('completed answer is stored as the reply text', lambda r: route(r, 'ask')['stored'] == ['reply-text']),
     Check('exact closing skips inference with one reaction',
           lambda r: route(r, 'close')['kind'] == 'local-closing' and route(r, 'close')['model_calls'] == 0
           and route(r, 'close')['reaction'] == '👍'),
     Check('closing acknowledgment gets no text reply', lambda r: route(r, 'close')['outcome'] in ('react', 'silent'))])

OPEN_QUESTION = Scenario(
    'closing_after_open_question',
    'If the last reply asked something, "gotcha" reaches the model even if allow_closing was set.',
    [Say(BO, 'fri should i run the modpack on the vps', label='ask'), Wait(20), Say(BO, 'gotcha', label='close')],
    {'conversation': [reply('want me to check how much ram it has first?', allow_closing=True), quiet()]},
    [Check('open question disables the closing shortcut',
           lambda r: route(r, 'close')['kind'] == 'model' and route(r, 'close')['conversation_calls'] == 1),
     Check('the follow-up turn may stay quiet', lambda r: first_call(r, 'close')['quiet_allowed'])])

WEB_CLARIFICATION = Scenario(
    'web_clarification_followup',
    'One clarifying question, then an unaddressed answer continues the same public lookup.',
    [Say(BO, 'fri how are the lakers doing', label='ask'),
     Inspect('pending', lambda r: r.stored(BO)['pending'] is not None), Wait(30),
     Say(BO, 'this season', label='answer')],
    {'conversation': [act('clarify', goal='web', topic='how are the lakers doing',
                          question='this season or last night?'),
                      act('web_search', query='this season'),
                      reply('30-12 so far, third in the west')],
     'web': [web('The Lakers are 30-12 this season, third in the West.', 'https://www.nba.com/standings')]},
    [Check('ask gets a reply', lambda r: answered(r, 'ask')),
     Check('clarification is held for the follow-up',
           lambda r: route(r, 'ask')['tools'] == ['clarify'] and route(r, 'ask')['clarification']
           and r.inspections['pending']),
     Check('unaddressed answer continues without new social admission',
           lambda r: route(r, 'answer')['admission'] == ['/chat/operations/admit']),
     Check('continuation offers only web_search',
           lambda r: first_call(r, 'answer')['offered_actions'] == ['web_search']),
     Check('one public lookup, then a text answer',
           lambda r: route(r, 'answer')['tools'] == ['web_search'] and answered(r, 'answer')
           and sum(m['kind'] == 'web' for m in r.step('answer').model) == 1),
     Check('pending question is consumed and research retained',
           lambda r: r.stored(BO)['pending'] is None and bool(r.stored(BO)['web_research']))])

OUTSIDE_MENTION = Scenario(
    'outside_mention_forced_text',
    'An @mention outside configured channels gets one text reply with bounded nearby context.',
    [Say(ASH, 'that patch notes meme is so real', channel=OUTSIDE, label='before'), Wait(60),
     Say(BO, PING + ' thoughts on that', channel=OUTSIDE, label='ping'), Deny(OUTSIDE, BO), Wait(60),
     Say(BO, PING + ' you there?', channel=OUTSIDE, label='denied')],
    {'conversation': [react('😂')]},
    [Check('chatter outside configured channels is never observed', lambda r: route(r, 'before')['kind'] == 'ignored'),
     Check('ping is admitted once as a mention', lambda r: route(r, 'ping')['admission'] == ['/chat/mentions/admit']),
     Check('mention gets a generated text answer, never a reaction', lambda r: answered(r, 'ping')),
     Check('provider sees a text-only schema and the one nearby message',
           lambda r: first_call(r, 'ping')['text_only']
           and first_call(r, 'ping')['fields']['invited_channel_context'] == 1),
     Check('outside channel never joins ambient scope',
           lambda r: OUTSIDE not in r.agent.recent and all(key[0] != OUTSIDE for key in r.agent.active)),
     Check('controller keeps only a neutral mention placeholder', lambda r: route(r, 'ping')['stored'] == ['breadcrumb']),
     Check('nearby text is not stored', lambda r: 'patch notes' not in json.dumps(r.stored(BO, OUTSIDE))),
     Check('member without channel access gets nothing', lambda r: route(r, 'denied')['kind'] == 'ignored')])

KEYWORDS = Scenario(
    'keyword_routing',
    'Local intercepts handle usage, memory, and owner controls before the conversation model.',
    [Say(OWNER, 'fri show my token usage', label='usage'),
     Say(OWNER, 'fri lol the token usage today is crazy', label='casual'),
     Say(BO, 'fri what do you remember about me?', label='memory'),
     Say(OWNER, 'fri have you been learning anything', label='learning'),
     Say(OWNER, 'fri make your tone a bit drier', label='tone'),
     Say(OWNER, "fri you'd be a terrible model lol", label='banter')],
    {'conversation': [reply('wallet in shambles'), reply('a bit, mostly game chatter'), reply('and yet here you are')],
     'internal': [{'answer': 'settings_change'}, {'explanation': 'drier voice', 'changes': [
         {'key': 'voice_notes', 'json_value': json.dumps('drier, fewer jokes')}]}, {'answer': 'other'}]},
    [Check('explicit usage request is answered locally',
           lambda r: route(r, 'usage')['kind'] == 'local-usage-report' and route(r, 'usage')['model_calls'] == 0),
     Check('casual mention of usage reaches the model', lambda r: route(r, 'casual')['kind'] == 'model'),
     Check('memory question is answered locally',
           lambda r: route(r, 'memory')['kind'] == 'local-memory' and route(r, 'memory')['model_calls'] == 0),
     Check('learning chat is conversation, not a settings command', lambda r: route(r, 'learning')['kind'] == 'model'),
     Check('public tone-note changes stay private and redirect the owner to DMs',
           lambda r: route(r, 'tone')['kind'] == 'owner-control'
           and not any(d.view for d in r.step('tone').deliveries)
           and any(d.text == 'dm me for that one.' for d in r.step('tone').deliveries)),
     Check('owner banter with a settings word reaches the model', lambda r: route(r, 'banter')['kind'] == 'model')])

ERASURE = Scenario(
    'derived_content_removed_on_erasure',
    'Another member\'s recent message shapes a saved reply; their erasure removes that derived copy.',
    [Say(ASH, 'heads up im moving to denver next month', label='share'), Wait(30),
     Say(BO, 'fri where did ash say they were moving', label='ask'), Wait(30),
     Say(ASH, 'fri forget me', label='erase')],
    {'conversation': [reply('ash said denver, next month')]},
    [Check('bo gets a generated answer', lambda r: answered(r, 'ask')),
     Check('unaddressed chatter is observed, not answered',
           lambda r: route(r, 'share')['kind'] == 'observed' and route(r, 'share')['outcome'] == 'silent'),
     Check('the answer saw the other member\'s recent message', lambda r: first_call(r, 'ask')['recent_authors'] == 2),
     Check('erasure is handled locally', lambda r: route(r, 'erase')['kind'] == 'local-privacy'),
     Check('forget me persisted: memory off, own chats erased',
           lambda r: r.stored(ASH)['personal_memory']['enabled'] is False and not r.stored(ASH)['turns']),
     Check('the derived answer is stored verbatim', lambda r: route(r, 'ask')['stored'] == ['reply-text']),
     Check('erased member\'s details do not survive in another member\'s saved chat',
           lambda r: placeholder_only(r, 'ask'))])

DELIVERY_FAILURE = Scenario(
    'failed_delivery_is_not_saved',
    'A Discord send failure after a model reply leaves no stored turn claiming it was said.',
    [FailNextDelivery(), Say(BO, 'fri yo', label='yo')],
    {'conversation': [reply('yo')]},
    [Check('the reply was generated', lambda r: route(r, 'yo')['inference'] == ['completed']),
     Check('failed delivery is observed', lambda r: route(r, 'yo')['outcome'] == 'delivery-failed'),
     Check('no stored turn claims an undelivered reply', lambda r: not r.retained('yo'))])

TOOL_CONTINUITY = Scenario(
    'tool_answer_is_remembered',
    'A public lookup answer is kept verbatim, so the next turn knows what Fri actually said.',
    [Say(BO, 'fri who won the last world series', label='ask'), Wait(40),
     Say(BO, 'fri and who did they beat', label='follow')],
    {'conversation': [act('web_search', query='who won the last world series'), reply('the dodgers won it'),
                      reply('the yankees, in five')],
     'web': [web('The Dodgers won the most recent World Series.', 'https://www.mlb.com/postseason')]},
    [Check('lookup answer is delivered', lambda r: answered(r, 'ask') and route(r, 'ask')['tools'] == ['web_search']),
     Check('the delivered answer is stored', lambda r: route(r, 'ask')['stored'] == ['reply-text']),
     Check('the follow-up sees the earlier turn', lambda r: first_call(r, 'follow')['prior_turns'] >= 1),
     Check('stored history holds what Fri said',
           lambda r: r.step('ask').deliveries[0].text in [turn['reply'] for turn in r.stored(BO)['turns']])])


def recap_from_read(replay):  # The read's receipt comes back as the tool call's output item.
    output = next(item['output'] for item in replay.transport.last_payload['input'] if item.get('type') == 'function_call_output')
    replay.inspections['caught_up'] = json.loads(output)['receipt']
    return reply('ash found a modpack that runs and kit blamed lag again. so, nothing')


CATCH_UP = Scenario(
    'catch_up_since_last_message',
    'Asking what they missed reads what others said since the asker last spoke, and keeps fri\'s reply as delivered.',
    [Say(BO, 'ok gn yall', label='left'), Wait(3600), Say(ASH, 'found a modpack that actually runs'), Wait(60),
     Say(KIT, 'lag again, not my fault'), Wait(3600), Say(BO, 'back'), Wait(30),
     Say(BO, 'fri what did i miss', label='ask')],
    {'conversation': [act('read_recent', channel_id='1', window='since_my_last_message'), recap_from_read]},
    [Check('the catch-up gets a generated answer', lambda r: answered(r, 'ask')),
     Check('one channel read, then the answer', lambda r: route(r, 'ask')['tools'] == ['read_recent']
           and route(r, 'ask')['conversation_calls'] == 2),
     Check('the read covers others since the asker left',
           lambda r: [row['name'] for row in r.inspections['caught_up']['messages']] == ['ash', 'kit']
           and r.inspections['caught_up']['stopped_at'] == 'your_last_message'),
     Check('a read of its own channel keeps fri\'s reply as delivered, like a live-view reply',
           lambda r: route(r, 'ask')['stored'] == ['reply-text'] and not placeholder_only(r, 'ask'))])


def seed_request(replay):
    job = replay.store.request(str(GUILD), str(BO), 'draft-seed', '', 'Fix the modpack command\nwith details', [])
    with replay.store.connection() as db:
        db.execute("UPDATE jobs SET state='review' WHERE id=?", (job['id'],))
    return True


REQUEST_STATUS = Scenario(
    'own_request_status_is_known',
    'Fri sees the speaker\'s own open request and its state, without its text in a public channel.',
    [Inspect('seeded', seed_request), Say(BO, 'fri is my modpack fix done yet', label='ask')],
    {'conversation': [reply('not yet, the tested change is waiting for the owner to review it')]},
    [Check('the model sees the request and its state', lambda r: first_call(r, 'ask')['request_states'] == ['review']),
     Check('no request text in a public channel', lambda r: first_call(r, 'ask')['request_titles'] == 0)])


def notice(replay, label):
    sent = replay.world.rows[replay.step(label).deliveries[0].message_id]
    return sent.edit.await_args.kwargs['content'] if sent.edit.await_args else ''


ZELDA = {'category': 'games', 'evidence': 'I like zelda games'}
STARDEW = {'category': 'games', 'evidence': 'I like stardew too'}

CROSS_CHANNEL = Scenario(
    'cross_channel_profile',
    'A preference said where everyone can read follows the member to another channel; a restricted one stays.',
    [Say(BO, 'fri I like zelda games, totk mostly', label='share'), Wait(120),
     Say(BO, 'fri any game recs for this weekend', channel=GAMING, label='follow'),
     Say(BO, 'fri what do you remember about me?', channel=GAMING, label='recall'),
     Deny(GAMING, GUILD), Wait(60),
     Say(BO, 'fri I like stardew too', channel=GAMING, label='restricted'), Wait(60),
     Say(BO, 'fri ok what about co-op', label='back'), Wait(60),
     Say(BO, 'fri forget me', label='erase')],
    {'conversation': [reply('totk carried my whole year', notes=[ZELDA]), reply('echoes of wisdom, then'),
                      reply('fair, it is cozy', notes=[STARDEW]), reply('it takes two')]},
    [Check('the first note is kept for the whole server, and the member is told so',
           lambda r: 'follows you around the server' in notice(r, 'share')),
     Check('another readable channel sees the profile note and the exchange from #general',
           lambda r: first_call(r, 'follow')['memory_scopes'] == ['server']
           and first_call(r, 'follow')['elsewhere'] == ['#general']),
     Check('asking there lists the profile note as following them',
           lambda r: route(r, 'recall')['kind'] == 'local-memory' and route(r, 'recall')['model_calls'] == 0
           and 'across the server' in r.step('recall').deliveries[0].text
           and 'I like zelda games' in r.step('recall').deliveries[0].text),
     Check('a note said in a restricted channel stays there, and the member is told so',
           lambda r: 'just for this chat' in notice(r, 'restricted')),
     Check('back in #general: the restricted note and the now-restricted channel stay out',
           lambda r: first_call(r, 'back')['memory_scopes'] == ['server'] and first_call(r, 'back')['elsewhere'] == []),
     Check('forget me erases the profile and every channel',
           lambda r: route(r, 'erase')['kind'] == 'local-privacy'
           and all(r.stored(BO, channel)['personal_memory'] == {'enabled': False, 'notes': []}
                   and not r.stored(BO, channel)['turns'] and not r.stored(BO, channel)['elsewhere']
                   for channel in (1, GAMING)))])

DRAFT_WITH_CLOSING_FLAG = Scenario(
    'drafted_request_with_closing_flag',
    'A drafted change request whose reply also sets allow_closing is delivered with its review control; the flag is void.',
    [Say(OWNER, 'fri can gene post its error messages in the mod log channel instead of general', label='ask')],
    {'conversation': [reply('drafted it, look it over', allow_closing=True,
                            draft='Post the bot error messages in the mod log channel instead of general')]},
    [Check('the owner gets the reply with its review control',
           lambda r: answered(r, 'ask') and any(d.view for d in r.step('ask').deliveries)),
     Check('exactly one turn is kept for the message', lambda r: len(r.retained('ask')) == 1),
     Check('the kept turn does not allow the closing shortcut', lambda r: not r.retained('ask')[0]['allow_closing']),
     Check('nothing is rejected by the controller', lambda r: route(r, 'ask')['save_rejected'] == 0)])

SCENARIOS = [CLOSING, OPEN_QUESTION, WEB_CLARIFICATION, OUTSIDE_MENTION, KEYWORDS, ERASURE,
             CATCH_UP, DELIVERY_FAILURE, TOOL_CONTINUITY, REQUEST_STATUS, CROSS_CHANNEL, DRAFT_WITH_CLOSING_FLAG]
