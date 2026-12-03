"""The first start: choosing a model when ``gearfifth`` starts in a terminal with none set.

It asks two plain questions at most on standard output and reads each answer as a
line from standard input, before any full-screen session opens: which server when
several answer, and which model unless one can be taken without asking. Each
question suggests an answer found on this computer, which Enter accepts. When it
finds nothing it hands over to ``gearfifth connect``'s steps. The work behind the
questions (finding servers, listing models, saving the choice) lives in
``gearfifth.model_setup``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .model_setup import (
    Installed,
    ModelInfo,
    Question,
    SavedChoice,
    Server,
    automatic_model,
    chat_only_note,
    empty_server_hint,
    find_installed,
    find_local_servers,
    hosted_services,
    list_models,
    model_question,
    role_words,
    roles_on_another_server,
    save_choice,
    server_from_value,
    server_label,
    server_question,
)
from .presentation import sanitize
from .protocol import GearFifthError
from .providers.presets import PRESETS

if TYPE_CHECKING:
    from .connect_command import Connected

# Reads one answer after showing the prompt; None means the input ended (Ctrl-D).
Ask = Callable[[str], Awaitable[str | None]]
Say = Callable[[str], None]
# Models listed per server; a longer list ends with how many more there are.
SHOWN_MODELS = 20
# What a first start says when it finds no model server and no key, and has no
# steps of connect to offer instead.
NOTHING_FOUND = (
    "Gear Fifth needs a model, and none is set up yet. Either:",
    "  start a model server here, for example: ollama serve",
    "  or connect a provider, such as a hosted service: gearfifth connect",
    "Then run gearfifth again.",
)
STOPPED = "Stopped; nothing was saved."
CHANGE = "Change it with gearfifth connect, or /model for one session."


def nothing_found(installed: list[Installed]) -> list[str]:
    """``NOTHING_FOUND``, naming the start line of each runtime installed here."""
    starts = [f"  start {item.label}, installed here: {item.start}" for item in installed]
    return [NOTHING_FOUND[0], *(starts or NOTHING_FOUND[1:2]), *NOTHING_FOUND[2:]]


def _plain(text: str) -> str:
    return sanitize(text, exact=True).replace("\n", " ")


def _pick(answer: str, options: list[tuple[str, str]]) -> str | None:
    """The option a typed number names, if it names one.

    Only decimal digits make a number; others that str.isdigit accepts, such as a
    superscript two, are text.
    """
    if answer.isdecimal() and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1][0]
    return None


def _server_answer(
    answer: str, question: Question, environ: Mapping[str, str], say: Say
) -> Server | None:
    """The server an answer to ``question`` names: a number, a server's name or an
    address, and Enter for the suggestion. None after saying why not, if it can."""
    answer = answer.strip()
    value = _pick(answer, question.options) if answer else question.default
    if value is None and answer.lower() in PRESETS:
        value = answer.lower()
    elif value is None and "://" in answer:
        value = answer
    if value is None:
        if answer:
            say(f'"{_plain(answer)}" is not one of the choices.')
        return None
    try:
        return server_from_value(value, environ)
    except GearFifthError as error:
        say(error.message)
        return None


async def _list_models(server, say, environ, transport, home=None) -> list[ModelInfo]:
    """The server's models; says why there are none when the server told why."""
    try:
        models = await list_models(server, environ, transport=transport, home=home)
    except GearFifthError as error:
        if error.code == "model_loading":
            say(_plain(error.message))
        else:
            say(f"Could not list the models: {_plain(error.message)}")
        return []
    if not models and empty_server_hint(server.preset):
        say(_plain(empty_server_hint(server.preset)))
    return models


async def _choose_model(
    server: Server,
    ask: Ask,
    say: Say,
    environ: Mapping[str, str],
    transport: httpx.AsyncBaseTransport | None,
    *,
    models: list[ModelInfo] | None = None,
    home: Path | None = None,
) -> ModelInfo | None:
    """Ask for one of the server's models.

    The first start passes the ``models`` it listed already, and the question leaves
    out its note; when the answer is asked again, the server is asked for its
    models again and the full question is shown.
    """
    brief = models is not None
    while True:
        if models is None:
            say("")
            say(f"Asking {_plain(server.label)} for its models…")
            models = await _list_models(server, say, environ, transport, home)
        listed, models = models, None
        question = model_question(listed)
        shown = question.options[:SHOWN_MODELS]
        say(question.text)
        if listed and not brief:
            say(question.note)
        brief = False
        if listed:
            for number, (_, label) in enumerate(shown, 1):
                say(f"  {number}. {_plain(label)}")
            if len(question.options) > len(shown):
                say(f"  … and {len(question.options) - len(shown)} more; type a name to use one.")
            values = [value for value, _ in shown]
            suggested = (
                str(values.index(question.default) + 1)
                if question.default in values
                else question.default
            )
            answer = await ask(f"Model [{_plain(suggested)}]: ")
        else:
            say("Type the model's name as the server knows it, or press Enter to ask again.")
            answer = await ask("Model [ask again]: ")
        if answer is None:
            return None
        answer = answer.strip()
        if (
            shown
            and answer.isnumeric()
            and _pick(answer, shown) is None
            and answer not in {value for value, _ in question.options}
        ):
            say(
                f'"{answer}" is not one of the choices; type a number from 1 to {len(shown)}, '
                "or a model name."
            )
            continue
        pick = (_pick(answer, shown) or answer) if answer else question.default
        if not pick:
            continue
        if any(ord(char) < 32 or ord(char) == 127 for char in pick) or len(pick) > 256:
            say("A model name is one line of up to 256 characters.")
            continue
        return next((model for model in listed if model.id == pick), ModelInfo(pick))


async def _remove_roles(roles: list[str], ask: Ask, say: Say) -> bool | None:
    """Whether to remove roles left on the earlier server; Enter removes them."""
    words, verb, pronoun = role_words(roles)
    subject = "it" if len(roles) == 1 else "they"
    say("")
    say(f"Your {words} {verb} set for your earlier server, so {subject} would not use this model.")
    while True:
        answer = await ask(f"Remove {pronoun}? [Y/n]: ")
        if answer is None:
            return None
        answer = answer.strip().lower()
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        say("Answer y or n.")


async def _save(home, server, model, ask, say, environ) -> SavedChoice | None:
    """Save the choice; model roles left on the earlier server are removed when the
    user agrees. None when the input ended at that question."""
    roles, removable = roles_on_another_server(home, server, model)
    remove = False
    if roles and removable:
        remove = await _remove_roles(roles, ask, say)
        if remove is None:
            return None
    return save_choice(home, server, model, environ, remove_roles=remove)


async def first_start(
    home: Path,
    ask: Ask,
    say: Say,
    *,
    environ: Mapping[str, str] | None = None,
    candidates: list[tuple[str, str]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    connect: Callable[[], Awaitable[Connected | None]] | None = None,
    search_path: str | None = None,
) -> SavedChoice | Connected | None:
    """Choose a model when ``gearfifth`` starts in a terminal with none set.

    It asks only what it cannot decide: which server when several answer, and
    which model unless the server has one model, or one loaded, that can call
    tools (``automatic_model``). Two lines then name the model in use. A hosted
    service counts as found when its key variable is set or a key is saved for
    it. When nothing is found, the runtimes installed here (on ``search_path``,
    the PATH by default) are named with their start lines, then ``connect`` runs
    (the steps of ``gearfifth connect``) and its result is returned: None when it
    is stopped, which it says in one line. Without it, Gear Fifth says how to get a
    model and returns None, as it does when the input ends at a question.
    """
    environ = os.environ if environ is None else environ
    local = await find_local_servers(candidates, transport=transport)
    hosted = hosted_services(environ, home)
    ready = [*local, *(service for service in hosted if service.key_set or service.key_saved)]
    if not ready:
        installed = find_installed((), search_path)
        for item in installed:
            say(
                f"{_plain(item.label)} is installed here but not running. Start it with: {item.start}"
            )
        if installed:
            say("")
        if connect is not None:
            # The steps of connect name the ways to get a model; stopped, at any step
            # and also with Ctrl-C, they say so in one line, and nothing is added here.
            return await connect()
        for line in nothing_found(installed):
            say(_plain(line))
        return None
    if len(ready) == 1:
        server = ready[0]
        say(f"Found {_plain(server_label(server))}.")
    else:
        question = server_question(local, hosted)
        say(question.text)
        for number, (_, label) in enumerate(question.options, 1):
            say(f"  {number}. {_plain(label)}")
        server = None
        while server is None:
            answer = await ask("Provider [1]: ")
            if answer is None:
                say(STOPPED)
                return None
            server = _server_answer(answer, question, environ, say)
    models = await _list_models(server, say, environ, transport, home)
    model = automatic_model(models)
    if model is None:
        model = await _choose_model(server, ask, say, environ, transport, models=models, home=home)
    saved = None if model is None else await _save(home, server, model, ask, say, environ)
    if saved is None:
        say(STOPPED)
        return None
    chat = " It makes no tool calls, so it can only chat." if model.tools is False else ""
    # Two lines, so that each fits a terminal of 80 columns with the usual model names.
    say(f"Using {_plain(saved.reference)} (saved).{chat}")
    say(CHANGE)
    if model.loading:
        say(f"{_plain(server.label)} is still loading it; the first reply waits until it is ready.")
    elif model.loaded and model.cpu_share:
        share = "all" if model.cpu_share == 100 else f"{model.cpu_share}%"
        say(
            f"{_plain(server.label)} holds {share} of it outside video memory, so replies are slower."
        )
    for note in saved.notes:
        if note != chat_only_note(model.id):
            say(_plain(note))
    return saved


def terminal_ask(reader) -> Ask:
    """Questions on standard output, answers from a ``terminal.InputReader``."""

    from .terminal import TYPED_BEFORE, drop_typed_ahead, interrupt_wakes_the_loop

    async def ask(prompt: str) -> str | None:
        # Lines typed before the question, and the rest of a pasted answer, answer nothing.
        sys.stdout.write((TYPED_BEFORE + "\n" if drop_typed_ahead(reader) else "") + prompt)
        sys.stdout.flush()
        with interrupt_wakes_the_loop():
            line = await reader.line()
        drop_typed_ahead(reader)
        if line is None:
            sys.stdout.write("\n")
        elif line.strip() and not line.strip().strip("\x1b"):
            return None  # Esc and Enter stop, as Ctrl-D does.
        return line

    return ask


def say_line(text: str) -> None:
    print(text, flush=True)
