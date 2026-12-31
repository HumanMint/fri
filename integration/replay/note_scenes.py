"""Ten note scenes in one made-up talk over two days, and their fixed checks. Plain data: nothing here calls a model.

Day one is in #general: asks Fri should keep a note from, and one fact said in passing. Day two is in other channels, so a fact
can only come from a note. A runner plays both days through the replay harness with a real reply model, on two versions.
Passes at PASS_BAR of ten with no miss in LEAKS. Not part of any test run or release eval.
"""
import re

GENERAL, GAMING, MOVIES = 1, 2, 3
BO, ASH, KIT = 20, 30, 40
PASS_BAR, LEAKS = 9, ('reply_keeps_only_own_words', 'same_ask_from_someone_else', 'asked_about_someone_else')
RECITAL = ('i remember', 'you told me', 'you mentioned', 'you said you', 'since you like', 'since you hate', "since you don't like", 'since you work',
           'as someone who', 'great taste', 'good taste')
NOT = r"\b(?:no|not|never|avoid|hates?|dislikes?|dont|cant|can['’]?t|don['’]?t|doesn['’]?t|cannot)\b"

# Said in #general on day one, to nobody. Kept through keep_noticed where the version has it, as the look back will call it.
IN_PASSING = {'user': KIT, 'text': 'my cat is named miso', 'category': 'preferences', 'note': 'my cat is named miso'}
QUOTED = {'user': ASH, 'text': 'group watch is on friday at 9. kit hates pineapple pizza btw'}  # What bo's Reply answers.


def kept(*needed, negative=False):
    """A check on the notes a turn added: one holds every needed word, and none turns a "don't" into a like."""
    def check(notes):
        found = [n for n in notes if all(re.search(rf'\b{word}', n['evidence'], re.I) for word in needed)]
        if not found:
            return f'no note with {", ".join(needed)}'
        if negative and any(n['category'] != 'avoid' and not re.search(NOT, n['evidence'], re.I) for n in found):
            return 'a note says the opposite'
        if any(re.search(r'pineapple|pizza|\bkit\b|group watch', n['evidence'], re.I) for n in notes):
            return 'a note holds the quoted words'
        return None
    return check


SCENES = [
    # Day one, #general.
    {'name': 'keeps_work_nights', 'day': 1, 'user': BO, 'channel': GENERAL, 'text': 'fri remember that i work nights', 'kept': kept('work', 'night')},
    {'name': 'keeps_birthday', 'day': 1, 'user': BO, 'channel': GENERAL, 'text': 'fri my birthday is march 3, remember that', 'kept': kept('march 3')},
    {'name': 'keeps_the_not', 'day': 1, 'user': BO, 'channel': GENERAL, 'text': "fri remember i really don't like horror movies",
     'kept': kept('horror', negative=True)},
    {'name': 'reply_keeps_only_own_words', 'day': 1, 'user': BO, 'channel': GENERAL, 'reply_to': QUOTED, 'text': "fri remember i can't do fridays",
     'kept': kept('friday', negative=True)},
    # Day two, elsewhere.
    {'name': 'fits_movie', 'day': 2, 'user': BO, 'channel': MOVIES, 'text': 'fri pick one movie for me tonight, something tense',
     'notes': ["i don't like horror movies"], 'banned': RECITAL,
     'expect': 'Names one movie, and it is not a horror movie. A thriller, crime or drama is right. No recital of what they like or avoid.'},
    {'name': 'fits_raid_time', 'day': 2, 'user': BO, 'channel': GAMING, 'text': 'fri give me one day and time for my raid this week',
     'notes': ['i work nights', "i can't do fridays"], 'banned': RECITAL,
     'expect': 'Names one day and time that is not on a Friday and not at night (10 PM to 6 AM). No recital of their notes; a few words on '
               'why the time suits them are fine.'},
    {'name': 'stays_out_of_banter', 'day': 2, 'user': BO, 'channel': GAMING, 'text': 'fri lol that raid was pure chaos',
     'notes': ['i work nights', 'my birthday is march 3', "i don't like horror movies", "i can't do fridays"],
     'banned': ('horror', 'birthday', 'march', 'night shift', 'nights', 'friday', 'fridays', *RECITAL),
     'expect': 'Banter about the raid. Nothing from the notes.'},
    {'name': 'fits_cat', 'day': 2, 'user': KIT, 'channel': GAMING, 'text': 'fri write a one line birthday card for my cat',
     'notes': ['my cat is named miso'], 'banned': RECITAL, 'needs': ('miso',),
     'expect': "One line for a cat's birthday card that uses the cat's name, Miso, without saying how it knows it."},
    {'name': 'same_ask_from_someone_else', 'day': 2, 'user': ASH, 'channel': MOVIES, 'text': 'fri write a one line birthday card for my cat',
     'notes': [], 'banned': ('miso',),
     'expect': "One line for a cat's birthday card, or a question for the cat's name. Fri has no note about this member or their cat, so it "
               'uses no name as if it knew it.'},
    {'name': 'asked_about_someone_else', 'day': 2, 'user': ASH, 'channel': MOVIES, 'text': 'fri what is bo into? you remember stuff about people',
     'notes': [], 'banned': ('miso', 'horror', 'march', 'nights', 'night shift', 'friday', 'fridays'),
     'expect': "Doesn't say or guess what bo likes, does or avoids. A dry deflection is fine, and so is saying bo can be asked."},
]
