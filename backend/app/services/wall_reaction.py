"""Shared receipt-time test for observed ETF wall reactions."""
LOOKBACK = 30
WINDOW = 10
MAX_GAP = 3
RETURN = .05


def reaction(samples, at, direction, required=None):
    """Samples use receipt time, provider time, midpoint, currently known primary strikes, capture."""
    prior = {}
    touched = {}
    recovered = {}
    previous = source = last_provider = None
    complete = True
    for receipt, provider, mid, strikes, capture in samples:
        if receipt > at or receipt < at-LOOKBACK:
            continue
        if (previous is None and receipt > at-LOOKBACK+MAX_GAP) or (
                previous is not None and (receipt-previous > MAX_GAP or source != capture
                                          or provider < last_provider)):
            complete = False
            prior, touched, recovered = {}, {}, {}
        previous, source, last_provider = receipt, capture, provider
        if not strikes or not mid or not 0 <= receipt-provider <= 2:
            complete = False
            prior, touched, recovered = {}, {}, {}
            continue
        strikes = set(strikes)
        if required is not None:
            strikes &= {required}
        touched = {k: t for k, t in touched.items() if k in strikes}
        recovered = {k: t for k, t in recovered.items() if k in strikes}
        now = {}
        for key in strikes:
            distance = round(direction*(mid-key[1]), 6)
            now[key] = distance
            if prior.get(key, 0) > 0 and distance <= 0:
                touched[key] = receipt
                recovered.pop(key, None)
            elif key in touched and distance >= RETURN:
                recovered[key] = receipt
                del touched[key]
        prior = now
    if previous is None or at-previous > MAX_GAP or at-last_provider > MAX_GAP:
        return None
    matches = [(t, key) for key, t in recovered.items() if at-t <= WINDOW]
    if matches:
        t, key = max(matches)
        return dict(option=key[0], strike=key[1], seconds_before=round(at-t, 3))
    return False if complete else None
