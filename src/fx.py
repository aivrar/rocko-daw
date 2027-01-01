"""Validation and defaults for the browser & studio track effect rack (Inserts A-E)."""

# Values are (default, minimum, maximum). Times are seconds; frequency is Hz; gains in dB.
EFFECTS = {
    "eq3": {
        "low_gain": (0.0, -18.0, 18.0),
        "low_freq": (120.0, 30.0, 500.0),
        "mid_gain": (0.0, -18.0, 18.0),
        "mid_freq": (1000.0, 200.0, 6000.0),
        "mid_q": (1.0, 0.3, 8.0),
        "high_gain": (0.0, -18.0, 18.0),
        "high_freq": (6500.0, 2000.0, 16000.0),
    },
    "compressor": {
        "threshold": (-24, -100, 0),
        "ratio": (4, 1, 20),
        "attack": (.003, 0, 1),
        "release": (.25, 0, 1),
    },
    "lowpass": {"frequency": (1000, 20, 20000), "q": (.7, 0, 24)},
    "highpass": {"frequency": (80, 20, 12000), "q": (.7, 0, 24)},
    "saturator": {"drive": (2.5, 1.0, 16.0), "tone": (6000.0, 800.0, 18000.0), "wet": (.45, 0, 1)},
    "delay": {"delay_time": (.25, .01, 1), "feedback": (.35, 0, .85), "wet": (.3, 0, 1)},
    "reverb": {"decay": (1.4, .1, 4), "wet": (.25, 0, 1)},
    "chorus": {"rate": (1.5, .1, 8), "depth": (.003, 0, .01), "wet": (.35, 0, 1)},
    "bitcrusher": {"bits": (6, 2, 16), "wet": (.65, 0, 1)},
    "limiter": {"ceiling": (-1.0, -12.0, 0.0), "release": (.08, .01, .5)},
}


MAX_CHAIN = 12


def normalize(chain):
    if not isinstance(chain, list) or len(chain) > MAX_CHAIN:
        raise ValueError(f"chain must be a list of at most {MAX_CHAIN} effects")
    result = []
    for effect in chain:
        if not isinstance(effect, dict) or effect.keys() - {"type", "params", "enabled"}:
            raise ValueError("Each effect requires a type and optional params")
        kind, params = effect.get("type"), effect.get("params", {})
        if not isinstance(kind, str) or kind not in EFFECTS:
            raise ValueError("Unknown effect type")
        enabled = effect.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("effect.enabled must be boolean")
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
        item = {"type": kind, "params": values}
        if not enabled:
            item["enabled"] = False
        result.append(item)
    return result
