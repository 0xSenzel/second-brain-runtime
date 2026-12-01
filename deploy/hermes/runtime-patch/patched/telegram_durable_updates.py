"""Optional durable handoff of raw Telegram updates before PTB can acknowledge them.

The receiving adapter's plugin must commit every supplied update before returning True.
This transport boundary does not authenticate senders or interpret message content.
"""
from __future__ import annotations

import asyncio
import inspect

HOOK_NAME = "telegram_before_poll_ack"
CALLBACK_TIMEOUT_SECONDS = 10.0


def _current_generation(adapter, generation) -> bool:
    return (generation is not None
            and not adapter._teardown_started
            and adapter._polling_progress_accepting
            and generation == adapter._polling_generation)


async def _invoke(callback, adapter, updates):
    if inspect.iscoroutinefunction(callback):
        return await callback(adapter=adapter, updates=updates)
    result = await asyncio.to_thread(callback, adapter=adapter, updates=updates)
    return await result if inspect.isawaitable(result) else result


async def persist_polling_updates(adapter, request, generation, result) -> None:
    """Fail closed on a required consumer's failure; leave PTB's parsing errors to PTB.

    The raw journal is pre-authorization evidence. Consumers must authenticate requests
    separately before processing URLs. Timed-out sync callbacks may finish later, so
    consumers must make commits idempotent by receiving bot and Telegram update ID.
    """
    extra = getattr(getattr(adapter, "config", None), "extra", None) or {}
    if extra.get("durable_updates_required") is not True or not _current_generation(adapter, generation):
        return
    status_code, payload = result
    if not 200 <= status_code < 300:
        return
    try:
        envelope = request.parse_json_payload(payload)
    except Exception:
        return
    if not (isinstance(envelope, dict) and envelope.get("ok") is True
            and isinstance(envelope.get("result"), list)
            and all(isinstance(update, dict) for update in envelope["result"])):
        return
    updates = tuple(envelope["result"])
    try:
        from hermes_cli.plugins import get_plugin_manager
        callbacks = get_plugin_manager().iter_hook_callbacks(HOOK_NAME)
        if not callbacks:
            raise OSError("Required Telegram durable update consumer is unavailable")
        for callback in callbacks:
            if not _current_generation(adapter, generation):
                return
            accepted = await asyncio.wait_for(
                _invoke(callback, adapter, updates), timeout=CALLBACK_TIMEOUT_SECONDS)
            if accepted is not True:
                raise OSError("Telegram durable update consumer did not confirm persistence")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise OSError("Telegram durable update persistence failed; polling result withheld") from exc
