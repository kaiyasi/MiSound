"""Persisted stop-write barrier for a deliberate records ownership handoff."""
import asyncio
import uuid
from contextlib import asynccontextmanager


async def finish_before_cancelling(awaitable):
    """Finish a storage transition before propagating caller cancellation."""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.cancelled():
                raise
    if cancelled:
        raise asyncio.CancelledError()
    return result


class RecordsFrozen(RuntimeError):
    pass


class RecordOwnership:
    finish_mutation = staticmethod(finish_before_cancelling)

    def __init__(self, state, save, freeze_id=None):
        if state not in ('ha', 'frozen'):
            raise ValueError('invalid records ownership state')
        if freeze_id is not None:
            if not isinstance(freeze_id, str) or str(uuid.UUID(freeze_id)) != freeze_id or state != 'frozen':
                raise ValueError('invalid records freeze identifier')
        self.freeze_id = freeze_id
        self.state = state
        self._save = save
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def operation(self):
        async with self._lock:
            if self.state != 'ha':
                raise RecordsFrozen('records ownership handoff in progress')
            yield

    async def freeze(self):
        # The lock drains in-flight operations before publishing the barrier.
        async with self._lock:
            async def commit():
                identity = self.freeze_id or str(uuid.uuid4())
                await self._save({'state': 'frozen', 'freeze_id': identity})
                self.state, self.freeze_id = 'frozen', identity
            await finish_before_cancelling(commit())

    async def resume_ha(self):
        # Only call after the replacement writer has been stopped externally.
        async with self._lock:
            async def commit():
                await self._save({'state': 'ha'})
                self.state, self.freeze_id = 'ha', None
            await finish_before_cancelling(commit())

    async def recover(self, freeze_id, operation, *, resume=False):
        """Run a deliberate recovery under the same barrier as every writer.

        A failed import or verification leaves HA frozen. Cancellation waits for
        the complete transition, so no next operation sees a half-finished save.
        """
        async with self._lock:
            if self.state != 'frozen' or self.freeze_id != freeze_id:
                raise ValueError('recovery does not match frozen HA ownership')
            async def commit():
                result = await operation()
                if resume:
                    await self._save({'state': 'ha'})
                    self.state, self.freeze_id = 'ha', None
                return result
            return await finish_before_cancelling(commit())

    @asynccontextmanager
    async def http_operation(self):
        from aiohttp import web
        try:
            async with self.operation():
                yield
        except RecordsFrozen:
            raise web.HTTPServiceUnavailable(text='records ownership handoff in progress') from None

    @asynccontextmanager
    async def snapshot(self):
        from aiohttp import web
        async with self._lock:
            if self.state != 'frozen' or self.freeze_id is None:
                raise web.HTTPConflict(text='records must be frozen before export')
            yield

    async def status(self):
        async with self._lock:
            return {'state': self.state, 'freeze_id': self.freeze_id}


async def register_status_view(hass, ownership):
    from aiohttp import web
    from homeassistant.components.http import HomeAssistantView

    class RecordsOwnership(HomeAssistantView):
        requires_auth = True
        url = '/api/mipod_voice/records/ownership'
        name = 'api:mipod_voice:records:ownership'

        async def get(self, request):
            return web.json_response(await ownership.status(), headers={'Cache-Control': 'no-store'})

    hass.http.register_view(RecordsOwnership)
