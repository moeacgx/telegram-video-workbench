"""Module-owned subprocess entry point for running bounded stdlib regex jobs."""

import json
import re
import sys

_VALUE_GROUPS = ('value', 'year', 'month', 'day')


def _search(pattern: str, text: str | None) -> dict:
    try:
        compiled = re.compile(pattern)
        match = compiled.search(text) if text is not None else None
    except (re.error, OverflowError, RecursionError) as exc:
        return {'error': str(exc)}
    if match is None:
        return {}
    return {'span': match.span(), 'groups': {
        name: match.group(name) for name in _VALUE_GROUPS if name in compiled.groupindex
    }}


if __name__ == '__main__':
    jobs = json.load(sys.stdin.buffer)
    # ASCII JSON keeps pipe encoding independent of the host console locale.
    print(json.dumps([_search(pattern, text) for pattern, text in jobs]))
