"""Point ICHNA_CONFIG at the bundled fixture roster for peer-aware tests.

Import this module before importing a runtime helper (``sync``, ``recall``,
``recall_transport``) so the peer roster resolves from configuration rather than
from an implicit default. ``setdefault`` lets a test that manages its own
configuration win. The interpreter caches ``sync.PEERS`` at import time, so the
import must happen first; importing the fixture first is enough because it only
sets the environment variable.
"""
import os
from pathlib import Path


FIXTURE = Path(__file__).resolve().with_name("ichna-peers.toml")
os.environ.setdefault("ICHNA_CONFIG", str(FIXTURE))
