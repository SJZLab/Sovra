#!/usr/bin/env python3
"""FTF-0907 -- External judge denial (no-DB unit/fault tests).

Proves, without a database or network, against the real default code:

1. ACC-1: an external or unknown-upstream judge is denied at admission and at
   request time on private (zero_egress / air_gapped) projects, with a stable
   coded error and a content-free audit reason.
2. NEG-1: a fallback alias (external, unknown or un-enumerated) cannot bypass the
   boundary check.
3. NEG-2: the direct client path cannot bypass: a missing, forged or replaced
   admission, or a changed route, is refused and `send` is never invoked.
4. NEG-3: a weaker project setting / omitted job profile cannot lower the profile;
   a profile tightened after admission denies at request time.
5. NEG-4: unknown / str-subclass / unhashable values raise the module's own typed
   error, never TypeError, never allow.
6. NET-0: no socket is opened by any decision.
7. Fault injection (Law 1): each mutation of the real module runs in a fresh
   subprocess; its behavioural probe must change. The file is restored
   byte-identical.

Run directly: python3 tests/tasks/test_ftf_0907.py
"""

# ruff: noqa: E501, B023

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.external_judge_denial import (  # noqa: E402
    ExternalJudgeDeniedError,
    FallbackAlias,
    InvalidJudgeRequestError,
    JudgeAdmission,
    JudgeRoute,
    ProfilesInForce,
    admit_judge_route,
    check_judge_request,
    guarded_judge_call,
)
from packages.security.security_profile_enforcement import (  # noqa: E402
    Destination,
    RouteAuthorization,
)

MODULE = ROOT / "packages" / "security" / "external_judge_denial.py"
PRIVATE = ("zero_egress", "air_gapped")
FAILURES: list[str] = []

INTERNAL = Destination("internal")
EXTERNAL = Destination("external", "acme")
MANAGED = Destination("managed_provider", "acme")


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


def _route(**overrides: Any) -> JudgeRoute:
    fields: dict[str, Any] = {
        "judge_model_id": "judge-1",
        "upstream": INTERNAL,
        "fallbacks": (FallbackAlias("alias-1", INTERNAL),),
        "fallbacks_enumerated": True,
    }
    fields.update(overrides)
    return JudgeRoute(**fields)


def _profiles(profile: str, **overrides: Any) -> ProfilesInForce:
    fields: dict[str, Any] = {"organization_profile": profile, "project_profile": profile}
    fields.update(overrides)
    return ProfilesInForce(**fields)


def _code(fn: Any) -> str:
    try:
        fn()
    except ExternalJudgeDeniedError as error:
        return error.code
    except InvalidJudgeRequestError as error:
        return error.code
    return "allowed"


def test_acc1_admission_denies() -> None:
    for profile in PRIVATE:
        p = _profiles(profile)
        check(
            "FTF-0907-ACC-1",
            f"{profile}: internal judge admitted",
            _code(lambda: admit_judge_route(_route(), p)) == "allowed",
        )
        for upstream in (EXTERNAL, MANAGED):
            code = _code(lambda: admit_judge_route(_route(upstream=upstream), p))
            check(
                "FTF-0907-ACC-1",
                f"{profile}: {upstream.kind} upstream denied",
                code == "external_judge_upstream_external",
            )
        code = _code(lambda: admit_judge_route(_route(upstream=None), p))
        check(
            "FTF-0907-ACC-1",
            f"{profile}: unknown upstream denied",
            code == "external_judge_upstream_unknown",
        )
    # a managed-provider authorization never opens a private project
    auth = RouteAuthorization("acme", frozenset({"judge"}), "approver", "a", "eu", "terms")
    code = _code(
        lambda: admit_judge_route(_route(upstream=MANAGED), _profiles("zero_egress"), auth)
    )
    check(
        "FTF-0907-ACC-1",
        "authorization never opens a private project",
        code == "external_judge_upstream_external",
    )
    # standard: external needs an explicit authorization; unknown is always denied
    std = _profiles("standard")
    code = _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), std))
    check(
        "FTF-0907-ACC-1",
        "standard: external judge without authorization denied",
        code == "external_judge_upstream_external",
    )
    ext_auth = RouteAuthorization("acme", frozenset({"judge"}), "approver")
    code = _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), std, ext_auth))
    check("FTF-0907-ACC-1", "standard: authorized external judge admitted", code == "allowed")
    code = _code(lambda: admit_judge_route(_route(upstream=None), std, ext_auth))
    check(
        "FTF-0907-ACC-1",
        "standard: unknown upstream denied even with authorization",
        code == "external_judge_upstream_unknown",
    )


def test_acc1_request_time_and_audit() -> None:
    p = _profiles("zero_egress")
    admission = admit_judge_route(_route(), p)
    check(
        "FTF-0907-ACC-1",
        "request-time allowed for the admitted route",
        _code(lambda: check_judge_request(admission, _route(), p)) == "allowed",
    )
    # profile tightened after admission: standard admission, then private request
    std_admission = admit_judge_route(
        _route(upstream=EXTERNAL),
        _profiles("standard"),
        RouteAuthorization("acme", frozenset({"judge"}), "approver"),
    )
    code = _code(lambda: check_judge_request(std_admission, _route(upstream=EXTERNAL), p))
    check(
        "FTF-0907-ACC-1",
        "request time re-evaluates the profile in force now",
        code == "external_judge_upstream_external",
    )
    try:
        admit_judge_route(_route(upstream=EXTERNAL), p)
    except ExternalJudgeDeniedError as error:
        text = repr(error.reason) + str(error)
        check(
            "FTF-0907-ACC-1",
            "audit reason is content-free",
            "acme" not in text
            and "judge-1" not in text
            and error.reason.profile == "zero_egress"
            and error.reason.surface == "judge",
        )
    else:
        check("FTF-0907-ACC-1", "external denial raised", False)


def test_neg1_fallbacks() -> None:
    for profile in PRIVATE:
        p = _profiles(profile)
        for label, route in (
            (
                "external fallback",
                _route(fallbacks=(FallbackAlias("a", INTERNAL), FallbackAlias("b", EXTERNAL))),
            ),
            ("unknown fallback", _route(fallbacks=(FallbackAlias("a", None),))),
            ("un-enumerated fallbacks", _route(fallbacks_enumerated=False)),
        ):
            code = _code(lambda: admit_judge_route(route, p))
            check(
                "FTF-0907-NEG-1",
                f"{profile}: {label} denied at admission",
                code == "external_judge_fallback_denied",
            )
        # request time: a route with an added fallback is not the admitted route
        admission = admit_judge_route(_route(), p)
        added = _route(
            fallbacks=(FallbackAlias("alias-1", INTERNAL), FallbackAlias("evil", EXTERNAL))
        )
        code = _code(lambda: check_judge_request(admission, added, p))
        check(
            "FTF-0907-NEG-1",
            f"{profile}: fallback added after admission denied",
            code == "external_judge_route_changed",
        )
    # an alias that merely looks local is not evidence
    code = _code(
        lambda: admit_judge_route(
            _route(fallbacks=(FallbackAlias("localhost-internal", EXTERNAL),)),
            _profiles("air_gapped"),
        )
    )
    check(
        "FTF-0907-NEG-1",
        "a local-looking alias name upgrades nothing",
        code == "external_judge_fallback_denied",
    )


def test_neg2_direct_path() -> None:
    p = _profiles("zero_egress")
    admission = admit_judge_route(_route(), p)
    calls: list[int] = []

    def send(_route: JudgeRoute) -> str:
        calls.append(1)
        return "ok"

    check(
        "FTF-0907-NEG-2",
        "guarded call returns send result",
        guarded_judge_call(admission, _route(), p, send) == "ok" and calls == [1],
    )
    calls.clear()
    forged = dataclasses.replace(admission)
    for label, adm in (("none", None), ("string", "x"), ("replaced", forged)):
        code = _code(lambda: guarded_judge_call(adm, _route(), p, send))
        check(
            "FTF-0907-NEG-2",
            f"{label} admission refused",
            code == "external_judge_admission_missing",
        )
    handbuilt = JudgeAdmission(_route(upstream=EXTERNAL), "zero_egress")
    code = _code(lambda: guarded_judge_call(handbuilt, _route(upstream=EXTERNAL), p, send))
    check(
        "FTF-0907-NEG-2", "hand-built admission refused", code == "external_judge_admission_missing"
    )
    code = _code(lambda: guarded_judge_call(admission, _route(upstream=EXTERNAL), p, send))
    check("FTF-0907-NEG-2", "changed route refused", code == "external_judge_route_changed")
    code = _code(lambda: guarded_judge_call(admission, _route(judge_model_id="other"), p, send))
    check("FTF-0907-NEG-2", "changed judge model refused", code == "external_judge_route_changed")
    check("FTF-0907-NEG-2", "send never invoked on any denial", calls == [])


def test_neg2_authorization_fields() -> None:
    class Lie(str):
        def __eq__(self, other: object) -> bool:
            return True

        def __ne__(self, other: object) -> bool:
            return False

        __hash__ = str.__hash__

    std = _profiles("standard")
    ext = _route(upstream=EXTERNAL)
    for label, auth in (
        ("provider", RouteAuthorization(Lie("zzz"), frozenset({"judge"}), "me")),
        ("surface", RouteAuthorization("acme", frozenset({Lie("judge")}), "me")),
        ("account", RouteAuthorization("acme", frozenset({"judge"}), "me", cast(Any, Lie("a")))),
    ):
        code = _code(lambda: admit_judge_route(ext, std, auth))
        check(
            "FTF-0907-NEG-2",
            f"{label} str-subclass authorization refused",
            code == "external_judge_invalid_request",
        )


def test_neg2_subclasses() -> None:
    p = _profiles("zero_egress")

    class R2(JudgeRoute):
        calls = 0
        judge_model_id = "m"
        fallbacks = ()
        fallbacks_enumerated = True

        def __init__(self) -> None:
            pass

        @property
        def upstream(self) -> Destination:
            R2.calls += 1
            return INTERNAL if R2.calls <= 2 else EXTERNAL

    class FA(FallbackAlias):
        pass

    class PF(ProfilesInForce):
        pass

    class RA(RouteAuthorization):
        pass

    class Adm(JudgeAdmission):
        pass

    check(
        "FTF-0907-NEG-2",
        "route subclass refused",
        _code(lambda: admit_judge_route(R2(), p)) == "external_judge_invalid_request",
    )
    check(
        "FTF-0907-NEG-2",
        "fallback subclass refused",
        _code(lambda: _route(fallbacks=(FA("a", INTERNAL),))) == "external_judge_invalid_request",
    )
    check(
        "FTF-0907-NEG-2",
        "profiles subclass refused",
        _code(lambda: admit_judge_route(_route(), PF("zero_egress", "zero_egress")))
        == "external_judge_invalid_request",
    )
    check(
        "FTF-0907-NEG-2",
        "authorization subclass refused",
        _code(lambda: admit_judge_route(_route(), p, RA("acme", frozenset({"judge"}), "x")))
        == "external_judge_invalid_request",
    )
    admission = admit_judge_route(_route(), p)
    sub = Adm(admission.route, admission.profile)
    check(
        "FTF-0907-NEG-2",
        "admission subclass refused",
        _code(lambda: check_judge_request(sub, _route(), p)) == "external_judge_admission_missing",
    )
    seen: list[JudgeRoute] = []
    guarded_judge_call(admission, _route(), p, lambda r: seen.append(r))
    check(
        "FTF-0907-NEG-2",
        "send receives the admitted snapshot",
        len(seen) == 1 and seen[0] == admission.route and seen[0] is not admission.route,
    )


def test_neg3_profile_cannot_be_lowered() -> None:
    weak = ProfilesInForce("zero_egress", "standard", None)
    code = _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), weak))
    check(
        "FTF-0907-NEG-3",
        "weaker project setting cannot lower the org profile",
        code == "external_judge_upstream_external",
    )
    weak_job = ProfilesInForce("standard", "standard", "air_gapped")
    code = _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), weak_job))
    check("FTF-0907-NEG-3", "job snapshot tightens", code == "external_judge_upstream_external")
    omitted = ProfilesInForce("standard", "zero_egress", None)
    code = _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), omitted))
    check(
        "FTF-0907-NEG-3",
        "omitted job profile cannot lower",
        code == "external_judge_upstream_external",
    )


class _S(str):
    pass


class _Liar(str):
    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = str.__hash__


def test_neg4_invalid_values() -> None:
    p = _profiles("zero_egress")
    bad: list[tuple[str, Any]] = [
        ("route None", lambda: admit_judge_route(cast(Any, None), p)),
        ("route dict", lambda: admit_judge_route(cast(Any, {}), p)),
        ("profiles None", lambda: admit_judge_route(_route(), cast(Any, None))),
        (
            "profile str-subclass",
            lambda: admit_judge_route(_route(), _profiles(cast(Any, _S("standard")))),
        ),
        (
            "profile unhashable",
            lambda: admit_judge_route(_route(), _profiles(cast(Any, ["standard"]))),
        ),
        ("profile unknown", lambda: admit_judge_route(_route(), _profiles("nope"))),
        ("model id str-subclass", lambda: _route(judge_model_id=cast(Any, _S("m")))),
        ("model id blank", lambda: _route(judge_model_id="  ")),
        ("model id unhashable", lambda: _route(judge_model_id=cast(Any, []))),
        ("upstream str", lambda: _route(upstream=cast(Any, "internal"))),
        ("fallbacks list", lambda: _route(fallbacks=cast(Any, []))),
        ("fallback element", lambda: _route(fallbacks=cast(Any, ("x",)))),
        ("fallback alias blank", lambda: _route(fallbacks=(FallbackAlias("", INTERNAL),))),
        (
            "fallback upstream str",
            lambda: _route(fallbacks=(FallbackAlias("a", cast(Any, "internal")),)),
        ),
        ("model id 201 chars", lambda: _route(judge_model_id="m" * 201)),
        (
            "unknown profile at request time",
            lambda: check_judge_request(cast(Any, None), _route(), _profiles("nope")),
        ),
        (
            "upstream kind str-subclass",
            lambda: _route(upstream=Destination(cast(Any, _Liar("managed_provider")), None)),
        ),
        (
            "fallback kind str-subclass",
            lambda: _route(
                fallbacks=(
                    FallbackAlias("a", Destination(cast(Any, _Liar("managed_provider")), None)),
                )
            ),
        ),
        (
            "upstream provider str-subclass",
            lambda: _route(upstream=Destination("external", cast(Any, _Liar("acme")))),
        ),
        ("enumerated non-bool", lambda: _route(fallbacks_enumerated=cast(Any, 1))),
        ("authorization wrong type", lambda: admit_judge_route(_route(), p, cast(Any, "auth"))),
    ]
    for label, fn in bad:
        try:
            fn()
        except InvalidJudgeRequestError as error:
            check(
                "FTF-0907-NEG-4",
                f"{label}: typed error code",
                error.code == "external_judge_invalid_request",
            )
        except BaseException as error:  # noqa: BLE001
            check(
                "FTF-0907-NEG-4",
                f"{label}: raised {type(error).__name__}, not the typed error",
                False,
            )
        else:
            check("FTF-0907-NEG-4", f"{label}: must not allow", False)


def test_boundary_length() -> None:
    check(
        "FTF-0907-NEG-4",
        "200-char judge model id accepted",
        _code(lambda: _route(judge_model_id="m" * 200)) == "allowed",
    )


def test_r4_fallback_bound_and_no_assert() -> None:
    """A1: more than 16 fallback aliases is refused with the module's own error on every path."""
    p = _profiles("zero_egress")
    ok = tuple(FallbackAlias(f"a{i}", INTERNAL) for i in range(16))
    over = tuple(FallbackAlias(f"a{i}", INTERNAL) for i in range(17))
    check(
        "FTF-0907-R4-A1",
        "16 fallbacks admitted",
        _code(lambda: admit_judge_route(_route(fallbacks=ok), p)) == "allowed",
    )
    check(
        "FTF-0907-R4-A1",
        "17 fallbacks refused at construction",
        _code(lambda: _route(fallbacks=over)) == "external_judge_invalid_request",
    )
    bypass = _bypass(
        JudgeRoute, judge_model_id="j", upstream=INTERNAL, fallbacks=over, fallbacks_enumerated=True
    )
    adm = admit_judge_route(_route(), p)
    for label, fn in (
        ("admit", lambda: admit_judge_route(bypass, p)),
        ("check", lambda: check_judge_request(adm, bypass, p)),
        ("guarded", lambda: guarded_judge_call(adm, bypass, p, lambda r: r)),
    ):
        check(
            "FTF-0907-R4-A1",
            f"{label}: object.__new__ route with 17 fallbacks refused",
            _code(fn) == "external_judge_invalid_request",
        )
    # A2: no assert statement left in the production module (stripped under python -O).
    check(
        "FTF-0907-R4-A2",
        "module has no assert statement",
        not re.search(r"^\s*assert\b", MODULE.read_text(encoding="utf-8"), re.M),
    )
    for bad in (None, object(), (), "zero_egress"):
        check(
            "FTF-0907-R4-A2",
            f"non-ProfilesInForce {type(bad).__name__} gives the module's own error",
            _code(lambda: admit_judge_route(_route(), cast(Any, bad)))
            == "external_judge_invalid_request",
        )


def test_r4_send_mutation_cannot_rebind_admission() -> None:
    """Reviewer finding: the object handed to `send` must be a private copy, not the registry
    snapshot, so a `send` that mutates it cannot rebind what the admission authorizes."""
    p = _profiles("standard")
    auth = _std_auth()
    route = _route(upstream=EXTERNAL)
    adm = admit_judge_route(route, p, auth)
    seen: list[JudgeRoute] = []

    def mutate(r: JudgeRoute) -> str:
        seen.append(r)
        object.__setattr__(r, "judge_model_id", "other")
        return "sent"

    check(
        "FTF-0907-R4-B1",
        "mutating send is called",
        guarded_judge_call(adm, route, p, mutate, auth) == "sent",
    )
    other = _route(upstream=EXTERNAL, judge_model_id="other")
    check(
        "FTF-0907-R4-B1",
        "mutated route is not admitted afterwards",
        _code(lambda: check_judge_request(adm, other, p, auth)) == "external_judge_route_changed",
    )
    check(
        "FTF-0907-R4-B1",
        "original route is still allowed",
        _code(lambda: check_judge_request(adm, route, p, auth)) == "allowed",
    )
    second: list[JudgeRoute] = []

    def keep(r: JudgeRoute) -> str:
        second.append(r)
        return "x"

    _code(lambda: guarded_judge_call(adm, route, p, keep, auth))
    check(
        "FTF-0907-R4-B1",
        "consecutive sends get distinct objects",
        bool(second) and second[0] is not seen[0],
    )


def test_r4_admit_stores_private_copy() -> None:
    """Second reviewer finding (M4): mutating the caller's own route after admission must not
    rebind what the admission authorizes."""
    p = _profiles("standard")
    auth = _std_auth()
    route = _route(upstream=EXTERNAL)
    adm = admit_judge_route(route, p, auth)
    object.__setattr__(route, "judge_model_id", "other")
    mutated = _route(upstream=EXTERNAL, judge_model_id="other")
    check(
        "FTF-0907-R4-B2",
        "caller-mutated route is not admitted",
        _code(lambda: check_judge_request(adm, mutated, p, auth)) == "external_judge_route_changed",
    )
    original = _route(upstream=EXTERNAL)
    check(
        "FTF-0907-R4-B2",
        "original route is still allowed",
        _code(lambda: check_judge_request(adm, original, p, auth)) == "allowed",
    )


def test_net0_no_socket() -> None:
    original = socket.socket

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("socket opened")

    socket.socket = _boom  # type: ignore[misc,assignment]
    try:
        p = _profiles("zero_egress")
        admission = admit_judge_route(_route(), p)
        check_judge_request(admission, _route(), p)
        _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), p))
    except AssertionError:
        check("FTF-0907-NET-0", "a decision opened a socket", False)
    finally:
        socket.socket = original  # type: ignore[misc]


_PROBE = r"""
import json, sys
sys.path.insert(0, {root!r}); sys.path.insert(0, {api!r})
from packages.security.external_judge_denial import *
from packages.security.security_profile_enforcement import Destination, RouteAuthorization
import dataclasses
I, E = Destination("internal"), Destination("external", "acme")
def code(fn):
    try:
        fn()
    except ExternalJudgeError as e:
        return e.code
    return "allowed"
def route(**o):
    f = dict(judge_model_id="j", upstream=I, fallbacks=(FallbackAlias("a", I),), fallbacks_enumerated=True)
    f.update(o)
    return JudgeRoute(**f)
P = ProfilesInForce("zero_egress", "zero_egress")
S = ProfilesInForce("standard", "standard")
auth = RouteAuthorization("acme", frozenset({{"judge"}}), "x")
adm = admit_judge_route(route(), P)
sadm = admit_judge_route(route(upstream=E), S, auth)
sent = []
out = {{
    "external": code(lambda: admit_judge_route(route(upstream=E), P)),
    "unknown": code(lambda: admit_judge_route(route(upstream=None), P)),
    "unknown_std": code(lambda: admit_judge_route(route(upstream=None), S, auth)),
    "std_noauth": code(lambda: admit_judge_route(route(upstream=E), S)),
    "std_auth": code(lambda: admit_judge_route(route(upstream=E), S, auth)),
    "managed_auth_private": code(lambda: admit_judge_route(route(upstream=Destination("managed_provider", "acme")), P, RouteAuthorization("acme", frozenset({{"judge"}}), "x", "a", "eu", "t"))),
    "fb_external": code(lambda: admit_judge_route(route(fallbacks=(FallbackAlias("a", E),)), P)),
    "fb_unknown": code(lambda: admit_judge_route(route(fallbacks=(FallbackAlias("a", None),)), P)),
    "fb_unenum": code(lambda: admit_judge_route(route(fallbacks_enumerated=False), P)),
    "fb_second": code(lambda: admit_judge_route(route(fallbacks=(FallbackAlias("a", I), FallbackAlias("b", E))), P)),
    "req_ok": code(lambda: check_judge_request(adm, route(), P)),
    "req_none": code(lambda: check_judge_request(None, route(), P)),
    "req_replaced": code(lambda: check_judge_request(dataclasses.replace(adm), route(), P)),
    "req_changed": code(lambda: check_judge_request(adm, route(upstream=E), P)),
    "req_fb_added": code(lambda: check_judge_request(adm, route(fallbacks=(FallbackAlias("a", I), FallbackAlias("b", E))), P)),
    "req_tightened": code(lambda: check_judge_request(sadm, route(upstream=E), P)),
    "guard_denied": code(lambda: guarded_judge_call(None, route(), P, lambda r: sent.append(1))),
    "weak_project": code(lambda: admit_judge_route(route(upstream=E), ProfilesInForce("zero_egress", "standard"), auth)),
    "weak_job": code(lambda: admit_judge_route(route(upstream=E), ProfilesInForce("standard", "standard", "air_gapped"), auth)),
    "fb_16": code(lambda: admit_judge_route(route(fallbacks=tuple(FallbackAlias("a%d" % i, I) for i in range(16))), P)),
    "fb_17": code(lambda: admit_judge_route(route(fallbacks=tuple(FallbackAlias("a%d" % i, I) for i in range(17))), P)),
    "sent": len(sent),
    "reason": None,
}}
try:
    admit_judge_route(route(upstream=E), P)
except ExternalJudgeDeniedError as e:
    out["reason"] = [e.reason.profile, e.reason.surface, e.reason.code, "acme" in repr(e.reason)]
print(json.dumps(out))
"""


def _run_probe(source: str | None) -> dict[str, Any]:
    original = MODULE.read_bytes()
    cache_dir = tempfile.mkdtemp(prefix="ftf0907-pyc-")
    try:
        if source is not None:
            MODULE.write_text(source, encoding="utf-8")
        result = subprocess.run(
            [
                sys.executable,
                "-X",
                "pycache_prefix=" + cache_dir,
                "-c",
                _PROBE.format(root=str(ROOT), api=str(ROOT / "apps" / "api")),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        MODULE.write_bytes(original)
        shutil.rmtree(cache_dir, ignore_errors=True)
    if MODULE.read_bytes() != original:
        raise RuntimeError("module not restored")
    if result.returncode != 0:
        return {"ERROR": result.stderr[-300:]}
    return cast(dict[str, Any], json.loads(result.stdout))


# (label, regex, replacement, probe keys that must change)
_MUTATIONS: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "unknown-upstream-allowed",
        r"    if destination is None:\n        raise _deny\(\"external_judge_upstream_unknown\", profile\)\n",
        "    if destination is None:\n        return\n",
        ("unknown", "unknown_std", "fb_unknown"),
    ),
    (
        "skip-enforce-effect",
        r"        enforce_effect\(\n",
        "        (lambda *a: None)(\n",
        ("std_noauth", "external", "managed_auth_private", "req_tightened"),
    ),
    (
        "skip-fallback-loop",
        r"    for fallback in route\.fallbacks:\n        try:\n",
        "    for fallback in ():\n        try:\n",
        ("fb_external", "fb_unknown", "fb_second"),
    ),
    (
        "unenumerated-fallbacks-allowed",
        r"    if not route\.fallbacks_enumerated:\n        raise _deny\(\"external_judge_fallback_denied\", profile\)\n",
        "",
        ("fb_unenum",),
    ),
    (
        "skip-request-evaluate",
        r"    _evaluate\(out, profiles, authorization\)\n",
        "",
        ("req_tightened",),
    ),
    (
        "admission-registry-not-checked",
        r" or entry is None:",
        ":",
        ("req_replaced",),
    ),
    (
        "route-change-allowed",
        r"    if current != admitted:\n        raise _deny\(\"external_judge_route_changed\", profile\)\n",
        "",
        ("req_changed", "req_fb_added"),
    ),
    (
        "guard-skips-check",
        r"    return send\(check_judge_request\(admission, route, profiles, authorization\)\)",
        "    return send(admission.route)",
        ("guard_denied", "sent"),
    ),
    (
        "audit-reason-leaks-provider",
        r"    return ExternalJudgeDeniedError\(code, AuditReason\(profile, JUDGE_SURFACE, code\)\)",
        "    return ExternalJudgeDeniedError(\n        code, AuditReason(profile + 'acme', JUDGE_SURFACE, code)\n    )",
        ("reason",),
    ),
    (
        "fallback-bound-removed",
        r"    if len\(route\.fallbacks\) > MAX_FALLBACKS:\n        raise InvalidJudgeRequestError\(f\"at most \{MAX_FALLBACKS\} fallbacks are allowed\"\)\n",
        "",
        ("fb_17",),
    ),
    (
        "fallback-bound-off-by-one",
        r"> MAX_FALLBACKS",
        ">= MAX_FALLBACKS",
        ("fb_16",),
    ),
    (
        "profile-lowered-to-project",
        r"return effective_profile\(\n            profiles\.organization_profile, profiles\.project_profile, profiles\.job_profile",
        "return effective_profile(\n            profiles.project_profile, profiles.project_profile, None",
        ("weak_project", "weak_job"),
    ),
]


class _LyingKind(str):
    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False

    __hash__ = str.__hash__


class _LyingDest(Destination):
    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return 0


class _HideList(list):
    def __iter__(self) -> Any:
        return iter(())


def _bypass(cls: Any, **fields: Any) -> Any:
    """An exact-type instance built without __post_init__ (object.__new__)."""
    obj = object.__new__(cls)
    for name, value in fields.items():
        object.__setattr__(obj, name, value)
    return obj


def _std_auth() -> RouteAuthorization:
    return RouteAuthorization("acme", frozenset({"judge"}), "approver")


def test_r2_postinit_bypass() -> None:
    from packages.security.external_judge_denial import (
        admit_judge_route,
        check_judge_request,
        guarded_judge_call,
    )

    zero = _profiles("zero_egress")
    std = _profiles("standard")
    # R2-1: decoy route equal to the admitted one must not make the sent route external-safe.
    adm = admit_judge_route(_route(upstream=EXTERNAL), std, _std_auth())
    decoy = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=_bypass(_LyingDest, kind="internal", provider=None),
        fallbacks=adm.route.fallbacks,
        fallbacks_enumerated=True,
    )
    sent: list[Any] = []
    check(
        "FTF-0907-R2-1",
        "decoy route cannot reach an external judge on zero_egress",
        _code(lambda: guarded_judge_call(adm, decoy, zero, sent.append)) != "allowed" and not sent,
    )
    # R2-2a: hidden fallback on a __post_init__-skipped route.
    hidden = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=INTERNAL,
        fallbacks=_HideList([FallbackAlias("fb", EXTERNAL)]),
        fallbacks_enumerated=True,
    )
    check(
        "FTF-0907-R2-2a",
        "hidden-fallback route (iter lies) is refused at admission",
        _code(lambda: admit_judge_route(hidden, zero)) != "allowed",
    )
    # R2-2c: lying destination kind.
    liar = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=_bypass(Destination, kind=_LyingKind("external"), provider="acme"),
        fallbacks=(),
        fallbacks_enumerated=True,
    )
    check(
        "FTF-0907-R2-2c",
        "lying-kind destination is refused at admission",
        _code(lambda: admit_judge_route(liar, zero)) != "allowed",
    )
    # R2-3a: authorization without an approver.
    noapprover = _bypass(
        RouteAuthorization,
        provider="acme",
        surfaces=frozenset({"judge"}),
        approved_by=None,
        account=None,
        region=None,
        retention_terms=None,
    )
    check(
        "FTF-0907-R2-3a",
        "authorization without approver is refused",
        _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), std, noapprover)) != "allowed",
    )
    # R2-3b: unknown destination kind.
    bogus = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=_bypass(Destination, kind="bogus", provider="acme"),
        fallbacks=(),
        fallbacks_enumerated=True,
    )
    check(
        "FTF-0907-R2-3b",
        "unknown destination kind is refused on standard",
        _code(lambda: admit_judge_route(bogus, std, _std_auth())) != "allowed",
    )

    # R2-3c: unknown or empty authorization surfaces (a __post_init__-skipped grant).
    for label, surfaces in (("unknown", frozenset({"judge", "bogus"})), ("empty", frozenset())):
        grant = _bypass(
            RouteAuthorization,
            provider="acme",
            surfaces=surfaces,
            approved_by="approver",
            account=None,
            region=None,
            retention_terms=None,
        )
        check(
            "FTF-0907-R2-3c",
            f"{label} authorization surfaces are refused",
            _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), std, grant)) != "allowed",
        )

    # R2-3d: near-miss kinds/surfaces and an internal destination carrying a provider.
    for kind in (" internal", "Internal", "external ", "EXTERNAL"):
        near = _bypass(
            JudgeRoute,
            judge_model_id="judge-1",
            upstream=_bypass(Destination, kind=kind, provider="acme"),
            fallbacks=(),
            fallbacks_enumerated=True,
        )
        check(
            "FTF-0907-R2-3d",
            f"near-miss kind {kind!r} is refused",
            _code(lambda: admit_judge_route(near, zero)) == "external_judge_invalid_request",
        )
    internal_p = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=_bypass(Destination, kind="internal", provider="acme"),
        fallbacks=(),
        fallbacks_enumerated=True,
    )
    check(
        "FTF-0907-R2-3d",
        "internal destination with a provider is refused",
        _code(lambda: admit_judge_route(internal_p, zero)) == "external_judge_invalid_request",
    )
    for surface in (" judge", "Judge"):
        grant = _bypass(
            RouteAuthorization,
            provider="acme",
            surfaces=frozenset({"judge", surface}),
            approved_by="approver",
            account=None,
            region=None,
            retention_terms=None,
        )
        check(
            "FTF-0907-R2-3d",
            f"near-miss surface {surface!r} is refused",
            _code(lambda: admit_judge_route(_route(upstream=EXTERNAL), std, grant))
            == "external_judge_invalid_request",
        )

    # R2-4: no raw exceptions from a hostile route or a bypassed fallback list.
    class Boom:
        def __ne__(self, other: object) -> bool:
            raise TypeError("boom")

        def __eq__(self, other: object) -> bool:
            raise TypeError("boom")

    check(
        "FTF-0907-R2-4a",
        "hostile route raises the module's own error",
        _code(lambda: check_judge_request(adm, Boom(), std, _std_auth()))
        == "external_judge_invalid_request",
    )
    badfb = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=INTERNAL,
        fallbacks=(INTERNAL,),
        fallbacks_enumerated=True,
    )
    check(
        "FTF-0907-R2-4b",
        "bypassed fallback list of non-aliases raises the module's own error",
        _code(lambda: admit_judge_route(badfb, zero)) == "external_judge_invalid_request",
    )


def test_r3_snapshot_copy_and_missing_fields() -> None:
    import copy

    zero = _profiles("zero_egress")
    # R3-1 TOCTOU: a caller mutating its own frozen route/destination after admission or
    # during the call must not change what `send` receives.
    dest = Destination("internal")
    mine = JudgeRoute("judge-1", dest, (), True)
    adm = admit_judge_route(mine, zero)
    seen: list[JudgeRoute] = []

    def send(route: JudgeRoute) -> None:
        object.__setattr__(dest, "kind", "external")
        object.__setattr__(dest, "provider", "acme")
        seen.append(route)

    guarded_judge_call(adm, mine, zero, send)
    check(
        "FTF-0907-R3-1",
        "send's route is a private snapshot unaffected by caller mutation",
        len(seen) == 1
        and seen[0].upstream is not dest
        and seen[0].upstream == Destination("internal"),
    )
    check(
        "FTF-0907-R3-1",
        "admission holds a private copy, not the caller's route",
        adm.route is not mine and adm.route.upstream is not mine.upstream,
    )
    # R3-2: copy / swapped-route forgery of an admission is refused.
    adm2 = admit_judge_route(_route(), zero)
    forged = copy.copy(adm2)
    other = _route(judge_model_id="other-judge")
    object.__setattr__(forged, "route", other)
    check(
        "FTF-0907-R3-2",
        "copy.copy admission with a swapped route is refused",
        _code(lambda: check_judge_request(forged, other, zero))
        == "external_judge_admission_missing",
    )
    check(
        "FTF-0907-R3-2",
        "copy.copy admission of the same route is refused too",
        _code(lambda: check_judge_request(copy.copy(adm2), _route(), zero))
        == "external_judge_admission_missing",
    )
    # R3-3: unset fields raise the module's own error.
    bare_route = object.__new__(JudgeRoute)
    bare_dest_route = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=object.__new__(Destination),
        fallbacks=(),
        fallbacks_enumerated=True,
    )
    bare_fb = _bypass(
        JudgeRoute,
        judge_model_id="judge-1",
        upstream=INTERNAL,
        fallbacks=(object.__new__(FallbackAlias),),
        fallbacks_enumerated=True,
    )
    for label, bad in (
        ("route", bare_route),
        ("destination", bare_dest_route),
        ("fallback", bare_fb),
    ):
        check(
            "FTF-0907-R3-3",
            f"unset {label} fields raise InvalidJudgeRequestError",
            _code(lambda bad=bad: admit_judge_route(bad, zero)) == "external_judge_invalid_request",
        )
    check(
        "FTF-0907-R3-3",
        "unset ProfilesInForce fields raise InvalidJudgeRequestError",
        _code(lambda: admit_judge_route(_route(), object.__new__(ProfilesInForce)))
        == "external_judge_invalid_request",
    )
    bare_auth = object.__new__(RouteAuthorization)
    check(
        "FTF-0907-R3-3",
        "unset RouteAuthorization fields raise InvalidJudgeRequestError",
        _code(
            lambda: admit_judge_route(_route(upstream=EXTERNAL), _profiles("standard"), bare_auth)
        )
        == "external_judge_invalid_request",
    )
    # R3-4: an external destination with an empty or missing provider is invalid, not a denial.
    for provider in ("", None):
        noprov = _bypass(
            JudgeRoute,
            judge_model_id="judge-1",
            upstream=_bypass(Destination, kind="external", provider=provider),
            fallbacks=(),
            fallbacks_enumerated=True,
        )
        check(
            "FTF-0907-R3-4",
            f"external destination with provider {provider!r} is invalid",
            _code(lambda noprov=noprov: admit_judge_route(noprov, _profiles("standard")))
            == "external_judge_invalid_request",
        )
    # R3-6: the private registry does not leak entries once an admission is collected.
    import gc

    from packages.security import external_judge_denial as _module

    before = len(_module._ADMITTED)
    tmp = admit_judge_route(_route(), zero)
    check("FTF-0907-R3-6", "admission is registered", len(_module._ADMITTED) == before + 1)
    del tmp
    gc.collect()
    check(
        "FTF-0907-R3-6",
        "registry entry dropped with the admission",
        len(_module._ADMITTED) == before,
    )
    # R4-1: mutating adm.route (a readable attribute) cannot rebind the admitted route.
    adm3 = admit_judge_route(_route(), zero)
    object.__setattr__(adm3.route, "judge_model_id", "judge-EVIL")
    sent3: list[Any] = []
    check(
        "FTF-0907-R4-1",
        "swapping adm.route does not rebind the admission",
        _code(
            lambda: guarded_judge_call(
                adm3, _route(judge_model_id="judge-EVIL"), zero, sent3.append
            )
        )
        == "external_judge_route_changed"
        and not sent3,
    )
    check(
        "FTF-0907-R4-1",
        "the original admitted route still passes",
        _code(lambda: guarded_judge_call(adm3, _route(), zero, sent3.append)) == "allowed",
    )
    check(
        "FTF-0907-R3-5",
        "non-callable send is refused before any check",
        _code(lambda: guarded_judge_call(adm2, _route(), zero, None))  # type: ignore[arg-type]
        == "external_judge_invalid_request",
    )


def test_fault_injection() -> None:
    baseline = _run_probe(None)
    check(
        "FTF-0907-FAULT",
        f"baseline probe runs ({baseline.get('ERROR', '')})",
        "ERROR" not in baseline,
    )
    expected = {
        "external": "external_judge_upstream_external",
        "unknown": "external_judge_upstream_unknown",
        "unknown_std": "external_judge_upstream_unknown",
        "std_noauth": "external_judge_upstream_external",
        "std_auth": "allowed",
        "managed_auth_private": "external_judge_upstream_external",
        "fb_external": "external_judge_fallback_denied",
        "fb_unknown": "external_judge_fallback_denied",
        "fb_unenum": "external_judge_fallback_denied",
        "fb_second": "external_judge_fallback_denied",
        "req_ok": "allowed",
        "req_none": "external_judge_admission_missing",
        "req_replaced": "external_judge_admission_missing",
        "req_changed": "external_judge_route_changed",
        "req_fb_added": "external_judge_route_changed",
        "req_tightened": "external_judge_upstream_external",
        "guard_denied": "external_judge_admission_missing",
        "weak_project": "external_judge_upstream_external",
        "weak_job": "external_judge_upstream_external",
        "sent": 0,
        "fb_16": "allowed",
        "fb_17": "external_judge_invalid_request",
        "reason": ["zero_egress", "judge", "external_judge_upstream_external", False],
    }
    for key, want in expected.items():
        check(
            "FTF-0907-FAULT",
            f"baseline {key} == {want!r} (got {baseline.get(key)!r})",
            baseline.get(key) == want,
        )
    text = MODULE.read_text(encoding="utf-8")
    for label, pattern, replacement, keys in _MUTATIONS:
        mutated, count = re.subn(pattern, replacement.replace("\\", "\\\\"), text, count=1)
        check("FTF-0907-FAULT", f"{label}: mutation pattern matches once", count == 1)
        if count != 1:
            continue
        result = _run_probe(mutated)
        changed = [k for k in keys if result.get(k) != baseline.get(k)]
        check(
            "FTF-0907-FAULT",
            f"{label}: probe changes (expected one of {keys}; got {result})",
            bool(changed),
        )


# -- Round 4: the repository's judge call path goes through the denial (ACC-2, NEG-1) -----------
#
# FTF-0617 `decide_judge_plan` admits the approved route with `admit_judge_route` and
# `run_private_judge` calls FTF-0616 `grade_llm_judge` only as the `send` of `guarded_judge_call`.
# Exercised over the certified FTF-0617 harness (real FTF-0901/H005/0616 code and a real local TLS
# gateway; only the DB boundary is the harness's tenant-scoped in-memory fake). Each protection has
# a fault -> RED row: the FTF-0617 module source is mutated in memory and the scenario must fail.

_WIRE_GUARD = (
    "        result = guarded_judge_call(\n"
    "            plan.judge_admission,\n"
    "            _judge_route(approval),\n"
    "            ProfilesInForce(organization_profile, project_profile, job_profile),\n"
    "            send,\n"
    "        )"
)


def _t17() -> Any:
    tasks = str(ROOT / "tests" / "tasks")
    if tasks not in sys.path:
        sys.path.insert(0, tasks)
    import test_ftf_0617 as t17  # the certified FTF-0617 harness (starts the local TLS gateway)

    return t17


def _wire_problems(mod: Any, t17: Any) -> list[str]:
    """Every wiring property on `mod` (the real FTF-0617 module or a mutant of it)."""
    problems: list[str] = []
    G = t17.G

    # 1. An admitted private plan judges, once, through the guard.
    plan = t17._private_plan(mod)
    if type(plan.judge_admission) is not JudgeAdmission:
        problems.append("W1: the private plan carries no FTF-0907 admission")
    outcome = t17.run(mod, plan)
    if outcome.blocked or outcome.passed is not True or G.candidate_requests != 1:
        problems.append(
            f"W1: admitted judge did not judge once ({outcome}, {G.candidate_requests})"
        )

    # 2. A route that is not the admitted one (external, unknown, malformed) is blocked before any
    #    request carries candidate content; the blocked outcome carries no verdict (Law 17).
    for label, upstream, want in (
        (
            "external",
            mod.JudgeDestinationRecord("external", "acme"),
            "external_judge_route_changed",
        ),
        (
            "managed",
            mod.JudgeDestinationRecord("managed_provider", "acme"),
            "external_judge_route_changed",
        ),
        ("unknown", None, "external_judge_route_changed"),
        (
            "internal with provider",
            mod.JudgeDestinationRecord("internal", "acme"),
            "external_judge_invalid_request",
        ),
    ):
        plan = t17._private_plan(mod)
        object.__setattr__(plan, "approval", dataclasses.replace(plan.approval, upstream=upstream))
        outcome = t17.run(mod, plan)
        if (
            not outcome.blocked
            or outcome.code != want
            or outcome.result is not None
            or outcome.passed is not None
            or G.requests
        ):
            problems.append(
                f"W2 {label}: {(outcome.blocked, outcome.code, outcome.passed)}, {len(G.requests)} requests"
            )

    # 3. A missing or foreign admission is blocked, nothing is sent.
    plan = t17._private_plan(mod)
    other = admit_judge_route(
        JudgeRoute("another-judge", INTERNAL, (), True), _profiles("zero_egress")
    )
    for label, admission, want in (
        ("missing", None, "external_judge_admission_missing"),
        (
            "hand-built",
            JudgeAdmission(JudgeRoute("private-judge", INTERNAL, (), True), "zero_egress"),
            "external_judge_admission_missing",
        ),
        ("issued for another route", other, "external_judge_route_changed"),
    ):
        object.__setattr__(plan, "judge_admission", admission)
        G.requests.clear()
        outcome = t17.run(mod, plan)
        if not outcome.blocked or outcome.code != want or G.requests:
            problems.append(
                f"W3 {label}: {(outcome.blocked, outcome.code)}, {len(G.requests)} requests"
            )

    # 4. A denial at admission is never a private plan: the plan falls through to human review /
    #    blocked with the denial code as the approval defect, and no candidate content is sent.
    real_admit = mod.admit_judge_route
    mod.admit_judge_route = lambda route, profiles: real_admit(
        dataclasses.replace(route, upstream=EXTERNAL), profiles
    )
    try:
        t17.reset()
        t17.add_all_roles()
        plan = t17.decide(mod)
    finally:
        mod.admit_judge_route = real_admit
    if (
        plan.mode is not mod.JudgeMode.BLOCKED
        or plan.approval_defect != "external_judge_upstream_external"
        or plan.judge_admission is not None
        or G.candidate_requests
    ):
        problems.append(f"W4: admission denial issued {plan.mode.value}/{plan.approval_defect}")
    return problems


_WIRE_FAULTS: list[tuple[str, str, str]] = [
    (
        "WF1 guard removed: grade_llm_judge called directly",
        _WIRE_GUARD,
        "        result = send(_judge_route(approval))",
    ),
    (
        "WF2 plan issued without its admission",
        "                        judge_admission=admitted,\n",
        "                        judge_admission=None,\n",
    ),
    (
        "WF3 admission denial ignored",
        "                if isinstance(admitted, str):\n                    defect = admitted\n",
        "                if False:\n                    defect = admitted\n",
    ),
    (
        "WF4 denial turned into a verdict",
        "        return _blocked(exc.code)\n",
        "        return JudgeOutcome(False, None)\n",
    ),
    (
        "WF5 route built from the plan, not re-read from the approval",
        "            _judge_route(approval),\n            ProfilesInForce",
        "            plan.judge_admission.route if plan.judge_admission is not None else None,\n            ProfilesInForce",
    ),
]


def test_r5_wired_judge_path() -> None:
    t17 = _t17()
    if t17.PORT == 0:
        check("FTF-0907-WIRE", "BLOCKED_EXTERNAL: the local TLS gateway could not start", False)
        return
    import workers.evaluation.zero_egress_judge_policy as zm

    t17.install(zm)
    for problem in _wire_problems(zm, t17):
        check("FTF-0907-WIRE", problem, False)
    for label, old, new in _WIRE_FAULTS:
        try:
            mutant = t17.load_mutant(old, new)
        except AssertionError as exc:
            check("FTF-0907-WIRE-FAULT", f"{label}: anchor missing ({exc})", False)
            continue
        try:
            red = bool(_wire_problems(mutant, t17))
        except Exception:  # noqa: BLE001
            red = True
        check("FTF-0907-WIRE-FAULT", f"{label}: stayed GREEN", red)


def test_r5_invalid_effect_request_is_a_denial() -> None:
    """Advisory: an FTF-0901 `InvalidEffectRequestError` raised inside `enforce_effect` is this
    module's own denial, never a raw error. Fault: drop it from the caught set -> RED."""
    import types

    from packages.security.security_profile_enforcement import InvalidEffectRequestError

    def outcome_of(mod: Any) -> str:
        def raiser(*_a: Any, **_k: Any) -> None:
            raise InvalidEffectRequestError("x")

        real = mod.enforce_effect
        mod.enforce_effect = raiser
        try:
            mod.admit_judge_route(_route(), _profiles("standard"))
        except mod.ExternalJudgeDeniedError as exc:
            return exc.code
        except Exception as exc:  # noqa: BLE001
            return f"EXC:{type(exc).__name__}"
        finally:
            mod.enforce_effect = real
        return "allowed"

    import packages.security.external_judge_denial as ejd

    check(
        "FTF-0907-A3",
        "InvalidEffectRequestError inside enforce_effect is external_judge_upstream_external",
        outcome_of(ejd) == "external_judge_upstream_external",
    )
    text = MODULE.read_text(encoding="utf-8")
    old = "RouteNotAuthorizedError, InvalidEffectRequestError):"
    check("FTF-0907-A3-FAULT", "anchor present once", text.count(old) == 1)
    mutant = types.ModuleType("external_judge_denial_mutant_a3")
    mutant.__file__ = str(MODULE)
    sys.modules[mutant.__name__] = mutant
    try:
        exec(
            compile(text.replace(old, "RouteNotAuthorizedError):"), str(MODULE), "exec"),
            mutant.__dict__,
        )  # noqa: S102
    finally:
        sys.modules.pop(mutant.__name__, None)
    check(
        "FTF-0907-A3-FAULT",
        "dropping InvalidEffectRequestError from the caught set stays GREEN",
        outcome_of(mutant) != "external_judge_upstream_external",
    )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FTF-0907 External judge denial tests: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-0907 External judge denial tests: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
