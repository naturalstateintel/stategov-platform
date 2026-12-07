"""Floor vote counts suitable for publication."""


def has_vote_tally(yeas: object, nays: object) -> bool:
    return (
        isinstance(yeas, int)
        and not isinstance(yeas, bool)
        and yeas >= 0
        and isinstance(nays, int)
        and not isinstance(nays, bool)
        and nays >= 0
        and yeas + nays > 0
    )
