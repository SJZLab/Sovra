"""Which artifact rows are the Factory's own adapter packages (FTF-0715-P3).

FTF-0715-P2 registers a trained adapter as a `private_s3` `trainable_artifacts` row whose
`source_uri` is the package manifest it stored under the tenant key policy
(`organizations/<org>/adapter-packages/<package id>/manifest.json`), `ready` with the package's
weights digest so that serving can verify it. Such a row is a LoRA adapter, never base weights:
it must not classify as a trainable base (`training_capability_classifier`) nor be loaded as the
base of a training job (`workers/training/base_artifact_loading.py`). Both read it from here, as
the package writer names its key prefix from `ADAPTER_PACKAGE_RESOURCE`.
"""

from __future__ import annotations

from typing import Final

__all__ = ["ADAPTER_PACKAGE_RESOURCE", "is_adapter_package"]

ADAPTER_PACKAGE_RESOURCE: Final = "adapter-packages"


def is_adapter_package(source_type: object, source_uri: object) -> bool:
    """True for a `private_s3` source whose object key lies under an `adapter-packages` resource
    segment (any bucket, any tenant prefix): such a row is an adapter package. Never raises."""
    if source_type != "private_s3" or type(source_uri) is not str:
        return False
    if not source_uri.startswith("s3://"):
        return False
    _bucket, _, key = source_uri[len("s3://") :].partition("/")
    return ADAPTER_PACKAGE_RESOURCE in key.split("/")
