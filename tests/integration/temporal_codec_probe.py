"""FTF-0801-P1 live probe (FTF-H027 C10): one real workflow through the Factory's own Temporal
client, so the raw history and the visibility store can be read back and shown to hold
ciphertext only.

Sent on stdin to `python -` inside a Factory container (the chart's API pod, the compact
placement's workflow-worker): it is not part of the image and adds no container. It uses the
product's own `workers.workflow.client.connect` (mutual TLS, the token where configured, the
boundary, the content-free converter and the encrypting codec) and runs, in-process, one workflow
and one activity on a task queue of its own. The workflow input, the activity input and result,
the workflow result and the memo each carry the canary digest `PROBE_CANARY` (a content-free
value can only be ids and digests, so the canary is a sha256 hex). It prints one line:

  probe_ok workflow_id=<id> result=<ok|mismatch>
  probe_refused code=<code>

Then, given `PROBE_DECODE_WITH` (a keyring JSON other than the client's), it re-reads the history
with that keyring and prints `wrong_key=<code>` (a typed refusal, never plaintext).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import timedelta

from packages.security.workflow_payload_policy import PayloadField, PayloadSchema
from temporalio import activity, workflow
from temporalio.client import WorkflowHistory
from temporalio.worker import UnsandboxedWorkflowRunner, Worker
from workers.workflow import codec as cc
from workers.workflow import content_free as cf
from workers.workflow.client import TemporalClientError, connect

_DEFAULT_CANARY = "c0ffee" + "0123456789abcdef" * 3 + "ba5eba11c0de"
PROBE_CANARY = os.environ.get("PROBE_CANARY", _DEFAULT_CANARY)[:64]
SCHEMA = cf.register_schema(
    PayloadSchema("ftf0801p1_codec_probe", {"digest": PayloadField("sha256")})
)


def _value() -> cf.ContentFree:
    return cf.ContentFree(SCHEMA, {"digest": PROBE_CANARY})


@activity.defn(name="sovra_codec_probe_echo")
async def echo(value: cf.ContentFree) -> cf.ContentFree:
    return value


@workflow.defn(name="SovraCodecProbe")
class SovraCodecProbe:
    @workflow.run
    async def run(self, value: cf.ContentFree) -> cf.ContentFree:
        return await workflow.execute_activity(
            echo, value, start_to_close_timeout=timedelta(seconds=30)
        )


async def main() -> int:
    try:
        client = await connect()
    except TemporalClientError as exc:
        print(f"probe_refused code={exc.code}")
        return 2
    queue = f"sovra-codec-probe-{uuid.uuid4()}"
    workflow_id = f"codecprobe-{uuid.uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[SovraCodecProbe],
        activities=[echo],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await client.execute_workflow(
            SovraCodecProbe.run,
            _value(),
            id=workflow_id,
            task_queue=queue,
            memo={"probe": _value()},
            execution_timeout=timedelta(minutes=2),
        )
    print(f"probe_ok workflow_id={workflow_id} result={'ok' if result == _value() else 'mismatch'}")
    other = os.environ.get("PROBE_DECODE_WITH")
    if other:
        history: WorkflowHistory = await client.get_workflow_handle(workflow_id).fetch_history()
        wrong = cc.AesGcmPayloadCodec(cc.parse_keyring(json.loads(other)))
        started = history.events[0].workflow_execution_started_event_attributes.input.payloads
        try:
            await wrong.decode(list(started))
            print("wrong_key=decoded")
        except cc.TemporalCodecError as exc:
            print(f"wrong_key={exc.code}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
