"""Clarify cancellation acknowledgement and source-cleanup diagnostic contracts."""

import asyncio

import pytest

from partial_python import ALL, MODULE, NONE, Executor


@pytest.mark.parametrize("blocks", [ALL, MODULE, NONE])
async def test_statement_attempted_is_visible_inside_the_first_call(blocks):
    observed = []
    executor = Executor({"check": lambda: observed.append(executor.statement_attempted)}, stream_blocks=blocks)
    await executor.feed("check()")
    assert not executor.statement_attempted
    await executor.finish()
    assert observed == [True] and executor.statement_attempted


@pytest.mark.parametrize("blocks", [ALL, MODULE, NONE])
async def test_buffered_source_and_compile_errors_do_not_attempt_execution(blocks):
    executor = Executor(stream_blocks=blocks)
    await executor.feed("pending()")
    await executor.aclose()
    assert not executor.statement_attempted

    executor = Executor(stream_blocks=blocks)
    with pytest.raises(SyntaxError):
        await executor.feed("return 1\n")
        await executor.finish()
    assert executor.failed_unit is not None and not executor.statement_attempted


@pytest.mark.parametrize("blocks,source,attempted", [(ALL, "", False), (MODULE, "", False), (NONE, "", True), (MODULE, "# comment\n", True)])
async def test_statement_attempted_tracks_evaluation_even_for_empty_code(blocks, source, attempted):
    executor = Executor(stream_blocks=blocks)
    await executor.feed(source)
    await executor.finish()
    assert executor.statement_attempted is attempted


async def test_abandoned_block_retains_attempt_without_an_event_or_failed_unit():
    effects = []
    executor = Executor({"effects": effects})
    await executor.feed("if effects.append('condition'):\n")
    assert executor.statement_attempted and effects == ["condition"]
    await executor.aclose()
    assert executor.statement_attempted and executor.parser_state.committed == 0
    assert executor.events == () and executor.failed_unit is None


async def test_cancelled_unit_can_fully_return_and_assign_without_success_event():
    entered = asyncio.Event()
    effects = []

    async def work():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        effects.append("body completed")
        return 42

    executor = Executor({"work": work})
    task = asyncio.create_task(executor.feed("result = await work()\nnever = 1\n"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert executor.statement_attempted
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as captured:
            await task
        assert effects == ["body completed"]
        assert executor.namespace["result"] == 42
        assert executor.events == () and executor.statement_attempted
        assert executor.failed_unit.source == "result = await work()\n"
        assert executor.error is captured.value
        assert executor.state == "failed"
        assert [unit.source for unit in executor.queued] == ["never = 1\n"]
        assert "never" not in executor.namespace
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_source_yielding_during_close_is_failed_cleanup_not_more_input():
    closed = []

    async def source():
        try:
            yield "first = 1\nsecond = 2\n"
        except GeneratorExit:
            yield "injected_during_close = True\n"
        finally:
            closed.append(True)

    source_iterator = source()
    executor = Executor()
    stream = executor.stream(source_iterator)
    try:
        await anext(stream)
        with pytest.raises(RuntimeError, match="ignored GeneratorExit") as captured:
            await stream.aclose()
        assert executor.state == "failed"
        assert executor.error is captured.value
        assert executor.failed_unit is None
        assert len(executor.events) == 1
        assert [unit.source for unit in executor.queued] == ["second = 2\n"]
        assert "second" not in executor.namespace
        assert "injected_during_close" not in executor.namespace
        assert closed == []
    finally:
        await stream.aclose()
        # This deliberately invalid fixture is left at its illegal yield. Advance
        # only the fixture to its finalizer; a second aclose is not reliable here.
        if source_iterator.ag_frame is not None:
            with pytest.raises(StopAsyncIteration):
                await anext(source_iterator)
    assert closed == [True]


@pytest.mark.parametrize("mode", ["feed", "stream"])
@pytest.mark.parametrize("exception", [StopIteration, StopAsyncIteration])
async def test_unit_iteration_signals_cannot_be_mistaken_for_source_exhaustion(mode, exception):
    primary = exception("unit failed")
    executor = Executor({"primary": primary})
    code = "raise primary\nnever = 1\n"

    async def source():
        yield code

    expected = StopAsyncIteration if mode == "feed" and exception is StopAsyncIteration else RuntimeError
    with pytest.raises(expected) as captured:
        if mode == "feed":
            await executor.feed(code)
        else:
            await anext(executor.stream(source()))
    assert executor.state == "failed" and executor.events == ()
    assert executor.failed_unit.source == "raise primary\n"
    assert [unit.source for unit in executor.queued] == ["never = 1\n"]
    assert "never" not in executor.namespace
    if exception is StopAsyncIteration:
        assert executor.error is primary
        assert (captured.value is primary) if mode == "feed" else (captured.value.__cause__ is primary)
    else:
        assert executor.error is captured.value and captured.value.__cause__ is primary


async def test_native_aclose_may_consume_generator_exit_but_diagnostics_record_failure():
    primary = GeneratorExit("source cleanup failed")

    class Source:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return "first = 1\nnever = 2\n"

        async def aclose(self):
            raise primary

    executor = Executor()
    stream = executor.stream(Source())
    await anext(stream)
    # Python's async-generator close protocol consumes GeneratorExit, including
    # one raised by a source closer. The recorded terminal state still matters.
    assert await stream.aclose() is None
    assert executor.state == "failed" and executor.error is primary
    assert executor.failed_unit is None and len(executor.events) == 1
    assert [unit.source for unit in executor.queued] == ["never = 2\n"]
