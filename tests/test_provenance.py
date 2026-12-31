"""Tests for provenance recording, the graph data model, and the JSON endpoint.

Covers the m1 done criterion: claims grounded on source spans, queryable as a
graph (in Python and via the FastAPI ``/api/graph`` endpoint).
"""

from __future__ import annotations

import json
from pathlib import Path
from textwrap import dedent

import pytest

from provena.core.cascade import CascadeEngine
from provena.core.graph import ClaimDependencyGraph, ClaimStatus
from provena.core.provenance import record_claim, trace_provenance
from provena.core.source import FileSpan, ModelVersion, WebUrl, fingerprint_text


def _write_source(path: Path, body: str) -> None:
    path.write_text(dedent(body).lstrip("\n"), encoding="utf-8")


def _snapshot(graph: ClaimDependencyGraph):
    """Everything a rejected record_claim must leave untouched."""
    return (
        sorted((s.source_id, s.content_hash) for s in graph.sources()),
        [
            (c.id, c.text, c.grounded_on, c.depends_on, c.status)
            for c in graph.claims()
        ],
    )


# --- recording & edges ----------------------------------------------------


def test_record_claim_grounds_on_source(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, """
        def parse_config(path: str) -> dict:
            return {}
    """)
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    claim = record_claim(g, "`parse_config` is a callable.", grounded_on=[span])

    assert claim.status is ClaimStatus.FRESH
    assert g.has_claim(claim.id)
    assert g.has_source(span.source_id)
    grounded = g.grounded_sources(claim.id)
    assert len(grounded) == 1 and grounded[0].source_id == span.source_id
    # reverse index: the source knows which claim grounds on it
    assert g.claims_grounded_on(span.source_id) == [claim.id]


def test_record_claim_accepts_existing_source_id(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    g.add_source(span)
    claim = record_claim(g, "f is defined.", grounded_on=[span.source_id])
    assert g.grounded_sources(claim.id)[0].source_id == span.source_id


def test_record_claim_with_depends_on(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    base = record_claim(g, "base conclusion.", grounded_on=[span])
    derived = record_claim(g, "derived from base.", grounded_on=[span], depends_on=[base.id])

    assert derived.depends_on == (base.id,)
    assert g.direct_dependents(base.id) == [derived.id]


def test_record_claim_rejects_unknown_source_id() -> None:
    g = ClaimDependencyGraph()
    with pytest.raises(KeyError):
        record_claim(g, "bad.", grounded_on=["file:missing.py:1-2"])


def test_record_claim_rejects_unknown_dependency(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    with pytest.raises(KeyError):
        record_claim(g, "dangling.", grounded_on=[span], depends_on=["claim_nonexistent"])


def test_record_claim_rejects_duplicate_id(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    record_claim(g, "first.", grounded_on=[span], claim_id="claim_x")
    with pytest.raises(ValueError):
        record_claim(g, "second.", grounded_on=[span], claim_id="claim_x")


def test_record_claim_rejected_unknown_dependency_is_atomic(tmp_path: Path) -> None:
    """A rejected write must not overwrite the stored source baseline."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    old_span = FileSpan.from_file(src, 1, 2)
    claim = record_claim(g, "f returns 1.", grounded_on=[old_span])

    src.write_text("def f():\n    return 2\n", encoding="utf-8")
    new_span = FileSpan.from_file(src, 1, 2)
    before = _snapshot(g)

    with pytest.raises(KeyError):
        record_claim(
            g,
            "f returns 1.",
            grounded_on=[new_span],
            depends_on=["claim_missing"],
        )

    assert _snapshot(g) == before
    engine = CascadeEngine(g)
    assert engine.is_mutated(old_span.source_id) is True
    assert engine.mutated_sources() == [old_span.source_id]
    assert engine.check_all() == [claim.id]
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_record_claim_rejected_unknown_source_after_new_span_is_atomic(
    tmp_path: Path,
) -> None:
    """An unknown source id rejects before the new span overwrites the baseline."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    old_span = FileSpan.from_file(src, 1, 2)
    claim = record_claim(g, "f returns 1.", grounded_on=[old_span])

    src.write_text("def f():\n    return 2\n", encoding="utf-8")
    new_span = FileSpan.from_file(src, 1, 2)
    before = _snapshot(g)

    with pytest.raises(KeyError):
        record_claim(
            g,
            "f returns 1.",
            grounded_on=[new_span, "file:unknown.py:1-1"],
        )

    assert _snapshot(g) == before
    engine = CascadeEngine(g)
    assert engine.is_mutated(old_span.source_id) is True
    assert engine.check_all() == [claim.id]
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_record_claim_rejected_conflicting_claim_id_is_atomic(tmp_path: Path) -> None:
    """A conflicting explicit claim id rejects before registering new sources."""
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    old_span = FileSpan.from_file(src, 1, 2)
    claim = record_claim(g, "f returns 1.", grounded_on=[old_span], claim_id="claim_x")

    src.write_text("def f():\n    return 2\n", encoding="utf-8")
    new_span = FileSpan.from_file(src, 1, 2)
    before = _snapshot(g)

    with pytest.raises(ValueError):
        record_claim(
            g,
            "a different conclusion.",
            grounded_on=[new_span],
            claim_id="claim_x",
        )

    assert _snapshot(g) == before
    engine = CascadeEngine(g)
    assert engine.is_mutated(old_span.source_id) is True
    assert engine.check_all() == [claim.id]
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_record_claim_stable_id(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    span = FileSpan.from_file(src, 1, 2)
    g1 = ClaimDependencyGraph()
    g2 = ClaimDependencyGraph()
    c1 = record_claim(g1, "same conclusion.", grounded_on=[span])
    c2 = record_claim(g2, "same conclusion.", grounded_on=[span])
    assert c1.id == c2.id  # deterministic -> re-running the agent is stable


def test_record_claim_rederivation_lands_on_existing_node(tmp_path: Path) -> None:
    """Re-emitting the identical conclusion is a no-op, not a crash.

    The documented stability contract (provenance._claim_id): re-deriving the
    same conclusion should land on the same node rather than fragment the
    graph. Previously add_claim raised ValueError on the deterministic id
    collision.
    """
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    first = record_claim(g, "same conclusion.", grounded_on=[span])
    second = record_claim(g, "same conclusion.", grounded_on=[span])
    assert second is first
    assert len(g.claims()) == 1  # no fragmented duplicate


def test_toy_agent_rerun_into_same_graph_is_stable(tmp_path: Path) -> None:
    """Re-running the (deterministic) agent into one graph is idempotent."""
    from provena.demo.agent import ToyAgent

    src = tmp_path / "source.py"
    _write_source(src, """
        def a():
            return 1

        def b():
            return 2
    """)
    agent = ToyAgent(source_path=src)
    g = ClaimDependencyGraph()
    agent.run(graph=g)
    agent.run(graph=g)  # previously raised ValueError: duplicate claim id
    # one claim per function + the module-level summary claim
    assert len(g.claims()) == 3


def test_toy_agent_grounds_async_function_definitions(tmp_path: Path) -> None:
    """``async def`` is a function definition and must get a grounded claim.

    The agent's contract is one claim per top-level function definition, but
    ``ast.AsyncFunctionDef`` is a sibling (not a subclass) of
    ``ast.FunctionDef``, so async definitions were silently ungrounded and
    could never be flagged stale.
    """
    from provena.demo.agent import ToyAgent

    src = tmp_path / "source.py"
    _write_source(src, """
        def sync_fn(a: int) -> int:
            return a

        async def async_fn(b: int) -> int:
            return b
    """)
    g = ToyAgent(source_path=src).run()

    texts = [c.text for c in g.claims()]
    assert any("`sync_fn` is defined" in t for t in texts)
    assert any("`async_fn` is defined" in t for t in texts)
    # one claim per function + the module-level summary claim
    assert len(g.claims()) == 3
    # the async function's span participates in cascade invalidation
    async_claim = next(c for c in g.claims() if "`async_fn` is defined" in c.text)
    engine = CascadeEngine(g)
    src.write_text(
        "def sync_fn(a: int) -> int:\n    return a\n\n"
        "async def async_fn(b: int, c: int) -> int:\n    return b\n",
        encoding="utf-8",
    )
    flagged = engine.check_all()
    assert async_claim.id in flagged
    assert g.get_claim(async_claim.id).status is ClaimStatus.STALE


def test_toy_agent_grounds_decorated_definition_span(tmp_path: Path) -> None:
    """A decorated definition's span starts at the decorator, not at ``def``.

    ``ast`` reports ``node.lineno`` as the ``def`` line, so a span anchored
    there excluded the decorators: editing only the decorator (a route path, a
    cache size) left the claim fresh while its cited span did not cover the
    changed line.
    """
    from provena.demo.agent import ToyAgent

    src = tmp_path / "handlers.py"
    _write_source(src, """
        import functools

        @functools.lru_cache(maxsize=1)
        def resolve(name: str) -> str:
            return name
    """)
    g = ToyAgent(source_path=src).run()
    claim = next(c for c in g.claims() if "`resolve` is defined" in c.text)
    span = g.grounded_sources(claim.id)[0]
    assert span.start_line == 3  # the decorator line
    assert span.summary() == f"{src}:3-5"

    # edit ONLY the decorator argument; the def line is untouched
    _write_source(src, """
        import functools

        @functools.lru_cache(maxsize=None)
        def resolve(name: str) -> str:
            return name
    """)
    flagged = CascadeEngine(g).check_all()
    assert claim.id in flagged
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_toy_agent_grounds_functionless_module(tmp_path: Path) -> None:
    """A source with no function definition still gets one verified claim.

    The module claim was guarded by ``if func_claims:``, so a constants module
    produced a zero-claim/zero-source graph and ``provena check`` printed
    "no stale claims" for a file it never verified.
    """
    from provena.demo.agent import ToyAgent

    src = tmp_path / "constants.py"
    _write_source(src, "LIMIT = 10\nNAME = 'demo'\n")
    g = ToyAgent(source_path=src).run()

    assert len(g.claims()) == 1
    claim = g.claims()[0]
    assert g.grounded_sources(claim.id)[0].summary() == f"{src}:1-2"

    src.write_text("LIMIT = 20\nNAME = 'demo'\n", encoding="utf-8")
    assert CascadeEngine(g).check_all() == [claim.id]
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_toy_agent_grounds_empty_module(tmp_path: Path) -> None:
    """An empty source is grounded on line 1, so new content flags it."""
    from provena.demo.agent import ToyAgent

    src = tmp_path / "empty.py"
    src.write_text("", encoding="utf-8")
    g = ToyAgent(source_path=src).run()

    assert len(g.claims()) == 1
    claim = g.claims()[0]
    src.write_text("X = 1\n", encoding="utf-8")
    assert CascadeEngine(g).check_all() == [claim.id]


def test_whole_file_span_detects_content_appended_past_end_line(tmp_path: Path) -> None:
    """The module span is open-ended; a bounded function span is not."""
    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    whole = FileSpan.from_file(src, 1, 2, whole_file=True)
    bounded = FileSpan.from_file(src, 1, 2)
    recorded_whole = whole.current_hash()

    src.write_text(
        "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    assert whole.current_hash() != recorded_whole
    # The function span only covers lines 1-2; appended content is invisible.
    assert bounded.current_hash() == bounded.content_hash


def test_toy_agent_module_claim_flags_on_appended_content(tmp_path: Path) -> None:
    from provena.demo.agent import ToyAgent

    src = tmp_path / "kb.py"
    _write_source(src, "def alpha():\n    return 1\n")
    g = ToyAgent(source_path=src).run()
    module_claim = next(c for c in g.claims() if "whole file" in c.text)
    alpha_claim = next(c for c in g.claims() if "`alpha` is defined" in c.text)

    src.write_text(
        "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    flagged = CascadeEngine(g).check_all()

    assert module_claim.id in flagged
    assert g.get_claim(module_claim.id).status is ClaimStatus.STALE
    assert g.get_claim(alpha_claim.id).status is ClaimStatus.FRESH


def test_toy_agent_module_claim_flags_when_functionless_source_grows(
    tmp_path: Path,
) -> None:
    from provena.demo.agent import ToyAgent

    src = tmp_path / "constants.py"
    _write_source(src, "LIMIT = 10\nNAME = 'demo'\n")
    g = ToyAgent(source_path=src).run()
    claim = g.claims()[0]

    src.write_text("LIMIT = 10\nNAME = 'demo'\nEXTRA = 1\n", encoding="utf-8")
    assert CascadeEngine(g).check_all() == [claim.id]
    assert g.get_claim(claim.id).status is ClaimStatus.STALE


def test_toy_agent_span_indices_follow_tokenizer_with_unicode_separator(
    tmp_path: Path,
) -> None:
    """A U+2028 inside a string is content, not a line break for AST spans."""
    from provena.demo.agent import ToyAgent

    src = tmp_path / "kb.py"
    baseline = 'x = "a\u2028b"\ndef f():\n    return 1\n'
    src.write_text(baseline, encoding="utf-8")
    g = ToyAgent(source_path=src).run()
    f_claim = next(c for c in g.claims() if "`f` is defined" in c.text)
    span = g.grounded_sources(f_claim.id)[0]
    assert (span.start_line, span.end_line) == (2, 3)

    src.write_text('x = "a\u2028b"\ndef f():\n    return 2\n', encoding="utf-8")
    assert f_claim.id in CascadeEngine(g).check_all()
    assert g.get_claim(f_claim.id).status is ClaimStatus.STALE


# --- trace ----------------------------------------------------------------


def test_trace_provenance(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    base = record_claim(g, "base.", grounded_on=[span])
    derived = record_claim(g, "derived.", grounded_on=[span], depends_on=[base.id])

    tr = trace_provenance(g, derived.id)
    assert tr.claim.id == derived.id
    assert [s.source_id for s in tr.grounded_sources] == [span.source_id]
    assert [d.id for d in tr.depends_on_claims] == [base.id]


def test_trace_unknown_claim_raises() -> None:
    g = ClaimDependencyGraph()
    with pytest.raises(KeyError):
        trace_provenance(g, "claim_nope")


# --- source mutation primitives -------------------------------------------


def test_filespan_detects_edit(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def parse_config(path: str) -> dict:\n    return {}\n")
    span = FileSpan.from_file(src, 1, 1)
    original = span.content_hash
    assert span.current_hash() == original

    # signature refactor: same line, different content
    src.write_text("def parse_config(path: str, opts: dict) -> dict:\n    return {}\n",
                   encoding="utf-8")
    assert span.current_hash() != original


def test_model_and_web_sources_are_stubbed() -> None:
    # Out of scope for v0.1: no live model/web watcher. current_hash never drifts.
    m = ModelVersion(model_id="gpt-7b-2026")
    w = WebUrl(url="https://example.test/doc")
    assert m.current_hash() == m.content_hash == "gpt-7b-2026"
    assert w.current_hash() == w.content_hash


def test_fingerprint_text_ignores_trailing_whitespace() -> None:
    assert fingerprint_text("x = 1   \n") == fingerprint_text("x = 1\n")


def test_fingerprint_text_uses_tokenizer_line_model() -> None:
    # CRLF and CR are line breaks for Python's tokenizer; normalise them.
    assert fingerprint_text("a = 1\r\nb = 2\r\n") == fingerprint_text("a = 1\nb = 2\n")
    assert fingerprint_text("a = 1\rb = 2\r") == fingerprint_text("a = 1\nb = 2\n")
    # Form feed and Unicode separators are line content, not line breaks.
    assert fingerprint_text("# note\x0cX = 1\n") != fingerprint_text("# note\nX = 1\n")
    assert fingerprint_text("a\u2028b\n") != fingerprint_text("a\nb\n")


def test_filespan_detects_crlf_edit(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    src.write_bytes(b"def f():\r\n    return 1\r\n")
    span = FileSpan.from_file(src, 1, 2)
    assert span.current_hash() == span.content_hash

    src.write_bytes(b"def f():\r\n    return 2\r\n")
    assert span.current_hash() != span.content_hash


# --- serialization & JSON endpoint (m1: queryable as a graph) -------------


def test_graph_to_dict_shape(tmp_path: Path) -> None:
    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    g = ClaimDependencyGraph()
    span = FileSpan.from_file(src, 1, 2)
    base = record_claim(g, "base.", grounded_on=[span])
    derived = record_claim(g, "derived.", grounded_on=[span], depends_on=[base.id])

    data = g.to_dict()
    assert len(data["claims"]) == 2
    assert len(data["sources"]) == 1
    # both claims ground on the same span -> two grounded_on edges
    assert {e["claim"] for e in data["edges"]["grounded_on"]} == {base.id, derived.id}
    assert len(data["edges"]["depends_on"]) == 1
    # round-trips through json without losing unicode
    json.loads(g.to_json())


def test_graph_json_endpoint_serves_dag(tmp_path: Path) -> None:
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from provena.ui.server import create_app

    src = tmp_path / "kb.py"
    _write_source(src, "def f():\n    return 1\n")
    app = create_app(src, watch=False)
    client = TestClient(app)

    with client:
        r = client.get("/api/graph")
        assert r.status_code == 200
        data = r.json()
        assert "claims" in data and "sources" in data and "edges" in data
        assert len(data["claims"]) >= 1
        # trace endpoint
        claim_id = data["claims"][0]["id"]
        t = client.get(f"/api/trace/{claim_id}")
        assert t.status_code == 200
        assert t.json()["claim"]["id"] == claim_id
