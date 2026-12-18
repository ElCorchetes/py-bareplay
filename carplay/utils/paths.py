"""Single source of truth for on-disk state and bundled asset locations.

Runtime state (settings, identity, pairing records) lives under ``data/``
instead of cluttering the project root. ``CARPLAY_DATA_DIR`` overrides the
location (portable installs, tests). A state file left in the project root by
an older version is copied into ``data/`` once, so an existing install keeps
its pairing identity and preferences.
"""

import os
import secrets
import shutil

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ASSETS_DIR = os.path.join(PROJECT_ROOT, "assets")
DATA_DIR = os.path.abspath(
    os.environ.get("CARPLAY_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")
)


def data_path(name: str) -> str:
    """Returns the absolute path of a state file, creating ``data/`` on first use."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except OSError:
        return os.path.join(os.getcwd(), name)

    target = os.path.join(DATA_DIR, name)
    legacy = os.path.join(PROJECT_ROOT, name)
    if not os.path.exists(target) and os.path.isfile(legacy):
        try:
            shutil.copy2(legacy, target)
        except OSError:
            pass
    return target


_DEFAULT_CAR_NAME = f"car-{secrets.token_hex(2)}"


def default_car_name() -> str:
    """Returns a process-stable random default name like 'car-a3f9'."""
    return _DEFAULT_CAR_NAME
