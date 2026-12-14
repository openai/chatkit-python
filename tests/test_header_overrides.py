import asyncio
from contextlib import aclosing
from datetime import datetime
from typing import AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic_core import PydanticSerializationError

from chatkit.server import (
    StreamingResult,
    agents_sdk_user_agent_override,
    chat_completions_headers_override,
    responses_headers_override,
)
from chatkit.types import (
    AssistantMessageItem,
    ClientEffectEvent,
    InferenceOptions,
    ProgressUpdateEvent,
    ThreadCreateParams,
    ThreadItemDoneEvent,
    ThreadsCreateReq,
    ThreadStreamEvent,
    UserMessageInput,
    UserMessageTextContent,
)
from tests.test_chatkit_server import DEFAULT_CONTEXT, decode_event, make_server


@pytest.fixture(params=[None, {"User-Agent": "caller", "X-Request": "existing"}])
def original_headers(request):
    headers = request.param
    chat_token = chat_completions_headers_override.set(headers)
    responses_token = responses_headers_override.set(headers)
    try:
        yield headers
    finally:
        chat_completions_headers_override.reset(chat_token)
        responses_headers_override.reset(responses_token)


def test_restores_headers_after_normal_exit(original_headers):
    with agents_sdk_user_agent_override():
        headers = chat_completions_headers_override.get()
        assert headers is not None
        assert "ChatKit/Python" in headers["User-Agent"]
        assert responses_headers_override.get() == headers

    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers


def test_responses_headers_are_restored_if_chat_reset_fails(
    monkeypatch, original_headers
):
    chat = Mock()
    chat.reset.side_effect = ValueError("token from another context")
    monkeypatch.setattr("chatkit.server.chat_completions_headers_override", chat)
    with agents_sdk_user_agent_override():
        assert responses_headers_override.get() is not original_headers
    chat.reset.assert_called_once_with(chat.set.return_value)
    assert responses_headers_override.get() is original_headers


async def test_closing_server_stream_in_another_task_preserves_caller_headers(
    original_headers,
):
    finalizer_headers = []

    async def responder(*args) -> AsyncIterator[ThreadStreamEvent]:
        try:
            for text in ("first", "second", "unread"):
                headers = chat_completions_headers_override.get()
                assert headers and "ChatKit/Python" in headers["User-Agent"]
                assert responses_headers_override.get() == headers
                yield ProgressUpdateEvent(text=text)
        finally:
            finalizer_headers.append((
                chat_completions_headers_override.get(),
                responses_headers_override.get(),
            ))

    request = ThreadsCreateReq(
        params=ThreadCreateParams(
            input=UserMessageInput(
                content=[UserMessageTextContent(text="Hello")],
                attachments=[],
                inference_options=InferenceOptions(),
            )
        )
    )
    with make_server(responder) as server:
        result = await server.process(request.model_dump_json(), DEFAULT_CONTEXT)
        assert isinstance(result, StreamingResult)
        events = result.__aiter__()
        try:
            async for raw in events:
                event = decode_event(raw)
                if isinstance(event, ProgressUpdateEvent):
                    assert event.text == "first"
                    break
            else:
                pytest.fail("the responder did not yield its first progress event")
            assert chat_completions_headers_override.get() is original_headers
            assert responses_headers_override.get() is original_headers

            async def consume_and_close():
                chat = {"User-Agent": "second-task-chat"}
                responses = {"User-Agent": "second-task-responses"}
                chat_completions_headers_override.set(chat)
                responses_headers_override.set(responses)
                event = decode_event(await anext(events))
                assert isinstance(event, ProgressUpdateEvent) and event.text == "second"
                await events.aclose()
                assert len(finalizer_headers) == 1
                closed_chat, closed_responses = finalizer_headers[0]
                assert closed_chat and "ChatKit/Python" in closed_chat["User-Agent"]
                assert closed_responses == closed_chat
                assert chat_completions_headers_override.get() is chat
                assert responses_headers_override.get() is responses

            await asyncio.create_task(consume_and_close())
            assert chat_completions_headers_override.get() is original_headers
            assert responses_headers_override.get() is original_headers
        finally:
            await events.aclose()


@pytest.mark.parametrize(
    "error_type", [ValueError, asyncio.CancelledError, GeneratorExit]
)
def test_restores_headers_after_exception(original_headers, error_type):
    error = error_type("interrupted")

    with pytest.raises(error_type) as caught:
        with agents_sdk_user_agent_override():
            raise error

    assert caught.value is error
    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers


def test_nested_failure_restores_outer_overrides(original_headers):
    with agents_sdk_user_agent_override():
        outer_chat = chat_completions_headers_override.get()
        outer_responses = responses_headers_override.get()
        with pytest.raises(ValueError, match="inner failure"):
            with agents_sdk_user_agent_override():
                raise ValueError("inner failure")
        assert chat_completions_headers_override.get() is outer_chat
        assert responses_headers_override.get() is outer_responses

    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers


async def test_task_cancellation_restores_headers_before_outer_cleanup():
    entered = asyncio.Event()
    restored = []
    parent_chat = chat_completions_headers_override.get()
    parent_responses = responses_headers_override.get()

    async def worker():
        chat_headers = {"User-Agent": "worker-chat"}
        response_headers = {"User-Agent": "worker-responses"}
        chat_token = chat_completions_headers_override.set(chat_headers)
        response_token = responses_headers_override.set(response_headers)
        try:
            try:
                with agents_sdk_user_agent_override():
                    entered.set()
                    await asyncio.Event().wait()
            finally:
                restored.append(
                    chat_completions_headers_override.get() is chat_headers
                    and responses_headers_override.get() is response_headers
                )
        finally:
            chat_completions_headers_override.reset(chat_token)
            responses_headers_override.reset(response_token)

    task = asyncio.create_task(worker())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert restored == [True]
    assert chat_completions_headers_override.get() is parent_chat
    assert responses_headers_override.get() is parent_responses


async def test_closing_generator_in_same_context_restores_headers(original_headers):
    async def stream():
        with agents_sdk_user_agent_override():
            yield "event"

    async with aclosing(stream()) as events:
        assert await anext(events) == "event"
        assert chat_completions_headers_override.get() is not original_headers
        assert responses_headers_override.get() is not original_headers

    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers


async def test_manually_holding_override_across_yield_requires_same_context_cleanup(
    original_headers,
):
    # The caller sets its own headers before consuming and owns these tokens.
    caller_chat = {"User-Agent": "caller-chat"}
    caller_responses = {"User-Agent": "caller-responses"}
    chat_token = chat_completions_headers_override.set(caller_chat)
    responses_token = responses_headers_override.set(caller_responses)

    async def stream():
        with agents_sdk_user_agent_override():
            yield "event"

    events = stream()
    try:
        assert await anext(events) == "event"
        overridden_chat = chat_completions_headers_override.get()
        overridden_responses = responses_headers_override.get()
        assert overridden_chat is not original_headers
        assert overridden_responses is not original_headers
        assert overridden_chat is not caller_chat
        assert overridden_responses is not caller_responses

        await asyncio.create_task(events.aclose())
        assert chat_completions_headers_override.get() is overridden_chat
        assert responses_headers_override.get() is overridden_responses

        # The generator is already closed, so closing it here cannot reset its tokens.
        await events.aclose()
        assert chat_completions_headers_override.get() is overridden_chat
        assert responses_headers_override.get() is overridden_responses
    finally:
        await events.aclose()
        chat_completions_headers_override.reset(chat_token)
        responses_headers_override.reset(responses_token)

    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers


@pytest.mark.parametrize("failure", ["store", "serialize"])
async def test_stream_failure_closes_responder_without_cancellation(
    failure, original_headers, monkeypatch
):
    closed = []

    async def responder(thread, *args) -> AsyncIterator[ThreadStreamEvent]:
        try:
            yield ProgressUpdateEvent(text="ready")
            if failure == "store":
                yield ThreadItemDoneEvent(
                    item=AssistantMessageItem(
                        id="reply",
                        thread_id=thread.id,
                        created_at=datetime.now(),
                        content=[],
                    )
                )
            else:
                yield ClientEffectEvent(name="test", data={"x": object()})
        finally:
            await asyncio.sleep(0)
            closed.append((
                chat_completions_headers_override.get(),
                responses_headers_override.get(),
            ))

    request = ThreadsCreateReq(
        params=ThreadCreateParams(
            input=UserMessageInput(
                content=[UserMessageTextContent(text="Hello")],
                attachments=[],
                inference_options=InferenceOptions(),
            )
        )
    )
    with make_server(responder) as server:
        cancelled = AsyncMock(wraps=server.handle_stream_cancelled)
        monkeypatch.setattr(server, "handle_stream_cancelled", cancelled)
        result = await server.process(request.model_dump_json(), DEFAULT_CONTEXT)
        assert isinstance(result, StreamingResult)
        events = result.json_events
        created = decode_event(await anext(events))
        assert created.type == "thread.created"
        async for raw in events:
            if decode_event(raw).type == "progress_update":
                break
        else:
            pytest.fail("missing progress event")

        async def finish():
            chat = {"User-Agent": "second-chat"}
            responses = {"User-Agent": "second-responses"}
            chat_completions_headers_override.set(chat)
            responses_headers_override.set(responses)
            if failure == "store":
                monkeypatch.setattr(
                    server.store,
                    "add_thread_item",
                    AsyncMock(side_effect=RuntimeError("store")),
                )
                assert decode_event(await anext(events)).type == "error"
                with pytest.raises(StopAsyncIteration):
                    await anext(events)
            else:
                with pytest.raises(PydanticSerializationError):
                    await anext(events)

            assert len(closed) == 1
            first, second = closed[0]
            assert first and "ChatKit/Python" in first["User-Agent"]
            assert second == first
            assert chat_completions_headers_override.get() is chat
            assert responses_headers_override.get() is responses

        await asyncio.create_task(finish())
        cancelled.assert_not_awaited()
        items = await server.store.load_thread_items(
            created.thread.id, None, 10, "asc", DEFAULT_CONTEXT
        )
        assert [item.type for item in items.data] == ["user_message"]
        assert chat_completions_headers_override.get() is original_headers
        assert responses_headers_override.get() is original_headers


async def test_respond_failure_restores_headers_after_streaming(original_headers):
    async def responder(*args) -> AsyncIterator[ThreadStreamEvent]:
        yield ProgressUpdateEvent(text="Starting")
        raise ValueError("respond failed")

    with make_server(responder) as server:
        events = await server.process_streaming(
            ThreadsCreateReq(
                params=ThreadCreateParams(
                    input=UserMessageInput(
                        content=[UserMessageTextContent(text="Hello")],
                        attachments=[],
                        inference_options=InferenceOptions(),
                    )
                )
            )
        )

    assert any(event.type == "error" for event in events)
    assert chat_completions_headers_override.get() is original_headers
    assert responses_headers_override.get() is original_headers
