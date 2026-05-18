"""Allow `python -m desktop_agent ...` invocation."""

from .cli import main

raise SystemExit(main())
