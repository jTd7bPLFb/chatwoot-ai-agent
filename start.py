"""Launcher: reads /opt/chatwoot-bot/.env (or $BOT_ENV) and starts the app.

Loading is done here, before uvicorn imports bot, so `bot.py` sees real values
even when started straight from a shell without sourcing anything.
"""
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
env_path = pathlib.Path(os.getenv("BOT_ENV", HERE / ".env"))


def _load_env(path: pathlib.Path) -> int:
    """Minimal .env loader: KEY=VALUE, optional quotes, # comments, blank lines.

    Inline comments are stripped (KEY=1  # note), except inside a quoted value.
    """
    if not path.is_file():
        return 0
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" not in s:
            continue
        key, val = s.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        else:
            # strip an inline comment: only when preceded by whitespace, so a
            # value like "abc#def" survives (we key values don't contain '#')
            for marker in (" #", "\t#"):
                idx = val.find(marker)
                if idx != -1:
                    val = val[:idx].rstrip()
        if key and key not in os.environ:
            os.environ[key] = val
            n += 1
    return n


loaded = _load_env(env_path)
print(f"chatwoot-bot: loaded {loaded} vars from {env_path}", file=sys.stderr)

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("bot:app", host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8099")))
