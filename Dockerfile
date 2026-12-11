FROM python:3.12-slim

WORKDIR /app

ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    GRPC_DNS_RESOLVER=native

# Install poetry
RUN pip install --no-cache-dir poetry==1.8.5 && \
    poetry config virtualenvs.create false

# Dependency layer — cached until pyproject.toml / poetry.lock change.
COPY pyproject.toml poetry.lock README.md alembic.ini /app/
# Node.js major version for the agent CLIs and for the code agents run in their
# workspaces. Debian's own nodejs package lags (20 on trixie), too old for repos
# that use newer built-ins such as node:sqlite, so install from NodeSource.
ARG NODE_MAJOR=24
RUN set -e && \
    apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates cmake curl g++ git gnupg make unzip && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /usr/share/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${NODE_MAJOR}.x nodistro main" > /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    # GitHub CLI — the AHS PR tooling (tools/repo_manager.py) shells out to `gh`
    # for `gh pr create`. Without it, coding sessions can commit but never open a
    # PR. Installed from the official apt repo so it tracks the build arch.
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg && \
    chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends gh && \
    poetry install --no-root --without dev --no-interaction --no-ansi --compile && \
    # Floor on the Claude CLI: claude-opus-5-5 (DEFAULT_CLAUDE_CLI_MODEL) needs
    # >= 2.1.280; older builds 400 with "does not support this model".
    npm install -g "@anthropic-ai/claude-code@>=2.1.280" @openai/codex && \
    # Poetry itself has no runtime role; drop it (and its now-orphaned deps,
    # notably the keyring 24.x it pins which clashes with the project's
    # keyring 25.x and makes `pip check` further down fail).
    pip uninstall -y poetry poetry-core poetry-plugin-export && \
    apt-get purge -y --auto-remove cmake g++ make && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* ~/.cache /root/.cache /tmp/* /var/tmp/* && \
    find /usr/local/lib/python3.12/site-packages -type d -name "tests" -exec rm -rf {} + 2>/dev/null || true

# Authenticate HTTPS `git push` using GH_TOKEN, which the AHS PR tooling sets
# per-user at push time (tools/repo_manager.py). Plain git ignores GH_TOKEN and
# would otherwise fail TTY-less pushes with "could not read Username for
# 'https://github.com'". The `-n "$GH_TOKEN"` guard keeps the helper inert when
# GH_TOKEN is unset (e.g. VMs that run `gh auth setup-git` to manage creds).
RUN git config --system credential.https://github.com.helper \
    '!f() { test "$1" = get && test -n "$GH_TOKEN" && printf "username=x-access-token\npassword=%s\n" "$GH_TOKEN"; }; f'

# Optional headless browser for agents (Playwright MCP + Chromium, ~700 MB).
# Off by default; build with ``--build-arg INSTALL_BROWSER=true`` (compose:
# ``AHS_INSTALL_BROWSER=true`` in the env file). The same arg turns the feature
# on at runtime via AHS_BROWSER_ENABLED, which a deployment can still override.
# Chromium lives under /opt so the bwrap sandbox (which ro-binds /opt) sees it.
ARG INSTALL_BROWSER=false
ARG PLAYWRIGHT_MCP_VERSION=0.0.84
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    AHS_BROWSER_ENABLED=${INSTALL_BROWSER}
RUN if [ "$INSTALL_BROWSER" = "true" ]; then \
        set -e && \
        npm install -g "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" && \
        # Use the playwright bundled with @playwright/mcp so the browser
        # revision matches what the MCP server expects. ``--with-deps`` apt-installs
        # Chromium's shared libraries.
        node "$(npm root -g)/@playwright/mcp/node_modules/playwright/cli.js" install --with-deps chromium && \
        # Make that same Playwright requireable by agent-written scripts and repo
        # test suites (``NODE_PATH=$(npm root -g)``, ``require('playwright')``).
        ln -s "@playwright/mcp/node_modules/playwright" "$(npm root -g)/playwright" && \
        chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH" && \
        apt-get clean && rm -rf /var/lib/apt/lists/* /root/.npm /tmp/*; \
    fi

# Application code + data. ``.env`` is injected at runtime (docker-compose
# ``env_file:`` / systemd ``EnvironmentFile=``) — never bake it into the image.
COPY ./ypl/ /app/ypl/
COPY ./scripts/ /app/scripts/
COPY ./data/ /app/data/
# Skills are registered as MCP resources by ypl/mcp_server/mcp_tools.py
COPY ./.agents/skills/ /app/.agents/skills/

# Sub-app: artifact-viewer.  Path B (mono-image) — install into the same
# system Python.  Bare-metal VMs keep their separate .venv (see
# apps/artifact-viewer/README.md).  ``pip check`` runs at the end to catch
# any unsatisfied dep / version conflict between the main Poetry env and
# the sub-app's pyproject.
COPY ./apps/artifact-viewer/ /app/apps/artifact-viewer/
RUN pip install --no-cache-dir -e /app/apps/artifact-viewer/ && \
    pip check

RUN python -m compileall /app/ypl /app/apps -q -f && \
    python -c "import ypl; print('Package installed successfully')" && \
    python -c "import artifact_viewer; print('Artifact viewer installed successfully')"

# Make every entrypoint shell script executable so operators can point
# SCRIPT_TO_RUN at whichever one they want without chmod-ing by hand.
RUN find /app/ypl /app/apps -type f -name "*entrypoint.sh" -exec chmod +x {} +

EXPOSE 8090 8095

# Default: the monolith (AHS + SAG + MCP in one process). Override
# SCRIPT_TO_RUN (e.g. to streamlit_server_entrypoint.sh or
# apps/artifact-viewer/entrypoint.sh) for other services.
ENV SCRIPT_TO_RUN=/app/ypl/mono_server/entrypoint.sh

# Shell form so the env var is expanded at container start.
ENTRYPOINT exec $SCRIPT_TO_RUN
