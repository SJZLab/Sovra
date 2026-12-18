"""FTF-0801 -- `python -m workers.workflow <command>`.

check-temporal  open the Factory's Temporal client (workers.workflow.client: mTLS, the
                OpenBao-minted token where configured, the content-free converter) and describe the
                configured namespace. Prints one line, `temporal_ok namespace=<name>`, and exits 0;
                any refusal prints `temporal_refused code=<code>` and exits 2 (an unexpected SDK
                error is `temporal_check_failed`). Nothing else is
                printed (no address, certificate or token).
"""

from __future__ import annotations

import asyncio
import sys

from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.service import RPCError

from workers.workflow.client import TemporalClientError, connect


async def _check() -> int:
    try:
        client = await connect()
        await client.workflow_service.describe_namespace(
            DescribeNamespaceRequest(namespace=client.namespace)
        )
    except TemporalClientError as exc:
        print(f"temporal_refused code={exc.code}")
        return 2
    except RPCError as exc:
        code = (
            "temporal_namespace_missing"
            if exc.status.name == "NOT_FOUND"
            else "temporal_rpc_refused"
        )
        print(f"temporal_refused code={code}")
        return 2
    except Exception:
        # Anything else the SDK raises is still a refusal with a code, never a traceback that
        # could carry an address or a server message (Law 17: never reported as success).
        print("temporal_refused code=temporal_check_failed")
        return 2
    print(f"temporal_ok namespace={client.namespace}")
    return 0


def main(argv: list[str]) -> int:
    if argv != ["check-temporal"]:
        print("usage: python -m workers.workflow check-temporal", file=sys.stderr)
        return 64
    return asyncio.run(_check())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
