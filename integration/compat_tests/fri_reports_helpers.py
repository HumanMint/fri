import json
import uuid
from dataclasses import replace

from fri.state.fri_agent_store import AgentStore, snowflake_floor
from fri.state.fri_learning_sources import record


def complete(learning, outcome='note'):
    clock, store, settings, _ = learning
    settings = replace(settings, agent_history_channels='1')
    scheduler = AgentStore(store, settings)
    now = clock[0]
    source_at = now-86400
    source = str(int(snowflake_floor(source_at))+1)
    report_id = uuid.uuid4().hex
    scanned = int(outcome != 'empty')
    eligible = int(outcome in ('note', 'error'))
    discoveries = ['friend: Minecraft (historical discussion)'] if outcome == 'note' else []
    already = int(outcome == 'duplicate')
    error = outcome == 'error'
    dates = [source_at] if eligible else []
    summary = 'Minecraft discussion' if outcome == 'note' else ''
    next_check = now+1800
    window = f'<t:{int(source_at)}:f> to <t:{int(source_at)}:f>' if dates else 'no eligible messages'
    body = (f'Learning pass {report_id[:8]}\nChannel: <#1>; FF ADMEN only\n'
        'Mode: member/topic archive search\nFocus: friend; term: (open conversation)\n'
        'Purpose: Read an unread slice\n'
        f'Previously checked matches: {already}; new historical notes: {len(discoveries)}\n'
        + ('\n'.join(discoveries)+'\n' if discoveries else '')
        + 'Member rotation: round 1, turn 1/1\n'
        + ('No eligible messages found in this slice; this is a checked turn, not a learned preference.\n'
           if not eligible and not error else '')
        + f'Scanned {scanned}; eligible {eligible}; saved exact preferences 0\nExamined range: {window}\n'
        + f'Lookback floor: <t:{int(now-365*86400)}:f>\nModel: gpt-6-luna / medium\n'
        + 'Tokens: input unknown, output unknown, reasoning unknown\n'
        + f'Next eligible pass: <t:{int(next_check)}:R>\n'
        + f'Daily reserved scan allowance: {25 if error else scanned}/360\n'
        + ('\nConversation summary: '+summary if summary else '')
        + ('\nIssue: Model unavailable' if error else '')
        + '\nAsk me to change learning frequency, pause learning, or show settings.')
    card = {'channel_id': '1', 'mode': 'explore', 'member': 'friend', 'term': '', 'scanned': scanned,
            'eligible': eligible, 'already_checked': already, 'historical_notes': len(discoveries),
            'saved_preferences': 0, 'summary': summary, 'error': error, 'findings': discoveries,
            'rotation': {'round': 1, 'position': 1, 'total': 1, 'exhausted': False},
            'oldest': min(dates) if dates else None, 'newest': max(dates) if dates else None,
            'next_check': next_check}
    with store.connection() as db:
        db.execute('INSERT INTO agent_reports VALUES (?,?,?,0)', (report_id, now, body))
        db.execute('INSERT INTO agent_report_cards VALUES (?,?)', (report_id, json.dumps(card)))
        record(db, 'report', report_id, [source] if eligible else [])
        if outcome == 'note':
            db.execute('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)',
                       ('1', '11', source, 'games', 'Minecraft', 'played minecraft with everyone', source_at, now))
    return clock, store, settings, scheduler, scheduler.report(report_id)
