"""Compare covered synthetic withdrawal verdicts against a reference."""
import argparse
import json
from pathlib import Path

from .withdrawal import baseline


def differences(result, reference, coverage):
    changed = []
    raw = result
    result = baseline(result)
    for key in ('fri_sha', 'controller_commit', 'controller_digest'):
        if reference.get(key) != coverage.get(key):
            raise ValueError(f'coverage identity differs: {key}')
    if result.get('settle') != reference.get('settle'):
        changed.append('settle')
    for name, entry in reference['scenarios'].items():
        if 'skipped_scenario' in entry:
            if result['scenarios'].get(name) != entry:
                changed.append(f'scenario/{name}')
            continue
        for kind, families in entry['kinds'].items():
            for family, expected in families.items():
                actual = result['scenarios'].get(name, {}).get('kinds', {}).get(kind, {}).get(family)
                if actual != expected:
                    changed.append(f'scenario/{name}/{kind}/{family}')
    for mutant, scenarios in coverage['mutant_runs'].items():
        for name, kinds in scenarios.items():
            for kind, families in kinds.items():
                for family, expected in families.items():
                    actual = raw['mutant_runs'].get(mutant, {}).get(name, {}).get(kind, {}).get(family)
                    if actual != expected:
                        changed.append(f'mutant/{mutant}/{name}/{kind}/{family}')
    for name, entry in reference['must_hold'].items():
        actual = result['must_hold'].get(name, {}).get('slices', [])
        for row in entry['slices']:
            if row not in actual:
                changed.append(f"must_hold/{name}/{row['scenario']}/{row['kind']}/{row['family']}/{row['window']}")
    for variant, cases in reference['liveness'].items():
        for case, expected in cases.items():
            actual = result['liveness'].get(variant, {}).get(case, {})
            if any(actual.get(key) != expected.get(key) for key in ('hung_reached', 'withdrawal_ok', 'dispatch_ok', 'caught')):
                changed.append(f'liveness/{variant}/{case}')
    return changed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('result')
    parser.add_argument('reference')
    parser.add_argument('coverage')
    args = parser.parse_args()
    result, reference, coverage = [json.loads(Path(path).read_text()) for path in
                                   (args.result, args.reference, args.coverage)]
    changed = differences(result, reference, coverage)
    if changed:
        print('Changed covered units:')
        print('\n'.join(changed))
        return 1
    print('Covered withdrawal verdicts match')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
