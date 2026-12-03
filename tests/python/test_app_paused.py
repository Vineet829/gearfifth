"""While a task is paused the conversation says so, and not that it waits for the model."""

from test_app_controller import App


def event(app, name, **fields):
    app.client.receive({"event": {"type": name, **fields}})
    app.loop.run()
    return app.view.status.waiting


def test_the_conversation_says_that_the_task_is_paused():
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    app.type("go")
    assert app.view.status.waiting.startswith("Waiting for the model")
    assert event(app, "task_held", by="you").startswith("Paused · ")
    assert not app.view.status.waiting_long
    # One step, and the next hold; then it goes on.
    assert event(app, "task_resumed", how="one_step").startswith("Waiting for the model")
    assert event(app, "task_held", by="step").startswith("Paused · ")
    assert event(app, "task_resumed", how="go_on").startswith("Waiting for the model")
    # A pause never outlives its task.
    event(app, "task_held", by="you")
    event(app, "turn_ended", stop="cancelled")
    assert not app.view.status.waiting.startswith("Paused")
