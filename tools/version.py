"""Single source of truth for the Call-Anything version.

Every entry point (the MCP server, the harness, the seeder, the validator,
the replay verifier) reports this. It used to be a literal string in one
file and nothing anywhere else, so `--version` did not exist and a release
could not be checked from the tools themselves.
"""

__version__ = "0.2.0"
