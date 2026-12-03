"""Gear Fifth's desktop app: a window onto the same runtime as the terminal.

The app starts ``gearfifth-server`` as a child process through ``BackendClient`` and
speaks the private line protocol, as the other clients do. Every decision about
what is allowed, asked or refused stays in that runtime; the app shows what the
runtime sends and returns the person's answers.

Only ``webapp``, ``qtsupport``, ``notify`` and ``main`` use Qt: ``controller`` decides
what the window shows, ``view_model`` holds it, ``webstate`` turns it into the plain data
the page draws and checks what the page sends back, and ``markdown``, ``text``,
``picker`` (the runtime's model list), ``sessions``, ``inputs`` (history, the
``/`` menu, dropped files) and ``gate`` are their helpers. The page in ``web``
only draws that state and passes on what the person does, so most of the
behaviour is tested without a window.
"""
