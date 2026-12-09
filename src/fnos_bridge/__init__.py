# SPDX-License-Identifier: MPL-2.0
"""fnOS compatibility bridge (experimental, default-off).

The bridge is an extensible loopback proxy for fnOS JSON-RPC responses.  It is
not a storage core and does not implement a block device: providers only
simulate the metadata and system state that fnOS expects.  Storage bytes, when
present, remain in an ordinary directory visible inside the container.
"""

__all__ = ["BridgeState", "BridgeProxy", "ProviderRegistry", "default_providers"]

from .providers import BridgeState, ProviderRegistry, default_providers
from .proxy import BridgeProxy