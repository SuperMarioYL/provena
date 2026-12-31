"""``provena`` command-line interface.

Subcommands (mvp_plan §5):

* ``provena graph [--json]`` — print the claim-to-source DAG. **m1 done criterion.**
* ``provena trace <claim_id>`` — show the backward provenance of a claim.
* ``provena check [--fail-on-stale]`` — flag claims whose grounded source
  drifted from git HEAD. Uses the working tree vs. the committed baseline, so
  no database is needed. ``--fail-on-stale`` exits 1 when anything is flagged
  (a CI / pre-commit gate; the default exit code stays 0).
* ``provena demo`` — boot the toy agent + local UI server with a live file
  watcher (the edit -> flag -> graph loop).
* ``provena --version`` — print the package version.

The CLI is a thin orchestration layer over :mod:`provena.core`,
:mod:`provena.demo`, and :mod:`provena.ui`; it owns no graph state itself.
"""

from __future__ import annotations

import json as json_lib
import subprocess
import webbrowser
from pathlib import Path
from typing import Optional

import typer

from . import __version__
from .core.cascade import CascadeEngine
from .core.graph import ClaimDependencyGraph, ClaimStatus
from .core.provenance import trace_provenance
from .demo.agent import SOURCE_FILE, SourceUnavailableError, build_demo_graph

app = typer.Typer(
    name="provena",
    help="Provenance-cascade-correction for agent conclusions.",
    no_args_is_help=True,
    add_completion=False,
    invoke_without_command=True,
)


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        help="Show the provena version and exit.",
    ),
) -> None:
    """Record claim-to-source dependencies; flag stale conclusions on change."""
    if version:
        typer.echo(f"provena {__version__}")
        raise typer.Exit()


def _unusable_source(exc: SourceUnavailableError) -> typer.Exit:
    """Turn an unusable tracked source into a one-line diagnostic + exit 2."""
    typer.secho(str(exc), fg=typer.colors.RED, err=True)
    return typer.Exit(code=2)


def _graph_or_exit(source, *, baseline_text: str | None = None) -> ClaimDependencyGraph:
    """Build the demo graph, or exit 2 with a diagnostic if the source is unusable.

    Single error policy for every command that reads the tracked source, so a
    missing / undecodable / non-Python ``--source`` never leaks a traceback.
    """
    try:
        return build_demo_graph(source, baseline_text=baseline_text)
    except SourceUnavailableError as exc:
        raise _unusable_source(exc)


def _git_head_text(file_path: Path) -> Optional[str]:
    """Return the git-HEAD content of ``file_path`` relative to its repo, or None.

    The committed version is the natural "grounded-at-recording-time" baseline:
    it needs no database and no custom persistence (out_of_scope: in-memory only).
    Returns None outside a git repo, when the file is untracked, or when git
    cannot answer within the timeout. Raises :class:`SourceUnavailableError`
    when the file is tracked but its committed content cannot be decoded as
    UTF-8 text (no usable baseline exists).
    """
    file_path = Path(file_path).resolve()
    try:
        repo_root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=file_path.parent,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError,
            subprocess.TimeoutExpired):
        return None
    try:
        rel = file_path.relative_to(repo_root).as_posix()
    except ValueError:
        return None
    try:
        result = subprocess.run(
            ["git", "show", f"HEAD:{rel}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # Untracked file (no HEAD entry) or a hung git — no baseline.
        return None
    except UnicodeDecodeError as exc:
        raise SourceUnavailableError(
            f"the committed baseline of {file_path} is not UTF-8 text: {exc}"
        ) from exc
    return result.stdout


@app.command()
def graph(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the claim-to-source DAG as JSON (machine-readable).",
    ),
    source: Optional[Path] = typer.Option(
        None,
        "--source",
        help="Source file the toy agent grounds on (default: the bundled demo source.py).",
    ),
) -> None:
    """Print the current claim-to-source dependency graph."""
    g = _graph_or_exit(source)
    if as_json:
        typer.echo(g.to_json(indent=2))
        return
    _print_graph(g)


@app.command()
def trace(
    claim_id: str = typer.Argument(..., help="The claim id to explain."),
    source: Optional[Path] = typer.Option(None, "--source", help="Demo source file."),
) -> None:
    """Show the backward provenance of a claim (its source spans + dependencies).

    Builds the graph from the same git-HEAD baseline as ``provena check`` and
    reconciles drift status before printing, so a claim ``check`` flagged
    reports ``[stale]`` here too. Without a git baseline it falls back to the
    live graph.
    """
    src = source or SOURCE_FILE
    try:
        baseline = _git_head_text(src)
    except SourceUnavailableError as exc:
        raise _unusable_source(exc)
    g = _graph_or_exit(src, baseline_text=baseline)
    if not g.has_claim(claim_id):
        typer.secho(f"unknown claim id: {claim_id}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    CascadeEngine(g).check_all()
    tr = trace_provenance(g, claim_id)
    typer.echo(f"claim  {tr.claim.id}  [{tr.claim.status.value}]")
    typer.echo(f"  text: {tr.claim.text}")
    typer.echo("  grounded_on:")
    for s in tr.grounded_sources:
        typer.echo(f"    - {s.kind:5} {s.summary()}  (hash {s.content_hash[:8]})")
    typer.echo("  depends_on:")
    for d in tr.depends_on_claims:
        typer.echo(f"    - {d.id}  [{d.status.value}]  {d.text}")


@app.command()
def check(
    source: Optional[Path] = typer.Option(None, "--source", help="Demo source file."),
    fail_on_stale: bool = typer.Option(
        False,
        "--fail-on-stale",
        help="Exit with code 1 when any claim is flagged stale (CI / pre-commit gate).",
    ),
) -> None:
    """Flag claims whose grounded source drifted from the committed baseline.

    Builds the graph from the *committed* (git HEAD) version of the source file,
    then re-reads each span from the working tree. Any drift flags the grounded
    claim and propagates to its dependents. Run after editing the file.

    ``--fail-on-stale`` is the gate: exit 1 when claims are flagged, and exit 2
    when there is no baseline to verify against (nothing was checked, so a CI /
    pre-commit run must not read the result as clean).
    """
    src = source or SOURCE_FILE
    try:
        baseline = _git_head_text(src)
    except SourceUnavailableError as exc:
        raise _unusable_source(exc)
    if baseline is None:
        typer.secho(
            "no git baseline available (not a git repo or file is untracked) — "
            "nothing was verified; commit the source first, or run "
            "`provena demo` for live detection.",
            fg=typer.colors.YELLOW,
        )
        if fail_on_stale:
            raise typer.Exit(code=2)
        raise typer.Exit(code=0)

    g = _graph_or_exit(src, baseline_text=baseline)
    engine = CascadeEngine(g)
    flagged = engine.check_all()

    if not flagged:
        typer.secho("no stale claims — every grounded source matches the baseline.", fg=typer.colors.GREEN)
        return
    typer.secho(f"{len(flagged)} claim(s) flagged stale:", fg=typer.colors.RED)
    for cid in flagged:
        claim = g.get_claim(cid)
        typer.echo(f"  - {cid}  {claim.text}")
    typer.secho(
        "re-derive the flagged conclusions (flags only; no auto re-derivation).",
        fg=typer.colors.YELLOW,
    )
    if fail_on_stale:
        raise typer.Exit(code=1)


@app.command()
def demo(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open a browser."),
    no_watch: bool = typer.Option(False, "--no-watch", help="Disable the live file watcher."),
    source: Optional[Path] = typer.Option(None, "--source", help="Demo source file."),
) -> None:
    """Boot the toy agent + local UI server with the live edit -> flag loop."""
    from .ui.server import run_demo

    try:
        run_demo(
            source_path=source or SOURCE_FILE,
            host=host,
            port=port,
            open_browser=not no_browser,
            watch=not no_watch,
        )
    except SourceUnavailableError as exc:
        # Raised while create_app builds the startup graph, before uvicorn runs.
        raise _unusable_source(exc)


def _print_graph(g) -> None:
    """Human-readable summary of the DAG (claims, grounding, status)."""
    if not g.claims():
        typer.echo("(empty graph)")
        return
    typer.echo(f"ClaimDependencyGraph — {len(g.claims())} claim(s), {len(g.sources())} source(s)")
    typer.echo()
    for c in g.claims():
        color = typer.colors.RED if c.status is ClaimStatus.STALE else typer.colors.CYAN
        typer.secho(f"[{c.status.value:4}] {c.id}", fg=color)
        typer.echo(f"        {c.text}")
        for s in g.grounded_sources(c.id):
            typer.echo(f"        grounded_on {s.kind:5} {s.summary()}")
        for dep in c.depends_on:
            typer.echo(f"        depends_on  {dep}")
    typer.echo()
    typer.echo(f"edges: grounded_on={len(g.to_dict()['edges']['grounded_on'])}  "
               f"depends_on={len(g.to_dict()['edges']['depends_on'])}")


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
