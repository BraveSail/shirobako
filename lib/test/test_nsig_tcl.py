"""Regression for the pinned EJS bundles and upstream IIFE interface."""

import hashlib
import json
import subprocess

import pytest

from parsehub.utils import nsig


@pytest.mark.parametrize(
    ("bundle_index", "digest"),
    [
        (0, "e6fe4b2737342acc9d89fa5f92d396327f70e4eb440502559dd10698db4eeb92"),
        (1, "0d53402acfb7633a0cef0f7721a4c6afcaf535e69b9929b3735cd91d86b4d304"),
    ],
)
def test_loads_tcl_capable_upstream_bundle(bundle_index, digest):
    assert hashlib.sha256(nsig._load_scripts()[bundle_index].encode()).hexdigest() == digest


def test_solves_through_upstream_iife_exports(monkeypatch):
    assert nsig.find_runtime(), "install Bun or Node to exercise the solver"
    # Test the wrapper contract with both actual JS IIFE export shapes, not a
    # mock subprocess. The synthetic player is not sent to YouTube.
    library = 'var lib={lib:{answer:"transformed"}};'
    solver = '''var jsc={default: ({requests})=>({type:"result",responses:[
        {data:{[requests[0].challenges[0]]: globalThis.answer}}
    ]})};'''
    monkeypatch.setattr(nsig, "_load_scripts", lambda: (library, solver))
    assert nsig.solve_n("synthetic player", ["challenge"]) == {"challenge": "transformed"}


def test_real_bundles_initialize_without_external_js_modules(tmp_path):
    runtime = nsig.find_runtime()
    assert runtime, "install Bun or Node to exercise the solver"
    # The real bundles should handle a player with no challenge function by
    # returning a structured error, not failing to import the AST libraries.
    player = "var _yt_player={};(function(g){g.example=function(x){return x;};})(_yt_player);"
    run = subprocess.run(
        [runtime, "-"], input=nsig._build_stdin(player, ["test"]),
        encoding="utf-8", capture_output=True, cwd=tmp_path, timeout=10,
    )
    assert run.returncode == 0, run.stderr[-900:]
    result = json.loads(run.stdout.splitlines()[-1])
    assert result["type"] == "result"
    assert result["responses"][0]["type"] == "error"
