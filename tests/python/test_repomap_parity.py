"""Fixed expectations for the source scanner and the ranked repository map."""

import math

import pytest

from gearfifth.repomap import first_test_line, pagerank, rank, render, same_word, stem, stems, words
from gearfifth.repomap_scan import (
    MAX_SIGNATURE_CHARS,
    definitions,
    documentation,
    enclosing,
    identifiers,
    supported,
)


@pytest.mark.parametrize(
    "path,text,expected",
    [
        (
            "src/a.rs",
            "pub struct Agent {\n}\nimpl Agent {\n    #[inline]\n    pub(crate) async fn run(&self) {}\n    fn helper() {}\n}\npub enum Mode { A }\npub trait Tool {}\nconst LIMIT: usize = 3;\npub static mut COUNTER: u32 = 0;\ntype Result<T> = std::result::Result<T, E>;\nmod tests {}\nmacro_rules! check { () => {} }\n// fn commented() {}\nlet x = foo(1);\n",
            [
                ("Agent", 1),
                ("run", 5),
                ("helper", 6),
                ("Mode", 8),
                ("Tool", 9),
                ("LIMIT", 10),
                ("COUNTER", 11),
                ("Result", 12),
                ("tests", 13),
                ("check", 14),
            ],
        ),
        (
            "app/store.py",
            "class Store:\n    async def load(self):\n        pass\n# def old():\ndef main():\n",
            [("Store", 1), ("load", 2), ("main", 5)],
        ),
        (
            "lib/billing.rb",
            "module Billing\n  class Invoice\n    def self.build\n    def paid?\n",
            [("Billing", 1), ("Invoice", 2), ("build", 3), ("paid?", 4)],
        ),
        (
            "src/server.ts",
            "export default async function main() {\nexport class Server {\n  async listen(port: number): Promise<void> {\n    if (port) {\n    for (const x of xs) {\n  }\n}\nexport interface Options {}\nexport type Id = string;\nexport const handler = async (req: Request) => {\nconst plain = 3;\n// function commented() {\n",
            [("main", 1), ("Server", 2), ("listen", 3), ("Options", 8), ("Id", 9), ("handler", 10)],
        ),
        (
            "src/transforms/vFor.ts",
            "import {\n  type VNodeCall,\n  type Node as Base,\n  type Last\n} from './ast'\nexport type { Id } from './ids'\nexport const transformFor = createTransform(\n  'for',\n  (node) => {\n    const local = {\n  }\n)\ntype Pair<T> = [T, T]\nexport const handler = async (req: Request) => {\nconst plain = 3;\nconst options = {\n",
            [("transformFor", 7), ("Pair", 13), ("handler", 14), ("options", 16)],
        ),
        (
            "main.go",
            "func (s *Server) Start() error {\ntype Server struct {\nfunc main() {\n",
            [("Start", 1), ("Server", 2), ("main", 3)],
        ),
        (
            "src/Parser.java",
            "public final class Parser {\n    public static List<Node> parse(String s) {\n    return x;\n",
            [("Parser", 1), ("parse", 2)],
        ),
        (
            "User.kt",
            "data class User(val id: Int)\nsuspend fun fetch(id: Int): User {\nfun String.slug(): String =\n",
            [("User", 1), ("fetch", 2), ("slug", 3)],
        ),
        (
            "Cache.cs",
            "namespace App.Core {\n  public sealed class Cache {\n    public async Task<int> Get(string key) {\n",
            [("App.Core", 1), ("Cache", 2), ("Get", 3)],
        ),
        (
            "Router.php",
            "final class Router {\n    public static function dispatch($r) {\n",
            [("Router", 1), ("dispatch", 2)],
        ),
        (
            "Point.swift",
            "public struct Point {\n    mutating func move(by d: Int) {\n",
            [("Point", 1), ("move", 2)],
        ),
        (
            "tree.c",
            "struct node {\nstatic int count_nodes(struct node *n) {\nint helper(int a);\n#define MAX 10\nvoid Widget::draw() const {\n  if (x) {\n",
            [("node", 1), ("count_nodes", 2), ("MAX", 4), ("draw", 5)],
        ),
    ],
)
def test_original_language_cases(path, text, expected):
    assert [(item.name, item.line) for item in definitions(path, text)] == expected


def test_documentation_decorators_and_multiline_docstrings():
    rust = "/// Hides the API key in an error message.\n/// Also a cut one.\n#[inline]\npub fn redact_error() {}\n\nlet x = 1;\nfn undocumented() {}\n"
    assert documentation("x.rs", rust, definitions("x.rs", rust)) == [
        "Hides the API key in an error message. Also a cut one.",
        "",
    ]
    python = "@cached\ndef load(path):\n    \"\"\"Read the store from disk.\n\n    Slow.\"\"\"\n# stray\n\nclass Store:\n    '''One line.'''\n"
    assert documentation("s.py", python, definitions("s.py", python)) == [
        "Read the store from disk.  Slow.",
        "One line.",
    ]


def test_enclosing_returns_correct_depth_and_handles_blank_lines():
    rust = "impl Agent {\n    fn first() {\n        a();\n    }\n\n    async fn compact_inner(&mut self) {\n        let keep = x;\n\n        if keep {\n            decide();\n        }\n    }\n}\nfn top() {}\n"
    assert enclosing("a.rs", rust, 1) is None
    assert enclosing("a.rs", rust, 3).name == "first"
    for line in (6, 8, 10):
        assert enclosing("a.rs", rust, line).name == "compact_inner"
    assert enclosing("a.rs", rust, 14).name == "top"
    assert enclosing("a.rs", rust, 99) is None
    python = "class Store:\n    def load(self):\n        return 1\n\n    x = 2\n"
    assert enclosing("s.py", python, 3).name == "load"
    assert enclosing("s.py", python, 5).name == "Store"


def test_scanner_signature_and_identifier_bounds():
    signature = definitions("x.rs", "pub fn f(" + "a: u8, " * 40 + ") {")[0].signature
    assert len(signature) == MAX_SIGNATURE_CHARS + 1 and signature.endswith("…")
    assert list(identifiers("let x_1 = 2abc + $el.é_val(3);")) == ["let", "x_1", "$el", "_val"]
    assert all(supported(path) for path in ("x.mts", "X.CTS", "x.scala", "x.php", "x.cxx", "x.hxx"))
    assert not supported("README.md") and not supported("Makefile")


def project():
    return [
        (
            "src/core.rs",
            "pub struct Engine {}\nimpl Engine {\n    pub fn start_engine(&self) {}\n}\npub fn shared_config() {}\n",
        ),
        (
            "src/cli.rs",
            "use crate::core::Engine;\nfn main() {\n    let e = Engine {};\n    e.start_engine();\n    shared_config();\n    format_output();\n}\n",
        ),
        (
            "src/server.rs",
            "fn serve() {\n    let e = Engine {};\n    e.start_engine();\n    shared_config();\n}\n",
        ),
        ("src/util.rs", "pub fn format_output() {}\n"),
        ("src/lonely.rs", "pub fn unused_thing() {}\n"),
    ]


def names(files, focus=()):
    return [item.name for _, item in rank(files, focus)]


def test_reference_graph_focus_and_input_order():
    files = project()
    order = names(files)
    assert order.index("start_engine") < order.index("format_output") < order.index("unused_thing")
    assert order.index("shared_config") < order.index("format_output")
    assert names(files, ["format_output"])[0] == "format_output"
    assert names(files, ["where is unused_thing called?"])[0] == "unused_thing"
    assert names(files, ["where is the shared configuration set?"])[0] == "shared_config"
    assert render(files, ["src/cli.rs"], 60) == render(list(reversed(files)), ["src/cli.rs"], 60)
    previous = 0
    for budget in [0, 5, 10, 20, 40, 80, 1000]:
        text = render(files, [], budget)
        assert previous <= len(text.encode()) <= budget * 4
        previous = len(text.encode())


def test_focus_matches_docs_signatures_paths_and_rare_names():
    files = [
        (
            "src/redact.rs",
            "/// Hides the API key in an error message.\npub fn scrub_text() {}\npub fn other_helper() {}\n",
        ),
        (
            "src/policy/lib.rs",
            "pub fn evaluate(action: &Action) -> Decision {}\npub fn unrelated_step() {}\n",
        ),
        ("src/misc.rs", "pub fn format_bytes() {}\n"),
    ]
    assert names(files, ["how is the api key hidden"])[0] == "scrub_text"
    assert names(files, ["which decision is made"])[0] == "evaluate"
    order = names(files, ["policy"])
    assert order.index("unrelated_step") < order.index("format_bytes")
    common = [
        ("a.rs", "pub fn new() {}\npub fn rare_signal() {}\n"),
        ("b.rs", "pub fn new() {}\nfn f() { new(); new(); rare_signal(); }\n"),
        ("c.rs", "pub fn new() {}\nfn g() { new(); new(); }\n"),
        ("d.rs", "pub fn new() {}\nfn h() { new(); new(); }\n"),
    ]
    text = render(common, ["b.rs"], 1000)
    assert text.startswith("b.rs:\n")
    assert text.index("a.rs:") < text.index("c.rs:") and text.index("a.rs:") < text.index("d.rs:")


def test_inline_tests_and_focused_test_outline():
    files = [
        (
            "src/lib.rs",
            "pub fn api_entry() {}\n#[cfg(test)]\nmod tests {\n    fn helper_check() { api_entry(); }\n}\n",
        ),
        ("src/other.rs", "pub fn other_thing() { api_entry(); }\n"),
        ("tests/it.rs", "fn integration_case() { api_entry(); other_thing(); }\n"),
    ]
    assert names(files, ["src/other.rs"]) == [
        "other_thing",
        "api_entry",
        "tests",
        "helper_check",
        "integration_case",
    ]
    assert names(files)[:2] == ["api_entry", "other_thing"]
    assert first_test_line("src/lib.rs", "#[cfg(test)]\nmod tests;\npub fn api() {}\n") == math.inf
    assert (
        first_test_line("src/lib.rs", "#[cfg(test)]\nuse std::fs;\npub fn api() {}\n") == math.inf
    )
    assert (
        first_test_line(
            "src/lib.rs",
            "pub fn api() {}\n#[cfg(test)]\n#[allow(unused)]\n\npub(crate) mod tests {\n}\n",
        )
        == 2
    )
    for focus in ("tests/it.rs", "tests/"):
        assert render(files, [focus], 60).startswith("tests/it.rs:")


def test_word_splitting_stems_and_pagerank_mass():
    for value, expected in [
        ("start_engine", ["start", "engine"]),
        ("ToolCall", ["tool", "call"]),
        ("HTTPServer", ["http", "server"]),
        ("parse2json", ["parse", "2", "json"]),
    ]:
        assert words(value) == expected
    for first, second in [
        ("compaction", "compact"),
        ("keeps", "keeping"),
        ("classes", "class"),
        ("files", "file"),
        ("compacted", "compact"),
    ]:
        assert same_word(stem(first), stem(second))
    assert not same_word(stem("new"), stem("newest"))
    ranks = pagerank(3, [(1, 0, "x", 2), (2, 0, "x", 1)], [0, 2, 1], [1 / 3] * 3)
    assert abs(sum(ranks) - 1) < 1e-12 and ranks[0] > ranks[1]


@pytest.mark.parametrize(
    "text,expected_words,expected_stems",
    [
        ("", [], set()),
        ("_$__", [], set()),
        ("2abc foo123bar", ["2", "abc", " ", "foo", "123", "bar"], {"123", "bar", "foo"}),
        ("XMLHTTPResponse", ["xmlhttp", "response"], {"xmlhttp", "response"}),
        ("xABfoo", ["x", "a", "bfoo"], {"bfoo"}),
        ("foo\ud800bar", ["foo", "\ud800", "bar"], {"foo", "bar"}),
        ("résuméHTTP2δ", ["résumé", "http", "2", "δ"], {"http", "sum"}),
        ("foo...bar", ["foo", "...", "bar"], {"foo", "bar"}),
    ],
)
def test_lexical_boundaries_match_original_behavior(text, expected_words, expected_stems):
    assert words(text) == expected_words
    assert stems(text) == expected_stems


@pytest.mark.parametrize("name", ["long_identifier_" * 5000, "longIdentifier" * 5000])
def test_word_splitting_can_cancel_inside_an_unusually_large_identifier(name):
    calls = 0

    class Interrupted(Exception):
        pass

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise Interrupted

    with pytest.raises(Interrupted):
        words(name, check_cancel=checkpoint)


def test_frozen_rust_reference_corpus():
    """216 fixed render outputs that the ranked map must keep producing exactly."""
    import json
    from pathlib import Path

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "repomap_reference.json").read_text()
    )
    assert len(fixture["cases"]) == 216
    for index, case in enumerate(fixture["cases"]):
        for checkpoint in (None, lambda: None):
            actual = render(
                fixture["projects"][case["project"]],
                case["focus"],
                case["max_tokens"],
                check_cancel=checkpoint,
            )
            assert actual == case["output"], f"Reference mismatch in case {index}"
