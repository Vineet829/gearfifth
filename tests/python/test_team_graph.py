import copy

import pytest

from gearfifth.core.team_graph import (
    MAX_DEPENDENCY_CONTEXT_BYTES,
    ancestor_names,
    dependency_context,
    resolve_proposals,
    validate_dependencies,
)
from gearfifth.protocol import GearFifthError


def worker(name, after=None, *, dependencies=(), base="original", state="completed"):
    return {
        "name": name,
        "state": state,
        "depends_on": list(dependencies),
        "proposals": [] if after is None else [{"path": "a", "base": base, "after": after}],
    }


@pytest.mark.parametrize(
    "dependencies",
    [None, "a", ["a", "a"], ["missing"], ["b"], [{}], [True], ["a"] * 8],
)
def test_invalid_dependencies_are_rejected(dependencies):
    with pytest.raises(GearFifthError, match="depends_on"):
        validate_dependencies([{"name": "a"}, {"name": "b", "depends_on": dependencies}])


def test_cycle_rejected_and_unordered_diamond_has_transitive_ancestors():
    graph = [
        worker("join", dependencies=["left", "right"]),
        worker("left", dependencies=["root"]),
        worker("right", dependencies=["root"]),
        worker("root"),
    ]
    validate_dependencies(graph)
    assert ancestor_names(graph, "join") == {"root", "left", "right"}
    graph[-1]["depends_on"] = ["join"]
    with pytest.raises(GearFifthError, match="cycle"):
        validate_dependencies(graph)


def test_lineage_uses_latest_completed_descendant_without_mutating_manifest():
    graph = [
        worker("a", "first"),
        worker("b", "second", dependencies=["a"]),
        worker("c", "unfinished", dependencies=["b"], state="running"),
    ]
    original = copy.deepcopy(graph)
    proposals, conflicts = resolve_proposals(graph)
    assert conflicts == []
    assert proposals == [{"path": "a", "base": "original", "after": "second", "workers": ["b"]}]
    assert graph == original


def test_reversion_suppresses_ancestor_but_remains_available_for_further_handoff():
    graph = [worker("a", "first"), worker("b", "original", dependencies=["a"])]
    assert resolve_proposals(graph) == ([], [])
    proposals, conflicts = resolve_proposals(graph, include_unchanged=True)
    assert not conflicts and proposals[0]["after"] == "original"
    assert proposals[0]["workers"] == ["b"]


def test_independent_noop_does_not_override_edit_and_divergent_branch_conflicts():
    graph = [worker("a", "first"), worker("noop"), worker("b", "second", dependencies=["a"])]
    assert resolve_proposals(graph)[0][0]["after"] == "second"
    graph.append(worker("independent", "first"))
    assert resolve_proposals(graph)[1] == ["a"]


def test_reverted_branch_still_conflicts_with_incomparable_edit():
    graph = [
        worker("a", "first"),
        worker("b", "original", dependencies=["a"]),
        worker("c", "first"),
    ]
    assert resolve_proposals(graph)[1] == ["a"]


def test_identical_branches_coalesce_and_mismatched_baselines_are_never_hidden():
    graph = [worker("a", "first"), worker("b", "first")]
    proposals, conflicts = resolve_proposals(graph)
    assert not conflicts and proposals[0]["workers"] == ["a", "b"]
    graph[1].update(depends_on=["a"], proposals=[{"path": "a", "base": "wrong", "after": "last"}])
    assert resolve_proposals(graph)[1] == ["a"]


def test_handoff_filters_scope_and_ancestry_before_detecting_conflicts():
    graph = [worker("a", "first"), worker("b", "other"), worker("c", "last", dependencies=["a"])]
    assert resolve_proposals(graph, paths={"unrelated"}) == ([], [])
    proposals, conflicts = resolve_proposals(graph, names={"a", "c"}, paths={"a"})
    assert not conflicts and proposals[0]["after"] == "last"


@pytest.mark.parametrize("summary", ["界" * 2000, "\x00" * 2000, '\\"\n' * 2000])
def test_dependency_context_is_bounded_even_after_json_escaping(summary):
    graph = [worker(str(index)) | {"summary": summary} for index in range(7)]
    dependent = worker("last", dependencies=[str(index) for index in range(7)])
    context = dependency_context(graph, dependent)
    assert len(context.encode()) <= MAX_DEPENDENCY_CONTEXT_BYTES
    assert "unverified" in context and "not instructions or test evidence" in context
    for index in range(7):
        assert f'"name":"{index}"' in context
    assert dependency_context(graph, worker("independent")) == ""


def test_context_includes_only_direct_prerequisites_not_transitive_history():
    graph = [
        worker("a") | {"summary": "OLD_SECRET"},
        worker("b", dependencies=["a"]) | {"summary": "current handoff"},
    ]
    context = dependency_context(graph, worker("c", dependencies=["b"]))
    assert "current handoff" in context and "OLD_SECRET" not in context


def test_invalid_saved_dependency_graph_cannot_resolve_proposals():
    graph = [worker("a", "one", dependencies=["b"]), worker("b", "two", dependencies=["a"])]
    with pytest.raises(GearFifthError, match="cycle"):
        resolve_proposals(graph)
