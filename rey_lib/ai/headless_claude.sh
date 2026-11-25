#!/bin/bash
# Rey's launcher for the headless Claude CLI (#1647; recipe ai.llm_containment).
#
# The Claude Agent SDK starts the CLI with the whole parent environment merged in -- the
# Rey runtime's database credentials and secrets included -- and offers no way to replace
# it. rey_lib's AI._run_claude_agent_sdk names this file as the SDK's cli_path, with the
# real CLI in REY_HEADLESS_CLAUDE_CLI. This launcher builds a NEW environment holding only
# the names allowed below, then execs the real CLI: its arguments, standard input, output
# and error, and its exit status are the CLI's own. Nothing is inherited by default, and
# no list of secrets is kept: a name not allowed here never reaches the CLI.
#
# Environment isolation is not filesystem isolation: the CLI still runs as the OS user,
# with that user's file access.
#
# Each allowed name, why the CLI needs it, and the evidence (2026-11-25, #1647):
#   HOME                                 the CLI's config folder and its subscription login
#                                        (Linux: without it, "Not logged in").
#   PATH                                 on macOS the CLI reads its login from the Keychain
#                                        with the `security` tool, invoked by name (read from
#                                        the Mac CLI binary; not verified on the Mac by
#                                        removal). Not needed on Linux. Its value is passed
#                                        through from the runtime unchanged.
#   USER                                 on macOS the Keychain login's account name: without
#                                        it the CLI looks up a placeholder account and is
#                                        "Not logged in" (verified on the Mac 2026-11-25:
#                                        auth status loggedIn true with USER, false without).
#   CLAUDE_CONFIG_DIR                    where the CLI keeps its config and login, when the
#                                        runtime sets it; otherwise the CLI's default.
#   CLAUDE_CODE_ENTRYPOINT,              set by the SDK for its protocol with the CLI.
#   CLAUDE_AGENT_SDK_VERSION,
#   CLAUDE_CODE_SDK_READS_SESSION_STATE

cli="${REY_HEADLESS_CLAUDE_CLI:-}"
if [ -z "$cli" ] || [ ! -x "$cli" ]; then
	echo "headless_claude.sh: REY_HEADLESS_CLAUDE_CLI does not name an executable Claude CLI." >&2
	exit 127
fi

allowed="HOME PATH USER CLAUDE_CONFIG_DIR CLAUDE_CODE_ENTRYPOINT CLAUDE_AGENT_SDK_VERSION CLAUDE_CODE_SDK_READS_SESSION_STATE"
kept=()
for name in $allowed; do
	if [ -n "${!name+set}" ]; then
		kept+=("$name=${!name}")
	fi
done

exec /usr/bin/env -i "${kept[@]}" "$cli" "$@"
