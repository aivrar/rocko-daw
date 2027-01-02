"""Validation and defaults for the browser & studio track effect rack (Inserts A-L).

EFFECTS holds the ten original inserts, which the browser plays live. PRO_EFFECTS holds the studio
inserts that the offline renderer processes in src/kernel.
"""
import json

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

# Settings that older racks do not have. They are saved only when given.
OPTIONAL = {"bitcrusher": {"downsample": (1, 1, 64)}}
INTEGERS = {"bits", "stages"}

# A tuple is (default, minimum, maximum), a list holds the choices with the default first, a bool
# is a switch, and a string is free text.
PRO_EFFECTS = {
    "eq_pro": {"bands": ()},
    "comp_pro": {
        "mode": ["vca", "opto", "fet"],
        "threshold": (-24, -100, 0), "ratio": (4, 1, 20), "knee": (6, 0, 30),
        "attack": (.005, 0, 1), "release": (.15, 0, 2),
        "lookahead_ms": (0, 0, 10), "sc_hpf_hz": (0, 0, 500), "rms_mix": (0, 0, 1),
        "makeup_db": (0, -12, 24), "auto_makeup": False, "mix": (1, 0, 1),
    },
    "multiband_comp": {
        "xover_low": (120, 40, 500), "xover_mid": (1000, 300, 4000), "xover_high": (6000, 2000, 16000),
        **{f"{band}_{name}": spec for band in ("low", "lowmid", "highmid", "high")
           for name, spec in (("threshold", (-24, -80, 0)), ("ratio", (2, 1, 20)), ("gain", (0, -18, 18)))},
        "attack": (.01, 0, 1), "release": (.15, 0, 2), "knee": (6, 0, 30), "mix": (1, 0, 1),
    },
    "limiter_tp": {
        "ceiling_dbtp": (-1.0, -24, 0), "lookahead_ms": (5, .5, 10), "release_ms": (60, 1, 1000),
        "oversample": [4, 2, 1],
    },
    "reverb_pro": {
        "mode": ["hall", "plate", "room", "shimmer", "convolution"],
        "decay": (1.8, .1, 20), "predelay_ms": (20, 0, 250), "damping_hz": (7000, 500, 20000),
        "lowcut_hz": (120, 20, 1000), "mod_depth": (.3, 0, 1), "shimmer": (0, 0, 1),
        "ir_path": "", "wet": (.25, 0, 1),
    },
    "delay_pro": {
        "mode": ["stereo", "ping_pong", "tape"],
        # A note value such as 1/8, 1/8d (dotted) or 1/8t (triplet) replaces delay_time.
        "sync_div": ["", *(f"1/{n}{kind}" for n in (1, 2, 4, 8, 16, 32) for kind in ("", "d", "t"))],
        # At 0 the right channel follows the left one.
        "delay_time": (.375, .01, 4), "delay_time_r": (0, 0, 4),
        "feedback": (.35, 0, .95), "hpf_hz": (80, 20, 2000), "lpf_hz": (8000, 500, 20000),
        "drive": (0, 0, 1), "wow": (0, 0, 1), "duck": (0, 0, 1), "wet": (.3, 0, 1),
    },
    "saturator_os": {
        "mode": ["tape", "tube", "triode", "fuzz"],
        "drive": (2.5, 1, 24), "tone": (12000, 800, 20000), "bias": (0, -.5, .5),
        "oversample": [4, 2, 1], "wet": (.5, 0, 1),
    },
    "transient_shaper": {"attack_db": (0, -12, 12), "sustain_db": (0, -12, 12), "mix": (1, 0, 1)},
    "ms_imager": {
        "width": (1, 0, 2), "mono_below_hz": (0, 0, 300), "side_gain_db": (0, -24, 12), "balance": (0, -1, 1),
    },
    "mod_fx": {
        "mode": ["chorus", "flanger", "phaser", "autopan"],
        "rate": (.8, .02, 12), "depth": (.5, 0, 1), "feedback": (0, -.9, .9), "stages": (6, 2, 12),
        "stereo_phase": (90, 0, 180), "wet": (.5, 0, 1),
    },
    "deesser": {
        "freq_hz": (6500, 2000, 12000), "threshold_db": (-30, -60, 0), "ratio": (4, 1, 20), "range_db": (12, 0, 30),
    },
    "amp_cab": {
        "model": ["clean", "crunch", "high_gain", "bass"],
        # Knobs run from 0 to 10. The tone controls are flat at 5.
        "gain": (5, 0, 10), "bass": (5, 0, 10), "mid": (5, 0, 10), "treble": (5, 0, 10), "presence": (5, 0, 10),
        "cab": ["4x12", "1x12", "bass_8x10", "di"], "wet": (1, 0, 1),
    },
    "bitcrusher_pro": {"bits": (8, 1, 16), "downsample": (1, 1, 64), "jitter": (0, 0, 1), "wet": (1, 0, 1)},
    "vst3_plugin": {"plugin_path": "", "preset_name": "", "params_json": "", "wet": (1, 0, 1)},
}

# What makes a mode sound like itself, when the setting is left out.
_MODE_DEFAULTS = {
    ("reverb_pro", "shimmer"): {"shimmer": .4},
    ("delay_pro", "tape"): {"wow": .3, "drive": .3},
    ("mod_fx", "flanger"): {"feedback": .5},
    ("mod_fx", "phaser"): {"feedback": .3},
    ("mod_fx", "autopan"): {"wet": 1},
}

BAND = {
    "type": ["peak", "lowshelf", "highshelf", "lowpass", "highpass", "bandpass", "notch"],
    "freq": (1000, 20, 20000), "gain": (0, -24, 24), "q": (.707, .1, 24),
    "mode": ["stereo", "mid", "side"],
}
DYNAMIC_BAND = {"dyn_thresh": (-24, -80, 0), "dyn_ratio": (2, 1, 20)}
# Only a band with a gain can react to the level in it.
_DYNAMIC_TYPES = ("peak", "lowshelf", "highshelf")

MAX_CHAIN = 12
MAX_BANDS = 8
MAX_TEXT = 4000


def is_compressor(kind) -> bool:
    """Whether a sidechain source drives this insert instead of the default duck."""
    return kind in ("compressor", "comp_pro")


def _value(name, key, spec, value):
    if isinstance(spec, tuple):
        default, low, high = spec
        types = (int,) if key in INTEGERS else (int, float)
        if type(value) not in types or not low <= value <= high:
            raise ValueError(f"{name}.{key} must be between {low} and {high}")
    elif isinstance(spec, list):
        if type(value) is not type(spec[0]) or value not in spec:
            raise ValueError(f"{name}.{key} must be one of {', '.join(str(v) for v in spec if v != '')}")
    elif type(value) is not type(spec):
        raise ValueError(f"{name}.{key} must be {'true or false' if spec is False else 'text'}")
    elif isinstance(value, str) and (len(value) > MAX_TEXT or "\0" in value):
        raise ValueError(f"{name}.{key} must be at most {MAX_TEXT} characters")
    return value


def _default(spec):
    return spec[0] if isinstance(spec, (tuple, list)) else spec


def _object(name, raw):
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ValueError(f"{name}.params_json must be a JSON object")
    return value


def _bands(params):
    """Accept a list of bands, or a JSON string with the same list on its own or under "bands"."""
    if "params_json" in params:
        raw = params["params_json"]
        if len(params) > 1 or not isinstance(raw, str) or len(raw) > MAX_TEXT:
            raise ValueError("eq_pro takes either bands or a params_json string")
        raw = raw.strip()
        if raw.startswith("["):
            raw = f'{{"bands":{raw}}}'
        params = _object("eq_pro", raw)
        if params.keys() - {"bands"}:
            raise ValueError("Invalid parameters for eq_pro")
    bands = params.get("bands", [])
    if not isinstance(bands, list) or len(bands) > MAX_BANDS:
        raise ValueError(f"eq_pro.bands must be a list of at most {MAX_BANDS} bands")
    result = []
    for band in bands:
        if not isinstance(band, dict) or band.keys() - BAND.keys() - DYNAMIC_BAND.keys():
            raise ValueError("Invalid eq_pro band")
        spec = dict(BAND)
        if "dyn_thresh" in band or "dyn_ratio" in band:
            if band.get("type", "peak") not in _DYNAMIC_TYPES:
                raise ValueError("Only peak and shelf bands can be dynamic")
            spec.update(DYNAMIC_BAND)
        result.append({key: _value("eq_pro band", key, limits, band.get(key, _default(limits)))
                       for key, limits in spec.items()})
    return {"bands": result}


def pro_params(kind, params):
    """Return the complete settings of a pro insert, or raise ValueError."""
    spec = PRO_EFFECTS[kind]
    if not isinstance(params, dict) or (kind != "eq_pro" and params.keys() - spec.keys()):
        raise ValueError(f"Invalid parameters for {kind}")
    if kind == "eq_pro":
        if params.keys() - {"bands", "params_json"}:
            raise ValueError("Invalid parameters for eq_pro")
        return _bands(params)
    defaults = {key: _default(limits) for key, limits in spec.items()}
    mode = params.get("mode", defaults.get("mode"))
    if isinstance(mode, str):
        defaults.update(_MODE_DEFAULTS.get((kind, mode), {}))
    values = {key: _value(kind, key, limits, params.get(key, defaults[key])) for key, limits in spec.items()}
    if kind == "multiband_comp" and not values["xover_low"] < values["xover_mid"] < values["xover_high"]:
        raise ValueError("multiband_comp crossovers must rise from low to high")
    if kind == "vst3_plugin":
        _object(kind, values["params_json"])
    return values


def normalize(chain):
    if not isinstance(chain, list) or len(chain) > MAX_CHAIN:
        raise ValueError(f"chain must be a list of at most {MAX_CHAIN} effects")
    result = []
    for effect in chain:
        if not isinstance(effect, dict) or effect.keys() - {"type", "params", "enabled"}:
            raise ValueError("Each effect requires a type and optional params")
        kind, params = effect.get("type"), effect.get("params", {})
        if not isinstance(kind, str) or kind not in EFFECTS and kind not in PRO_EFFECTS:
            raise ValueError("Unknown effect type")
        enabled = effect.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("effect.enabled must be boolean")
        if kind in PRO_EFFECTS:
            values = pro_params(kind, params)
        else:
            spec, extra = EFFECTS[kind], OPTIONAL.get(kind, {})
            if not isinstance(params, dict) or params.keys() - spec.keys() - extra.keys():
                raise ValueError(f"Invalid parameters for {kind}")
            values = {key: _value(kind, key, limits, params.get(key, limits[0])) for key, limits in spec.items()}
            values.update({key: _value(kind, key, limits, params[key])
                           for key, limits in extra.items() if key in params})
        item = {"type": kind, "params": values}
        if not enabled:
            item["enabled"] = False
        result.append(item)
    return result
