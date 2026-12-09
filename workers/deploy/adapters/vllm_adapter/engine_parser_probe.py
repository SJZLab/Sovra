"""Runs INSIDE the pinned vLLM engine environment (workers/deploy/vllm_engine), never in the
Factory process (FTF-1003-P1). `serving_config_compiler.validate_with_pinned_vllm` starts it as
`<engine python> -I engine_parser_probe.py` with a clean environment and the compiled argv as JSON
on stdin. It hands the argv to the pinned release's OWN serve parser (`make_arg_parser`, the parser
`vllm serve` builds), its own pre-load checks (`validate_parsed_serve_args`) and its own engine
argument mapping (`AsyncEngineArgs.from_cli_args`), then prints one JSON line: the installed
versions, the telemetry/runtime-adapter switches as vLLM itself reads them, and the parsed values
the compiler asked for. No engine is started and no model is loaded.

Output on refusal: `{"ok": false, "error": <exception class name>}` -- never the message, which can
echo argument values.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from importlib import metadata
from pathlib import Path
from typing import Any


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items())}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if hasattr(value, "name") and hasattr(value, "path"):  # LoRAModulePath
        return [value.name, value.path]
    return repr(value)


def installed_identity(distribution: metadata.Distribution) -> dict[str, Any]:
    """The installed engine against its own wheel RECORD: every `vllm/` file must hash to its
    RECORD value, and the sorted `path,hash` rows are digested (the wheel's content identity, which
    the Factory maps to the locked wheel sha256)."""
    rows = [line.split(",") for line in (distribution.read_text("RECORD") or "").splitlines()]
    package = sorted(
        (r[0], r[1]) for r in rows if len(r) == 3 and r[0].startswith("vllm/") and r[1]
    )
    intact = bool(package)
    for path, recorded in package:
        data = Path(str(distribution.locate_file(path))).read_bytes()
        # RECORD stores the urlsafe base64 sha256 (44 characters) without its one `=` of padding
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()[:43]
        intact = intact and recorded == f"sha256={digest}"
    listing = "\n".join(f"{path},{recorded}" for path, recorded in package)
    return {
        "record_sha256": hashlib.sha256(listing.encode()).hexdigest(),
        "files_intact": intact,
    }


def main() -> int:
    request = json.loads(sys.stdin.read())
    argv = request["argv"]
    namespace_keys = request["namespace_keys"]
    engine_keys = request["engine_keys"]
    result: dict[str, Any] = {"ok": False}
    try:
        result["vllm_version"] = metadata.version("vllm")
        result["setuptools_version"] = metadata.version("setuptools")
        result["installed"] = installed_identity(metadata.distribution("vllm"))
        import vllm.envs as envs
        from vllm.engine.arg_utils import AsyncEngineArgs
        from vllm.entrypoints.common.cli_args import make_arg_parser, validate_parsed_serve_args
        from vllm.plugins import load_plugins_by_group
        from vllm.utils.argparse_utils import FlexibleArgumentParser

        parser = make_arg_parser(FlexibleArgumentParser(prog="vllm serve", exit_on_error=False))
        args = parser.parse_args(argv)
        validate_parsed_serve_args(args)
        engine = AsyncEngineArgs.from_cli_args(args)
        result["namespace"] = {k: _plain(getattr(args, k, "<absent>")) for k in namespace_keys}
        result["engine"] = {k: _plain(getattr(engine, k, "<absent>")) for k in engine_keys}
        result["switches"] = {
            "VLLM_NO_USAGE_STATS": bool(envs.VLLM_NO_USAGE_STATS),
            "VLLM_DO_NOT_TRACK": bool(envs.VLLM_DO_NOT_TRACK),
            "VLLM_ALLOW_RUNTIME_LORA_UPDATING": bool(envs.VLLM_ALLOW_RUNTIME_LORA_UPDATING),
            "VLLM_SERVER_DEV_MODE": bool(envs.VLLM_SERVER_DEV_MODE),
            # what vLLM itself would load (e.g. the runtime LoRA resolvers), not what we hope
            "general_plugins_loaded": len(load_plugins_by_group("vllm.general_plugins")),
        }
        if request.get("tool_parsers") is True:
            # FTF-1006-P2: the tool-call parser names this release itself registers
            from vllm.tool_parsers import ToolParserManager

            result["tool_parsers"] = sorted(ToolParserManager.list_registered())
        result["ok"] = True
    except BaseException as exc:  # argparse exits with SystemExit; report the class only
        result["error"] = type(exc).__name__
    sys.stdout.write("\n" + json.dumps(result, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
