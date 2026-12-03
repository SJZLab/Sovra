"""FTF-H027-P4c-C -- acquisition-stage reads under the project's security profile.

The acquisition-stage resolvers (GitHub repository listing, branch refs, source snapshots and
repository access validation; the Hugging Face snapshot resolver; the base-model revision
digest resolver that composes it) read from outside the deployment by reference. Control-plane
ruling (2026-12-02, option A on condition (c) of FTF-H027-P4c-1):

  - each resolver reads the project's security profile;
  - under `zero_egress` (and the stricter `air_gapped`) a read is refused -- typed, before any
    DNS lookup or socket -- unless its exact scheme, host and port are declared on the
    boundary manifest's `source` surface; a declared destination is then read through the
    boundary itself (FTF-H027-P4c-C-F1): every resolved address inside the declared network,
    pinned, no redirect -- so neither DNS nor a reply can move the read outside it;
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
from typing import Any, TypeVar, cast

from packages.security import privacy_boundary as pb
from packages.security.url_policy import (
    ConnectionPolicy,
    OutboundPolicyError,
    validate_url_shape,
)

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


def _shape_admitted(url: str, explicit_policy: ConnectionPolicy | None) -> bool:
    """Whether a caller's explicit policy admits the URL's shape (scheme, port, userinfo);
    with none, the declaration alone decides. Pure."""
    if explicit_policy is None:
        return True
    try:
        validate_url_shape(url, explicit_policy)
    except OutboundPolicyError:
        return False
    return True


def _admit(
    url: str,
    security_profile: object,
    refused: Callable[[], Exception],
    explicit_policy: ConnectionPolicy | None = None,
) -> tuple[str, ConnectionPolicy | None]:
    """The effective profile and, under a strict one, the policy the declared read goes
    through the boundary under (the endpoint's own, or the caller's explicit one); otherwise
    raises `refused()` and records one refusal event on `source`. Under a strict
    profile a caller's explicit policy must also admit the URL's shape (ruling b: a caller
    tightens, never widens), so that refusal is recorded like any other."""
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
        if endpoint is not None and _shape_admitted(url, explicit_policy):
            try:
                # Only an HTTP(S) declaration carries a read: the boundary's own policy
                # builder refuses any other (a `tcp` endpoint on `source`), and that is this
                # refusal -- typed and recorded, never an uncoded boundary error later.
                endpoint_policy = pb.endpoint_connection_policy(endpoint)
            except pb.InvalidBoundaryRequestError:
                pass
            else:
                return effective, (endpoint_policy if explicit_policy is None else explicit_policy)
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
    fetch: Callable[..., R],
    security_profile: object,
    refused: Callable[[], Exception],
    explicit_policy: ConnectionPolicy | None,
) -> Callable[..., R]:
    """`fetch` with the profile check in front of every request it makes.

    Under a strict effective profile a declared destination is read THROUGH the private
    boundary on `source` (`guarded_fetch_in_boundary`; FTF-H027-P4c-C-F1): every address the
    declared name resolves to must lie in the endpoint's declared network (a public or a
    mixed answer is refused before any socket), the one validated address is pinned, no
    redirect is followed. Control-plane ruling (b), 2026-12-02: the manifest declaration is
    the authority, so the resolver's own public default policy is not applied to a declared
    endpoint; the endpoint's own H006 policy (its exact scheme and port, its network, no
    redirect) is the caller policy instead. A policy the caller passed EXPLICITLY
    (`explicit_policy`, the resolver's own `policy` argument) still intersects: it is the
    caller policy the pinned address must also pass, so a caller can tighten a read and never
    widen it -- containment in the declared network is the boundary's own check, whatever
    either policy admits. A boundary refusal is the caller module's own typed refusal (the
    boundary records its event), never an outage. A `standard` effective profile reads
    through `fetch` as before."""

    def checked(url: str, policy: ConnectionPolicy, **kwargs: Any) -> R:
        _effective, read_policy = _admit(url, security_profile, refused, explicit_policy)
        if read_policy is None:
            return fetch(url, policy, **kwargs)
        try:
            answer = pb.guarded_fetch_in_boundary(
                url,
                read_policy,
                surface=ACQUISITION_SURFACE,
                **kwargs,
            )
        except OutboundPolicyError:
            raise refused() from None
        return cast(R, answer)

    return checked
