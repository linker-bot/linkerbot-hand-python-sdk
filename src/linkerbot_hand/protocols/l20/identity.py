"""L20 identity profile."""

from linkerbot_transport import _native

from ...capabilities.types import DeviceCapabilities
from ..base import ProtocolTransaction
from ..common.classic_identity import basic_classic_identity_transaction

L20_FACTORY_MODELS = _native.hand_profiles["L20"]["classic"]


def l20_identity_transaction(
    capabilities: DeviceCapabilities,
) -> ProtocolTransaction:
    """Verify L20 product-code variants sharing the classic wire profile."""

    return basic_classic_identity_transaction(
        capabilities,
        public_model="L20",
        # These are factory identifiers found in deployed devices.  They are
        # deliberately kept as wire-level aliases while the public model is
        # normalized to L20.
        factory_models=L20_FACTORY_MODELS,
    )


__all__ = ["l20_identity_transaction"]
