#!/usr/bin/env python3
# mypy: disable-error-code="misc"
"""FTF-1004 -- LoRA loading: verified base + approved adapters, rank/base/template/tenant refusals
and the per-route readiness proof (no GPU needed; the engine here is a SIMULATED stand-in that
answers per route, listed in docs/certifications/gpu-owed.md until a real GPU run).

Nothing a caller claims is trusted: rank, template and tokenizer facts are read from the adapter's
and the base's own verified files. Readiness proves each route is listed as a child of the served
base, names itself in its answer and answers differently from the base and from every other
adapter route. NOT proven: that a route's output equals an APPROVED reference output -- nothing
stores one today (follow-up FTF-1004-F1), so a distinct answer of any text reads ready.

Acceptance: "Load verified base+adapter via supported configuration and prove output/parity for
correct model route."
Negative: "Wrong rank/base/template or cross-tenant adapter guessing cannot produce accepted ready
endpoint."

Run: uv run python3 tests/tasks/test_ftf_1004.py
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import struct
import sys
import tempfile
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.deploy.adapters.vllm_adapter import lora_loading as ll  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402

from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-1004"
ORG, OTHER_ORG = "org-7f3a", "org-9c11"
PROJECT = "proj-support"
SECRET = "openbao://kv/serving/support-agent/api-key"
KEY = "k-" + hashlib.sha256(b"ftf-1004").hexdigest()[:16]
SERVED = "support-agent-v7"
TEMPLATE = "{{ messages }}"
ANSWERS = {SERVED: "base route", "tone": "formal route", "billing": "ledger route"}


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def refused(label: str, action: Callable[[], object], code: str, reason: str | None = None) -> None:
    try:
        action()
    except sc.VllmServingConfigError as exc:
        check(f"{label}: code {code} (got {exc.code}/{exc.reason})", exc.code == code)
        if reason is not None:
            check(f"{label}: reason {reason} (got {exc.reason})", exc.reason == reason)
        check(f"{label}: str is code: reason", str(exc) == f"{exc.code}: {exc.reason}")
        return
    check(f"{label}: expected refusal {code}, got success", False)


def safetensors(values: tuple[float, ...]) -> bytes:
    header = json.dumps(
        {"w": {"dtype": "F32", "shape": [len(values)], "data_offsets": [0, 4 * len(values)]}}
    ).encode()
    header += b" " * (-len(header) % 8)
    return struct.pack("<Q", len(header)) + header + struct.pack(f"<{len(values)}f", *values)


def lora_weights(rank: int) -> bytes:
    """A real safetensors file with a lora_A [rank, 4] and a lora_B [4, rank] tensor."""
    size = 4 * rank * 4
    header = json.dumps(
        {
            "base.lora_A.weight": {"dtype": "F32", "shape": [rank, 4], "data_offsets": [0, size]},
            "base.lora_B.weight": {
                "dtype": "F32",
                "shape": [4, rank],
                "data_offsets": [size, 2 * size],
            },
        }
    ).encode()
    header += b" " * (-len(header) % 8)
    return struct.pack("<Q", len(header)) + header + bytes(2 * size)


class Fixture:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ftf-1004-"))
        self.root = self.tmp / "approved"
        self.write(
            "models/base",
            {
                "config.json": json.dumps({"architectures": ["LlamaForCausalLM"]}),
                "tokenizer_config.json": json.dumps({"chat_template": TEMPLATE}),
                "model.safetensors": safetensors((0.5, -1.0)),
            },
        )
        for name, rank in (("tone", 8), ("billing", 16)):
            self.write(f"adapters/{name}", self.adapter_files(rank))
        self.declaration = sc.ServingDeclaration("127.0.0.1", (8100,), SECRET, (self.root,))
        self.refresh()

    @staticmethod
    def adapter_files(rank: int, **config: Any) -> dict[str, str | bytes]:
        return {
            "adapter_config.json": json.dumps({"r": rank, "peft_type": "LORA", **config}),
            "adapter_model.safetensors": lora_weights(rank)
            if type(rank) is int and rank > 0
            else safetensors((1.0,)),
        }

    def write(self, uri: str, files: dict[str, str | bytes]) -> None:
        directory = self.root / uri
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (directory / name).write_bytes(
                content.encode() if isinstance(content, str) else content
            )

    def digest(self, uri: str) -> str:
        return "sha256:" + resolve_local_artifact(self.root, uri).manifest_sha256

    def refresh(self, org: str = ORG) -> None:
        """Rebuilds the registry refs from the files as they are now."""
        self.artifact = sc.VerifiedArtifactRef(
            ORG, PROJECT, "mv-base", self.root, "models/base", self.digest("models/base")
        )
        self.adapters = tuple(
            sc.ApprovedAdapterRef(
                n,
                org,
                PROJECT,
                f"mv-{n}",
                self.root,
                f"adapters/{n}",
                self.digest(f"adapters/{n}"),
                self.artifact.registry_weights_digest,
            )  # fmt: skip
            for n in ("tone", "billing")
        )

    def request(self, **over: Any) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "organization_id": ORG, "project_id": PROJECT, "deployment_id": "dep-1",
            "model_version_id": "mv-base", "served_model_name": SERVED, "host": "127.0.0.1",
            "port": 8100, "max_model_len": 4096, "max_num_seqs": 16,
            "gpu_memory_utilization": 0.85, "dtype": "bfloat16", "tensor_parallel_size": 1,
            "seed": 7, "adapters": ["tone", "billing"], "max_lora_rank": 16,
            # FTF-1003-P3's required serving bounds (the engine's waiting queue and the front)
            "max_num_queued_reqs": 32, "max_request_bytes": 65536, "max_output_tokens": 256,
            "max_response_s": 120,
        }  # fmt: skip
        doc.update(over)
        return doc

    def verify(self, request: dict[str, Any] | None = None, **kw: Any) -> None:
        args: dict[str, Any] = {
            "artifact": self.artifact, "adapters": self.adapters,
            "declaration": self.declaration,
        }  # fmt: skip
        args.update(kw)
        ll.verify_lora_loading(request or self.request(), **args)

    def plan(self) -> ll.LoraLoadingPlan:
        return ll.LoraLoadingPlan(SERVED, ("tone", "billing"))

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


# -- a SIMULATED engine over a real socket (isolated test double; real vLLM: gpu-owed.md) --------


def serve_engine(**mode: Any) -> tuple[HTTPServer, str]:
    answers = {**ANSWERS, **mode.get("answers", {})}
    served = mode.get("served", SERVED)
    served_ids = mode.get("ids", [served, "tone", "billing"])
    parent = mode.get("parent", served)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def _send(self, status: int, body: object) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _auth(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {KEY}"

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(mode.get("health", 200), {})
            elif self.path == "/v1/models" and (self._auth() or mode.get("no_auth")):
                self._send(
                    200,
                    mode["data"] if "data" in mode else {
                        "data": [
                            {"id": i, "parent": mode.get("base_parent") if i == served else parent}
                            for i in served_ids
                        ]
                    },
                )  # fmt: skip
            else:
                self._send(401, {})

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self._auth() or body.get("temperature") != 0:
                self._send(401, {})
                return
            route = body["model"]
            if route == served and mode.get("fail_base"):
                self._send(500, {})
                return
            content = answers.get(mode.get("route_alias", {}).get(route, route), "")
            self._send(
                200,
                {
                    **(
                        {}
                        if mode.get("no_model")
                        else {"model": mode.get("echo", {}).get(route, route)}
                    ),
                    "choices": [
                        {"message": {"role": "assistant", "content": mode.get("content", content)}}
                    ],
                },
            )

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"127.0.0.1:{server.server_port}"


def probe_with(plan: ll.LoraLoadingPlan, **mode: Any) -> Any:
    server, endpoint = serve_engine(**mode)
    try:
        return ll.LoraEngineProbe(plan).probe(endpoint, plan.served_model_name, KEY)
    finally:
        server.shutdown()
        server.server_close()


def probe_split(plan: ll.LoraLoadingPlan, front: dict[str, Any], engine: dict[str, Any]) -> Any:
    """The serving address and the engine's own address are two servers."""
    front_server, endpoint = serve_engine(**front)
    engine_server, engine_address = serve_engine(**engine)
    try:
        return ll.LoraEngineProbe(plan).probe(
            endpoint, plan.served_model_name, KEY, engine=engine_address
        )
    finally:
        for server in (front_server, engine_server):
            server.shutdown()
            server.server_close()


def main() -> int:
    fx = Fixture()
    try:
        # positive: verified base + adapters accepted; the compiler agrees (argv loads at startup)
        fx.verify()
        compiled = sc.compile_serving_inputs(
            fx.request(), declaration=fx.declaration, artifact=fx.artifact, adapters=fx.adapters
        )
        check("adapters load at startup via --lora-modules",
              "--lora-modules" in compiled.argv and "--enable-lora" in compiled.argv)  # fmt: skip
        check("no runtime adapter updating",
              compiled.environment.get("VLLM_ALLOW_RUNTIME_LORA_UPDATING") == "0")  # fmt: skip
        ok = probe_with(fx.plan())
        check("ready on the correct routes", ok.ready and ok.code == "ready")

        # negative: wrong rank (the adapter's own config vs its own tensors; and above the
        # deployment ceiling). No rank is declared by a caller any more.
        for label, config_rank, tensor_rank in (
            ("config r below the rank of its tensors", 8, 16),
            ("config r above the rank of its tensors", 8, 4),
        ):
            fx.write("adapters/tone", {**fx.adapter_files(config_rank),
                     "adapter_model.safetensors": lora_weights(tensor_rank)})  # fmt: skip
            fx.refresh()
            refused(label, fx.verify, "adapter_rank_mismatch",
                    "adapter_tensor_ranks_differ_from_its_config")  # fmt: skip
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()
        fx.verify()
        refused("rank above ceiling", lambda: fx.verify(fx.request(max_lora_rank=8)),
                "adapter_rank_mismatch", "adapter_rank_above_declared_ceiling")  # fmt: skip
        refused("rank one above ceiling", lambda: fx.verify(fx.request(max_lora_rank=15)),
                "adapter_rank_mismatch", "adapter_rank_above_declared_ceiling")  # fmt: skip
        fx.verify(fx.request(max_lora_rank=16))  # a rank exactly at the ceiling is accepted

        # negative: wrong base
        other_base = dataclasses.replace(fx.artifact, registry_weights_digest="sha256:" + "0" * 64)
        refused("adapter trained on another base",
                lambda: fx.verify(artifact=other_base), "artifact_digest_mismatch")  # fmt: skip
        other = tuple(dataclasses.replace(a, base_weights_digest="sha256:" + "1" * 64)
                      for a in fx.adapters)  # fmt: skip
        refused(
            "recorded base digest differs",
            lambda: fx.verify(adapters=other),
            "adapter_not_approved",
            "adapter_not_approved_for_this_base",
        )

        # negative: wrong template
        other_tpl = json.dumps({"chat_template": "x"})
        fx.write("adapters/tone", {**fx.adapter_files(8), "tokenizer_config.json": other_tpl})
        fx.refresh()
        refused("adapter carries another template", fx.verify, "adapter_template_mismatch",
                "adapter_template_differs_from_base")  # fmt: skip
        same_tpl = json.dumps({"chat_template": TEMPLATE})
        fx.write("adapters/tone", {**fx.adapter_files(8), "tokenizer_config.json": same_tpl})
        fx.refresh()
        fx.verify()  # the same template is accepted
        # the base's template is read from the base's own files: when the base changes its
        # template, or carries none, an adapter still carrying the old one is refused
        base_tokenizer = fx.root / "models/base/tokenizer_config.json"
        base_tokenizer.write_text(json.dumps({"chat_template": "{{ changed }}"}))
        fx.refresh()
        refused("base carries another template than the adapter", fx.verify,
                "adapter_template_mismatch", "adapter_template_differs_from_base")  # fmt: skip
        base_tokenizer.write_text(json.dumps({"bos_token": "<s>"}))
        fx.refresh()
        refused("adapter carries a template while the base carries none", fx.verify,
                "adapter_template_mismatch", "adapter_template_differs_from_base")  # fmt: skip
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()
        fx.verify()  # neither the base nor the adapters carry a template: accepted
        base_tokenizer.write_text(json.dumps({"chat_template": TEMPLATE}))
        fx.refresh()
        fx.verify()

        # negative: tokenizer additions, extra modules, non-LoRA
        fx.write("adapters/tone", {**fx.adapter_files(8), "added_tokens.json": "{}"})
        fx.refresh()
        refused("tokenizer additions", fx.verify, "adapter_tokenizer_additions_refused")
        fx.write("adapters/tone", fx.adapter_files(8))
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", fx.adapter_files(8, modules_to_save=["embed_tokens"]))
        fx.refresh()
        refused("extra saved modules", fx.verify, "adapter_tokenizer_additions_refused")
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", {"adapter_config.json": json.dumps({"r": 8, "peft_type": "IA3"}),
                                   "adapter_model.safetensors": lora_weights(8)})  # fmt: skip
        fx.refresh()
        refused("not a LoRA adapter", fx.verify, "adapter_config_invalid")
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()

        # negative: cross-tenant adapter guessing
        fx.refresh(org=OTHER_ORG)
        refused("adapter of another organization", fx.verify, "adapter_not_approved",
                "adapter_set_differs_from_approved")  # fmt: skip
        fx.refresh()
        refused("name never approved", lambda: fx.verify(fx.request(adapters=["tone", "ghost"])),
                "adapter_not_approved", "adapter_set_differs_from_approved")  # fmt: skip
        one = fx.request(adapters=["tone"])
        refused("an approved adapter that is not requested", lambda: fx.verify(one),
                "adapter_not_approved", "adapter_set_differs_from_approved")  # fmt: skip
        refused("a requested adapter with no approved ref",
                lambda: fx.verify(adapters=fx.adapters[:1]),
                "adapter_not_approved", "adapter_set_differs_from_approved")  # fmt: skip
        foreign = dataclasses.replace(
            fx.adapters[0], name="extra", organization_id=OTHER_ORG, model_version_id="mv-extra"
        )
        refused("a ref of another organization handed in beside the approved ones",
                lambda: fx.verify(adapters=(*fx.adapters, foreign)),
                "adapter_not_approved", "adapter_set_differs_from_approved")  # fmt: skip
        other_project = dataclasses.replace(foreign, organization_id=ORG, project_id="proj-other")
        refused("a ref of another project handed in beside the approved ones",
                lambda: fx.verify(adapters=(*fx.adapters, other_project)),
                "adapter_not_approved", "adapter_set_differs_from_approved")  # fmt: skip
        # one set of weights is never served under two route names
        same_version = (
            fx.adapters[0],
            dataclasses.replace(fx.adapters[1], model_version_id=fx.adapters[0].model_version_id),
        )
        refused("two refs with the same model version", lambda: fx.verify(adapters=same_version),
                "adapter_not_approved", "adapter_served_under_two_names")  # fmt: skip
        same_directory = (
            fx.adapters[0],
            dataclasses.replace(fx.adapters[0], name="billing", model_version_id="mv-billing"),
        )
        refused("two refs pointing at the same directory under two names",
                lambda: fx.verify(adapters=same_directory),
                "adapter_not_approved", "adapter_served_under_two_names")  # fmt: skip
        dotted = fx.adapters[0].source_uri.replace("/", "/./", 1)
        assert dotted != fx.adapters[0].source_uri
        same_place = (
            fx.adapters[0],
            dataclasses.replace(
                fx.adapters[0], name="billing", model_version_id="mv-billing", source_uri=dotted
            ),
        )
        refused("one directory spelled two ways under two names",
                lambda: fx.verify(adapters=same_place),
                "adapter_not_approved", "adapter_served_under_two_names")  # fmt: skip
        fx.verify()

        # negative: unreadable inputs refuse with a typed code (never an unhandled error)
        refused("adapters not a list", lambda: fx.verify(fx.request(adapters="tone")),
                "adapter_config_invalid", "adapters_must_be_a_list")  # fmt: skip
        # requested names are used exactly as written (never normalized) and never repeated
        for label, requested in (
            ("uppercase requested name", ["Tone", "billing"]),
            ("padded requested name", [" tone", "billing"]),
            ("empty requested name", ["", "tone", "billing"]),
            ("duplicate requested name", ["tone", "tone", "billing"]),
        ):
            refused(label, lambda requested=requested: fx.verify(fx.request(adapters=requested)),
                    "adapter_config_invalid", "adapter_names_invalid")  # fmt: skip
        # the rank is the adapter's own `r`: anything but a positive integer is unreadable
        unreadable: tuple[tuple[str, Any], ...] = (
            ("string rank", "8"), ("boolean rank", True), ("zero rank", 0),
            ("negative rank", -8), ("float rank", 8.0), ("null rank", None),
        )  # fmt: skip
        for label, rank in unreadable:
            fx.write("adapters/tone", fx.adapter_files(rank))
            fx.refresh()
            refused(label, fx.verify, "adapter_config_invalid", "adapter_rank_unreadable")
        fx.write("adapters/tone", {**fx.adapter_files(8),
                 "adapter_config.json": json.dumps({"peft_type": "LORA"})})  # fmt: skip
        fx.refresh()
        refused("adapter config names no rank", fx.verify, "adapter_config_invalid",
                "adapter_rank_unreadable")  # fmt: skip
        fx.write("adapters/tone", fx.adapter_files(1))  # the smallest rank is a valid rank
        fx.refresh()
        fx.verify()
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()
        # a template that is not text, and an adapter tokenizer config with no template
        cfg = json.dumps({"chat_template": 5})
        fx.write("adapters/tone", {**fx.adapter_files(8), "tokenizer_config.json": cfg})
        fx.refresh()
        refused("template is not text", fx.verify, "adapter_config_invalid",
                "chat_template_is_not_text")  # fmt: skip
        cfg = json.dumps({"bos_token": "<s>"})
        fx.write("adapters/tone", {**fx.adapter_files(8), "tokenizer_config.json": cfg})
        fx.refresh()
        fx.verify()  # no template of its own: the base's applies
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()

        # review round 1: effective-rank, template-file and tokenizer-file bypasses
        for label, extra in (
            ("rank_pattern", {"rank_pattern": {"q_proj": 64}}),
            ("alpha_pattern", {"alpha_pattern": {"q_proj": 64}}),
            ("DoRA", {"use_dora": True}),
            ("trainable tokens", {"trainable_token_indices": [1]}),
            ("embedding target", {"target_modules": ["embed_tokens"]}),
            ("lm_head target", {"target_modules": ["model.lm_head"]}),
        ):
            shutil.rmtree(fx.root / "adapters/tone")
            fx.write("adapters/tone", fx.adapter_files(8, **extra))
            fx.refresh()
            refused(label, fx.verify, "adapter_config_invalid")
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write(
            "adapters/tone", {**fx.adapter_files(8), "adapter_model.safetensors": lora_weights(64)}
        )
        fx.refresh()
        refused("tensors of another rank than r", fx.verify, "adapter_rank_mismatch",
                "adapter_tensor_ranks_differ_from_its_config")  # fmt: skip
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write(
            "adapters/tone",
            {**fx.adapter_files(8), "adapter_model.safetensors": safetensors((1.0,))},
        )
        fx.refresh()
        refused(
            "non-matrix tensor", fx.verify, "adapter_config_invalid", "adapter_weights_unreadable"
        )
        plain = json.dumps(
            {"w": {"dtype": "F32", "shape": [8, 8], "data_offsets": [0, 256]}}
        ).encode()
        plain += b" " * (-len(plain) % 8)
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", {**fx.adapter_files(8), "adapter_model.safetensors":
                 struct.pack("<Q", len(plain)) + plain + bytes(256)})  # fmt: skip
        fx.refresh()
        refused("a matrix that is no lora tensor", fx.verify, "adapter_rank_mismatch")
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", {**fx.adapter_files(8), "adapter_model.safetensors": b"junk"})
        fx.refresh()
        refused(
            "unreadable weights", fx.verify, "adapter_config_invalid", "adapter_weights_unreadable"
        )
        for label, files in (
            ("template in chat_template.jinja", {"chat_template.jinja": "{{ other }}"}),
            (
                "template in chat_template.json",
                {"chat_template.json": json.dumps({"chat_template": "y"})},
            ),
            (
                "template sources disagree",
                {
                    "chat_template.jinja": TEMPLATE,
                    "tokenizer_config.json": json.dumps({"chat_template": "z"}),
                },
            ),
        ):
            shutil.rmtree(fx.root / "adapters/tone")
            fx.write("adapters/tone", {**fx.adapter_files(8), **files})
            fx.refresh()
            refused(label, fx.verify, "adapter_template_mismatch")
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", {**fx.adapter_files(8), "chat_template.jinja": TEMPLATE})
        fx.refresh()
        fx.verify()  # the base's own template in another file is accepted
        for name in ("vocab.txt", "spiece.model", "tekken.json", "special_tokens_map.json"):
            shutil.rmtree(fx.root / "adapters/tone")
            fx.write("adapters/tone", {**fx.adapter_files(8), name: "x"})
            fx.refresh()
            refused(f"unlisted file {name}", fx.verify, "adapter_tokenizer_additions_refused")
        for key in ("added_tokens_decoder", "additional_special_tokens"):
            shutil.rmtree(fx.root / "adapters/tone")
            fx.write(
                "adapters/tone",
                {**fx.adapter_files(8), "tokenizer_config.json": json.dumps({key: {}})},
            )
            fx.refresh()
            refused(f"tokenizer config adds tokens ({key})", fx.verify,
                    "adapter_tokenizer_additions_refused", "adapter_adds_tokens")  # fmt: skip
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()
        fx.verify()
        refused("base artifact of another organization", lambda: fx.verify(
            artifact=dataclasses.replace(fx.artifact, organization_id=OTHER_ORG)),
            "adapter_not_approved", "base_artifact_outside_request_scope")  # fmt: skip
        twice = (*fx.adapters, fx.adapters[0])
        refused("ambiguous approved name", lambda: fx.verify(adapters=twice),
                "adapter_not_approved", "adapter_name_is_ambiguous")  # fmt: skip
        for label, request in (
            (
                "missing organization",
                {k: v for k, v in fx.request().items() if k != "organization_id"},
            ),
            ("string ceiling", fx.request(max_lora_rank="16")),
            ("unhashable adapter name", fx.request(adapters=[["tone"], "billing"])),
        ):
            refused(label, lambda request=request: fx.verify(request), "adapter_config_invalid")

        # weights header shapes
        def weights_case(label: str, blob: bytes, code: str, reason: str | None = None) -> None:
            shutil.rmtree(fx.root / "adapters/tone")
            fx.write("adapters/tone", {**fx.adapter_files(8), "adapter_model.safetensors": blob})
            fx.refresh()
            if code == "ok":
                fx.verify()
            else:
                refused(label, fx.verify, code, reason)

        def framed(header: bytes, pad_to: int | None = None) -> bytes:
            if pad_to is not None:
                header += b" " * (pad_to - len(header))
            return struct.pack("<Q", len(header)) + header + bytes(2 * 4 * 8 * 4)

        lora = json.dumps(
            {
                "a.lora_A.weight": {"dtype": "F32", "shape": [8, 4], "data_offsets": [0, 128]},
                "a.lora_B.weight": {"dtype": "F32", "shape": [4, 8], "data_offsets": [128, 256]},
            }
        ).encode()
        cap = ll._HEADER_MAX_BYTES
        weights_case("header exactly at the bound", framed(lora, cap), "ok")
        weights_case("header one past the bound", framed(lora, cap + 1), "adapter_config_invalid",
                     "adapter_weights_unreadable")  # fmt: skip
        weights_case("fewer than eight bytes", b"abc", "adapter_config_invalid",
                     "adapter_weights_unreadable")  # fmt: skip
        weights_case("header is not an object", framed(b"[1]"), "adapter_config_invalid",
                     "adapter_weights_unreadable")  # fmt: skip
        weights_case("metadata-looking key that is not metadata", framed(json.dumps(
            {"__METADATA__": {"x": "y"}}).encode()), "adapter_config_invalid",
            "adapter_weights_unreadable")  # fmt: skip
        weights_case("real metadata is skipped", framed(json.dumps(
            {"__metadata__": {"format": "pt"}, **json.loads(lora)}).encode()), "ok")  # fmt: skip
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", {**fx.adapter_files(8)})
        (fx.root / "adapters/tone/chat_template.jinja").write_bytes(b"\xff\xfe\x00bad")
        fx.refresh()
        refused("template file is not UTF-8", fx.verify, "adapter_config_invalid",
                "chat_template_unreadable")  # fmt: skip
        shutil.rmtree(fx.root / "adapters/tone")
        fx.write("adapters/tone", fx.adapter_files(8))
        fx.refresh()

        # readiness: every refusal leaves the endpoint NOT ready
        plan = fx.plan()
        cases: list[tuple[str, dict[str, Any], str]] = [
            ("unexpected extra adapter loaded", {"ids": [SERVED, "tone", "billing", "rogue"]},
             "adapter_set_unexpected"),
            ("adapter missing", {"ids": [SERVED, "tone"]}, "adapter_set_unexpected"),
            ("adapter not a child of the base", {"parent": "other"}, "adapter_not_a_child_of_base"),
            ("adapter route answers the base's output", {"answers": {"tone": ANSWERS[SERVED]}},
             "adapter_not_applied"),
            ("second adapter route answers the base's output",
             {"answers": {"billing": ANSWERS[SERVED]}}, "adapter_not_applied"),
            ("two adapter routes answer the same text as each other",
             {"answers": {"billing": ANSWERS["tone"]}}, "adapter_not_applied"),
            ("one adapter's weights answer on both adapter routes",
             {"route_alias": {"billing": "tone"}}, "adapter_not_applied"),
            ("adapter route answers as the base", {"echo": {"tone": SERVED}},
             "adapter_route_unverified"),
            ("route answered by another model", {"echo": {"tone": "billing"}},
             "adapter_route_unverified"),
            ("base listed as a child of another model", {"base_parent": "x"},
             "served_model_missing"),
            ("base route fails", {"fail_base": True}, "inference_probe_failed"),
            ("base route answered by another model", {"echo": {SERVED: "tone"}},
             "inference_probe_failed"),
            ("health 503", {"health": 503}, "engine_health_unavailable"),
            ("listing is not an object", {"data": []}, "served_model_missing"),
            ("listing entries are not objects", {"data": {"data": ["x"]}},
             "served_model_missing"),
            ("answer content is not text", {"content": 5}, "inference_probe_failed"),
            ("answer names no model", {"no_model": True}, "inference_probe_failed"),
            ("listing id is not text", {"data": {"data": [{"id": ["x"]}]}},
             "adapter_set_unexpected"),
            ("no authentication", {"no_auth": True}, "authentication_not_enforced"),
        ]  # fmt: skip
        for label, mode, code in cases:
            result = probe_with(plan, **mode)
            check(f"{label}: not ready", not result.ready)
            check(f"{label}: code {code} (got {result.code})", result.code == code)
        # NOT proven (follow-up FTF-1004-F1): equality with an approved reference output. Nothing
        # stores one, so a route whose answer is distinct reads ready whatever its text is.
        for label, drifted in (("adapter", "tone"), ("base", SERVED)):
            check(
                f"{label} answer of another text is still ready (no reference: FTF-1004-F1)",
                probe_with(plan, answers={drifted: "drifted"}).code == "ready",
            )
        check(
            "no parity code is left to report",
            not any("parity" in code for code in ll.LORA_LOADING_ERROR_CODES)
            and not hasattr(ll, "LoraAdapterBinding"),
        )
        # `engine=`: /health is asked on the engine's own address, everything else on the endpoint
        down = probe_split(plan, front={}, engine={"health": 503})
        check(
            f"healthy endpoint, engine address 503: engine_health_unavailable (got {down.code})",
            not down.ready and down.code == "engine_health_unavailable",
        )
        up = probe_split(plan, front={"health": 503}, engine={"ids": [SERVED], "no_auth": True})
        check(
            f"endpoint /health 503, engine address healthy: ready (got {up.code})",
            up.ready and up.code == "ready",
        )
        listing = probe_split(plan, front={"ids": [SERVED, "tone"]}, engine={})
        check(
            f"the listing is asked on the endpoint, not the engine address (got {listing.code})",
            not listing.ready and listing.code == "adapter_set_unexpected",
        )
        # route names are used exactly as approved (case and padding are never normalized)
        mixed = dataclasses.replace(plan, served_model_name="Support-V7")
        check(
            "mixed-case served name is ready",
            probe_with(mixed, served="Support-V7", answers={"Support-V7": ANSWERS[SERVED]}).ready,
        )
        capital = dataclasses.replace(plan, adapters=("Tone", plan.adapters[1]))
        check(
            "mixed-case adapter name is ready",
            probe_with(
                capital,
                ids=[SERVED, "Tone", "billing"],
                answers={"Tone": ANSWERS["tone"]},
            ).ready,
        )
        check("no authentication is flagged unsafe", probe_with(plan, no_auth=True).unsafe)
        server, endpoint = serve_engine()
        try:
            wrong_name = ll.LoraEngineProbe(plan).probe(endpoint, "other", KEY)
        finally:
            server.shutdown()
            server.server_close()
        check("a different served name is refused", wrong_name.code == "served_model_missing")
        check("engine down is not ready",
              not ll.LoraEngineProbe(plan).probe("127.0.0.1:1", SERVED, KEY).ready)  # fmt: skip
    finally:
        fx.close()
    for line in FAILURES:
        print(line)
    print(f"{CID}: {'FAIL' if FAILURES else 'PASS'} ({len(FAILURES)} failures)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
