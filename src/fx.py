"""Validation and defaults for the browser track effect rack."""

# Values are (default, minimum, maximum). Times are seconds; frequency is Hz.
EFFECTS = {
    "reverb": {"decay": (1.4, .1, 4), "wet": (.25, 0, 1)},
    "delay": {"delay_time": (.25, .01, 1), "feedback": (.35, 0, .85), "wet": (.3, 0, 1)},
    "chorus": {"rate": (1.5, .1, 8), "depth": (.003, 0, .01), "wet": (.35, 0, 1)},
    "bitcrusher": {"bits": (6, 2, 16), "wet": (.65, 0, 1)},
    "lowpass": {"frequency": (1000, 20, 20000), "q": (.7, 0, 24)},
    "compressor": {"threshold": (-24, -100, 0), "ratio": (4, 1, 20),
                   "attack": (.003, 0, 1), "release": (.25, 0, 1)},
}


def normalize(chain):
    if not isinstance(chain, list) or len(chain) > 6:
        raise ValueError("chain must be a list of at most six effects")
    result = []
    for effect in chain:
        if not isinstance(effect, dict) or effect.keys() - {"type", "params"}:
            raise ValueError("Each effect requires a type and optional params")
        kind, params = effect.get("type"), effect.get("params", {})
        if not isinstance(kind, str) or kind not in EFFECTS:
            raise ValueError("Unknown effect type")
        spec = EFFECTS[kind]
        if not isinstance(params, dict) or params.keys() - spec.keys():
            raise ValueError(f"Invalid parameters for {kind}")
        values = {}
        for key, (default, low, high) in spec.items():
            value = params.get(key, default)
            types = (int,) if key == "bits" else (int, float)
            if type(value) not in types or not low <= value <= high:
                raise ValueError(f"{kind}.{key} must be between {low} and {high}")
            values[key] = value
        result.append({"type": kind, "params": values})
    return result
