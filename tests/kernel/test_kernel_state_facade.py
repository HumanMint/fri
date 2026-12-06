from fri.state.facade import State

NAMESPACES = "chat memory agent requests usage models controls social workspace repairs".split()


def test_state_has_its_ten_namespaces():
    state = State()
    assert len(NAMESPACES) == 10
    for name in NAMESPACES:
        namespace = getattr(state, name)
        assert type(namespace).__name__ == name.capitalize()
        methods = [m for m in vars(type(namespace)) if not m.startswith("_")]
        assert methods == {"chat": ["context_evidence"], "agent": ["history_evidence", "recheck_history"],
                           "controls": ["recent_evidence"]}.get(name, [])
    assert sorted(vars(state)) == sorted(NAMESPACES)
