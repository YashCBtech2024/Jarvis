"""Jarvis Desktop: a window onto the same Jarvis the terminal runs.

    bus         event stream with replay (server -> window)
    console     DesktopConsole: the agent's console, reporting as events
    host        one open project: agent (via jarvis.runtime) + project services
    tree        the project on disk, for the explorer and map
    changes     what each task / operation changed, with pre-images for diffs
    fsops       validated, undoable move / rename / mkdir / delete (to trash)
    watcher     changes made outside Jarvis, settled and de-duplicated
    projectmap  dependency, test and impact views from the repository index
    repair      reference repair after a move: preview, approve, apply, check
    terminal    the integrated terminal (user commands, `jarvis ...`)
    server      local HTTP + SSE interface, token-protected, 127.0.0.1 only
    launch      start the backend and open the window
"""
