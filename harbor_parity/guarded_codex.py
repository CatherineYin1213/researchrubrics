"""Harbor Codex with the same pre-run research guard as the direct arm."""
import asyncio
import os

from harbor.agents.installed.codex import Codex
from research_guard import export_guard, install_guard


class GuardedCodex(Codex):
    async def run(self, instruction, environment, context):
        result = await environment._run_docker_compose_command(['ps', '-q', 'main'])
        container = result.stdout.strip()
        if not container or '\n' in container:
            raise RuntimeError('Expected exactly one agent container')
        directory = os.environ['RR_GUARD_DIRECTORY']
        key = await asyncio.to_thread(install_guard, container, directory,
            os.environ['RR_GUARD_URL'], os.environ['OPENAI_BASE_URL'])
        try:
            await super().run(instruction, environment, context)
        finally:
            await asyncio.to_thread(export_guard, directory, key, self.logs_dir)
