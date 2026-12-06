"""The closed label lists a signal may carry (I-7). A value outside a list is refused; there is no free text.

Each list is a plain `Enum`, so a label can sit in a kernel `Mutation` payload as an enum leaf.
"""

import enum
import re

# shortcut: copied from state/fri_reply_checks.py, which stays a copy of Gene's until B0; D-5b makes the state file import these
CATEGORIES = ('wrong_info', 'misunderstood', 'ignored_request', 'failed_action', 'too_long', 'vague',
              'repetitive', 'tone', 'refused', 'other')
SEVERITIES = ('low', 'medium', 'high')
TOPICS = ('games', 'music_playback', 'media_and_shows', 'current_events_research', 'reminders_and_plans',
          'images', 'gene_commands', 'memory_and_privacy', 'settings', 'banter', 'advice', 'tech_help',
          'server_info', 'other')
FIXES = ('verify_facts', 'ask_clarifying_question', 'answer_the_actual_question', 'follow_through_on_action',
         'report_failures_honestly', 'be_shorter', 'be_more_specific', 'avoid_repeating', 'adjust_tone',
         'dont_refuse', 'use_context', 'other')
# What reflection adds here only (I-7); D-5b decides how the reply-check claim uses them.
CATEGORIES += ('correction', 'reask', 'ignored')
# I-4's tool outcome (fri_outcomes.Outcome); a test keeps the two equal.
OUTCOMES = ('completed', 'rejected', 'failed', 'uncertain')


def closed(name: str, values: tuple[str, ...]) -> type[enum.Enum]:
    return enum.Enum(name, {v.upper(): v for v in values})


Category = closed('Category', CATEGORIES)
Severity = closed('Severity', SEVERITIES)
Topic = closed('Topic', TOPICS)
Fix = closed('Fix', FIXES)
Outcome = closed('Outcome', OUTCOMES)
# A tool is a name from I-4's registry, which the ledger is given; this is only the shape of a name.
TOOL_NAME = re.compile(r'[a-z][a-z0-9_]{0,39}')
ENUMS = {'category': Category, 'severity': Severity, 'topic': Topic, 'fix': Fix, 'outcome': Outcome}


def closed_label(field: str, value) -> enum.Enum | None:
    """The member of `field`'s list that `value` is (an enum member or its text); anything else is refused."""
    if value is None:
        return None
    enum_type = ENUMS[field]
    if type(value) is enum_type:
        return value
    if type(value) is str and value in enum_type._value2member_map_:
        return enum_type(value)
    raise ValueError(f'not a {field} label')
