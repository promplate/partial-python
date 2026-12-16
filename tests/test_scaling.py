"""Count parser work rather than asserting machine-dependent wall-clock timings."""

import pytest
from _assertions import count_work

from partial_python import ALL, Parser
from partial_python._blocks import BlockParser


def measure_work(monkeypatch, source, chunk_size):
    with count_work(monkeypatch) as counts:
        parser = Parser()
        statements = []
        for start in range(0, len(source), chunk_size):
            statements.extend(parser.feed(source[start : start + chunk_size]))
        statements.extend(parser.finish())
    assert "".join(statement.source for statement in statements) == source
    return counts


@pytest.mark.parametrize("chunk_size", [1, 17, 1_000_000])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_growing_suite_scanning_scales_with_source_length(monkeypatch, chunk_size, newline):
    def source(lines):
        return newline.join(["for item in values:", *["    visit(item)"] * lines, "complete()", ""])

    small = source(64)
    large = source(256)
    small_work = measure_work(monkeypatch, small, chunk_size)
    large_work = measure_work(monkeypatch, large, chunk_size)
    # Four times as many bounded logical lines must not entail quadratic rescans,
    # including when the entire source arrives in one transport chunk.
    for operation in ("normalized", "parsed"):
        assert large_work[operation] <= small_work[operation] * 5
    assert large_work["normalized"] < len(large) * 30
    assert large_work["parsed"] < len(large) * 5


def test_trivia_prefix_is_not_reparsed_for_every_expression_character(monkeypatch):
    source = "# retained source comment\n" * 100 + "value = (" + "1 + " * 100 + "1)\n"
    work = measure_work(monkeypatch, source, 1)
    # Retaining original comments must not multiply AST work by the length of
    # the following unfinished logical line. Lexical long-line cost is separate.
    assert work["parsed"] < len(source) * 5


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("stream_blocks", [False, True])
def test_stacked_decorators_do_not_recompile_growing_prefixes(monkeypatch, bulk, stream_blocks):
    parser = BlockParser(stream_blocks=ALL) if stream_blocks else Parser()
    definition = "@decorate\n" * 64 + "def f(): pass\n"
    following = "@other\nclass C: pass\n"
    source = definition + following + "next()\n"
    with count_work(monkeypatch) as work:
        units = []
        for chunk in [source] if bulk else source.splitlines(keepends=True):
            units.extend(parser.feed(chunk))
        units.extend(parser.finish())
    assert [(event.unit if stream_blocks else event).source for event in units] == [definition, following, "next()\n"]
    assert work["parsed"] < 8 * len(source)
