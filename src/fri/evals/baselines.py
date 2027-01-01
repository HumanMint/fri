"""The eval suites and grading helpers."""

# The module of each suite and the function its cases come from (None: built inside its evaluate()).
SUITES = {name: ('fri_eval', function) for name, function in (
    ('voice', 'cases'), ('controls', 'control_cases'), ('diagnosis', 'diagnosis_cases'),
    ('settings', 'settings_cases'), ('pronouns', 'pronoun_cases'), ('foundation', 'foundation_cases'),
    ('endings', 'ending_cases'), ('sass', 'sass_cases'), ('friend', 'friend_cases'),
    ('model-text', 'model_text_cases'))}
SUITES |= {'requests': ('fri_request_eval', 'cases'), 'loops': ('fri_loops_eval', 'cases'),
           'times': ('fri_times_eval', 'cases'), 'memory': ('fri_memory_eval', 'cases'),
           'recall': ('fri_recall_eval', 'cases'), 'lookback': ('fri_lookback_eval', 'cases'), 'stills': ('fri_stills_eval', 'cases'),
           'images': ('fri_eval', None), 'continuity': ('fri_continuity_eval', None),
           'server': ('fri_server_eval', 'cases'),
           'image-sharing': ('fri_image_share_eval', None), 'image-sharing-detailed': ('fri_image_share_eval', None)}


def grader_for(chat, model, effort):
    """(model, effort, analyze keyword arguments) for a judge call: the run's grader when main set one, else
    OpenAI (the API key when one is set, else the ChatGPT plan) at the reply's model and effort. Claude grading goes
    through analyze's own provider seam; provider_config only names the model, since route() would otherwise pick
    from its tier map."""
    grader = getattr(chat, 'grader', None) or {'provider': 'chatgpt', 'model': model, 'effort': effort}
    extra = {'provider': grader['provider']}
    if grader['provider'] == 'claude':
        extra['provider_config'] = {'claude_chat_model': grader['model']}
    return grader['model'], grader['effort'], extra


def keep_cost(paid):
    """analyze's `record` for a judge call: fills `paid` with what the judge's own ChatResult says of an answer
    billed to the OpenAI API key. The plan has no cost, so its receipt stays bare; so does a Claude grader's."""
    def record(provider, model, effort, attempt, failover):
        if provider == 'chatgpt' and attempt.cost_micros is not None:
            paid.update(provider=provider, model=model, effort=effort, cost_micros=attempt.cost_micros)
    return record


def outcomes(entries, responder):
    """{name: {"outcome", "reason"?}} from the (case, result) pairs an evaluation yielded.

    A grader entry (`x:grade`, `x_judge`) whose status isn't completed is unresolved, and so is the case it
    judged. So is a reply from a model other than the responder, unless a denial case got another Claude. Never a miss."""
    cases = {}
    for case, result in entries:
        name, status = case['name'], getattr(result, 'status', 'completed')
        judging = next((name[:-len(s)] for s in (':grade', '_judge') if name.endswith(s)), None)
        provider, model = getattr(result, 'provider', None), getattr(result, 'model', None)
        entry = {'outcome': 'fail' if case.get('passed') is False else 'pass'}  # No check: nothing missed.
        if judging is not None and status != 'completed':
            entry |= {'outcome': 'unresolved', 'reason': 'grader_' + str(status)}
            # A judged suite's case passes only on its judge's verdict. A graded one (`:grade`) has its own checks.
            if name.endswith('_judge') and cases.get(judging, {}).get('outcome') == 'fail':
                cases[judging] |= {'outcome': 'unresolved', 'reason': entry['reason']}
        elif judging is None and (provider not in (None, responder['provider'])
                                  or not (same_model(model, responder['model'])
                                          or case.get('denial') and provider == 'claude')):  # A refusal is handed on.
            entry |= {'outcome': 'unresolved', 'reason': 'responder_mismatch'}
        cases[name] = entry
    return cases


def same_model(answered, asked):
    """An API may answer with a dated snapshot of the model asked for (`<asked>-20261101`): that is the same model."""
    return answered is None or answered == asked or answered.startswith(asked + '-') and answered[len(asked)+1:].isdigit()


def by_outcome(cases):
    """Case names by outcome, for the exit message."""
    return {kind: [n for n, c in cases.items() if c['outcome'] == kind] for kind in ('fail', 'unresolved')}
