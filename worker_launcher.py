import sys

import browser_open


def configure_utf8_stdio() -> None:
    for stream, errors in ((sys.stdin, "strict"), (sys.stdout, "strict"), (sys.stderr, "replace")):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors=errors)


if __name__ == "__main__":
    configure_utf8_stdio()
    if sys.argv[1:] == ["--local-web-chat"]:
        import web_chat_worker
        raise SystemExit(web_chat_worker.main())
    if sys.argv[1:] == ["--read-chatgpt-web"]:
        import chatgpt_web_reader
        raise SystemExit(chatgpt_web_reader.main())
    if sys.argv[1:] == ["--submit-chatgpt-web"]:
        import chatgpt_web_reader
        raise SystemExit(chatgpt_web_reader.main_submit())
    if sys.argv[1:2] == ["--browser-open"]:
        raise SystemExit(browser_open.main(sys.argv[2:]))
    if sys.argv[1:2] == ["--shared-terminal"]:
        from shared_terminal_command import main
        raise SystemExit(main(sys.argv[2:]))
    from codex_worker_process import main
    raise SystemExit(main())
