"""FTF-H027-P4c-C -- acquisition-stage reads under the project's security profile.

The acquisition-stage resolvers (GitHub repository listing, branch refs, source snapshots and
repository access validation; the Hugging Face snapshot resolver; the base-model revision
digest resolver that composes it) read from outside the deployment by reference. Control-plane
ruling (2026-12-02, option A on condition (c) of FTF-H027-P4c-1):

  - each resolver reads the project's security profile;
  - under `zero_egress` (and the stricter `air_gapped`) a read is refused -- typed, before any
    DNS lookup or socket -- unless its exact scheme, host and port are declared on the
    boundary manifest's `source` surface; a declared destination is then read through the
    FTF-H006 guard as before, with redirects off, so a reply cannot move the read to an
    undeclared host;
  - with no profile available (none passed, an unknown name, or no readable boundary under a
    strict profile) the answer is the refusal, never the open path;
  - a `standard` profile is unchanged -- unless the deployment's own boundary is stricter: the
    effective profile is the stricter of the two, so a boundary only ever tightens a read.

`acquisition_fetch` wraps a resolver's fetch function so every request it makes -- each page,
each file, each sub-call -- passes this check first. The refusal is the calling module's own
error class (so its existing handlers see a typed refusal of its own family), recorded as a
boundary refusal event on `source`, and content-free: it names no host, URL or repository.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from packages.security import privacy_boundary as pb
from packages.security.url_policy import ConnectionPolicy

__all__ = [
    "ACQUISITION_SURFACE",
    "ACQUISITION_REFUSAL_MESSAGE",
    "AcquisitionDestinationRefusedError",
    "acquisition_fetch",
    "require_acquisition_destination",
]

ACQUISITION_SURFACE = "source"
ACQUISITION_REFUSAL_MESSAGE = (
    "the destination is not permitted by the project's security profile or the private boundary"
)
# Least to most restrictive: FTF-0402's SECURITY_PROFILE_LEVELS, the same tuple the boundary
# parser admits, so a parsed boundary's profile always ranks.
_RANK = {name: rank for rank, name in enumerate(pb.SECURITY_PROFILE_LEVELS)}

R = TypeVar("R")


class AcquisitionDestinationRefusedError(Exception):
    """Mixin marking a module's own acquisition refusal (FTF-H027-P4c-C). Each resolver module
    defines its refusal as a subclass of its own error base and of this class."""

    code = "acquisition_destination_refused"


def _admit(
    url: str, security_profile: object, refused: Callable[[], Exception]
) -> tuple[str, pb.BoundaryEndpoint | None]:
    """The effective profile and, under a strict one, the declared endpoint the read goes to;
    otherwise raises `refused()` and records one refusal event on `source`."""
    try:
        boundary = pb.runtime_private_boundary()
    except pb.PrivacyBoundaryError:
        boundary = None
        security_profile = None
    effective = (
        security_profile if type(security_profile) is str and security_profile in _RANK else None
    )
    if effective is not None and boundary is not None:
        # A parsed boundary's profile is always one of SECURITY_PROFILE_LEVELS (the parser
        # refuses any other), so it ranks; the stricter of the two is the effective profile.
        effective = max(effective, boundary.profile, key=_RANK.__getitem__)
    if effective == "standard":
        return effective, None
    if effective is not None and boundary is not None:
        endpoint = pb.classify_destination(boundary, ACQUISITION_SURFACE, url).endpoint
        if endpoint is not None:
            return effective, endpoint
    refusal = refused()
    pb._record_refusal(ACQUISITION_SURFACE, refusal)
    raise refusal


def require_acquisition_destination(
    url: str, security_profile: object, refused: Callable[[], Exception]
) -> str:
    """Returns the effective profile when `url` may be read; otherwise raises `refused()` and
    records one refusal event on `source`. Pure: no DNS, no socket.

    The effective profile is the stricter of the project's and the deployment boundary's own
    (a boundary only ever tightens a call): a `standard` project in a `zero_egress` deployment
    reads as `zero_egress`. A boundary that is configured but does not load refuses."""
    return _admit(url, security_profile, refused)[0]


def acquisition_fetch(
    fetch: Callable[..., R], security_profile: object, refused: Callable[[], Exception]
) -> Callable[..., R]:
    """`fetch` with the profile check in front of every request it makes.

    Under a strict effective profile the read goes to the declared endpoint under that
    endpoint's own FTF-H006 policy -- its exact scheme and port, its declared network as the
    only private range, no redirect -- in place of the caller's policy (whose public default
    would refuse a private mirror as an outage)."""

    def checked(url: str, policy: ConnectionPolicy, *args: Any, **kwargs: Any) -> R:
        _effective, endpoint = _admit(url, security_profile, refused)
        if endpoint is not None:
            policy = pb.endpoint_connection_policy(endpoint)
        return fetch(url, policy, *args, **kwargs)

    return checked
