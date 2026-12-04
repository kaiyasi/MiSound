"""HA-authenticated ledger UI and limited, separately authenticated voice endpoint."""
import asyncio
from contextlib import AsyncExitStack
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from .ledger_store import LedgerStore

async def async_register_ledger(hass,base,ownership=None):
    store=await hass.async_add_executor_job(LedgerStore,hass.config.path('mipod-ledger.sqlite3'))
    async def execute(data,source):
        try:
            async with AsyncExitStack() as stack:
                if ownership is not None:
                    await stack.enter_async_context(ownership.http_operation())
                job = hass.async_add_executor_job(store.execute,data,source)
                # Client cancellation must not release the handoff barrier while
                # the SQLite executor is still writing.
                cancelled = False
                while True:
                    try:
                        result = await asyncio.shield(job)
                        break
                    except asyncio.CancelledError:
                        cancelled = True
                        if job.cancelled():
                            raise
                if cancelled:
                    raise asyncio.CancelledError()
                return result
        except (ValueError,TypeError,KeyError)as e:raise web.HTTPBadRequest(text=str(e))from None
    class LedgerView(HomeAssistantView):
        url='/api/mipod_voice/ledger';name='api:mipod_voice:ledger';requires_auth=True
        async def get(self,request):return web.json_response(await execute({'action':'list',**{k:request.query[k]for k in ('start','end','month','q','kind','category','source','payment_method','offset','limit')if k in request.query}},'ha'))
        async def post(self,request):
            if request.content_length is None or request.content_length>8192:raise web.HTTPBadRequest()
            result=await execute(await request.json(),'ha');hass.bus.async_fire('mipod_ledger_updated');return web.json_response(result)
    class Voice(base):
        url='/api/mipod_voice/ledger/voice';name='api:mipod_voice:ledger:voice'
        async def post(self,request):
            if not self.permitted(request):raise web.HTTPUnauthorized()
            if request.content_length is None or request.content_length>8192:raise web.HTTPBadRequest()
            data=await request.json()
            if not isinstance(data,dict)or data.get('action')not in ('draft','confirm','cancel','list','summary'):raise web.HTTPBadRequest()
            result=await execute(data,'voice');hass.bus.async_fire('mipod_ledger_updated');return web.json_response(result)
    class Export(HomeAssistantView):
        url='/api/mipod_voice/ledger/export';name='api:mipod_voice:ledger:export';requires_auth=True
        async def get(self,request):return web.Response(body=await hass.async_add_executor_job(store.csv_export),content_type='text/csv',charset='utf-8',headers={'Content-Disposition':'attachment; filename="mipod-ledger.csv"'})
    class Backup(HomeAssistantView):
        url='/api/mipod_voice/ledger/backup';name='api:mipod_voice:ledger:backup';requires_auth=True
        async def get(self,request):return web.Response(body=await hass.async_add_executor_job(store.backup_bytes),content_type='application/vnd.sqlite3',headers={'Content-Disposition':'attachment; filename="mipod-ledger.sqlite3"'})
    class HandoffSnapshot(HomeAssistantView):
        url='/api/mipod_voice/ledger/snapshot';name='api:mipod_voice:ledger:snapshot';requires_auth=True
        async def get(self,request):
            if ownership is None:raise web.HTTPServiceUnavailable(text='ownership barrier unavailable')
            async with ownership.snapshot():
                body = await ownership.finish_mutation(hass.async_add_executor_job(store.backup_bytes))
                return web.Response(body=body,content_type='application/vnd.sqlite3',headers={'Cache-Control':'no-store'})
    hass.http.register_view(HandoffSnapshot)
    hass.http.register_view(Backup)
    hass.http.register_view(LedgerView);hass.http.register_view(Voice);hass.http.register_view(Export)
    return store
