import copy

DEFAULTS = {"retries": 3, "tags": []}


def make_settings(overrides=None):
    """Return a new settings dict: the defaults with any overrides applied."""
    settings = copy.deepcopy(DEFAULTS)
    settings.update(overrides or {})
    return settings
