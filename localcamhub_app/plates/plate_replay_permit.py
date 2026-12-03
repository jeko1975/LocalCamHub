# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private in-process historical OCR permit; no runner, worker or archive access."""
import asyncio
import inspect
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass

class PermitClosed(RuntimeError):pass
class PermitBusy(RuntimeError):pass

def _synchronous(value):
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):value.close()
        raise ValueError('Callback OCR sincrona richiesta.')
    return value

@dataclass(eq=False)
class _Ticket:
    kind:str
    task:object
    ready:object

class HistoricalPermit:
    """One event loop, nonpreemptive holder; ordinary FIFO before waiting replay."""
    def __init__(self,max_waiters_per_kind=32):
        if type(max_waiters_per_kind) is not int or not 1<=max_waiters_per_kind<=256:raise ValueError('Limite attese non valido.')
        self.limit=max_waiters_per_kind;self.loop=None;self.active=None;self.closed=False
        self.waiters={'ordinary':deque(),'replay':deque()}
    def _loop(self):
        loop=asyncio.get_running_loop()
        if self.loop is None:self.loop=loop
        if self.loop is not loop:raise RuntimeError('Permesso OCR legato a un altro event loop.')
        return loop
    def _dispatch(self):
        if self.closed or self.active is not None:return
        for kind in ('ordinary','replay'):
            queue=self.waiters[kind]
            while queue:
                ticket=queue.popleft()
                if ticket.ready.cancelled():continue
                self.active=ticket;ticket.ready.set_result(None);return
    def _request(self,kind):
        loop=self._loop();task=asyncio.current_task()
        if not isinstance(kind,str) or kind not in self.waiters:raise ValueError('Classe OCR non valida.')
        if self.closed:raise PermitClosed('Permesso OCR chiuso.')
        if (self.active is not None and self.active.task is task) or any(ticket.task is task for queue in self.waiters.values() for ticket in queue):raise RuntimeError('Permesso OCR non rientrante.')
        queue=self.waiters[kind]
        if len(queue)>=self.limit:raise PermitBusy('Troppe richieste OCR in attesa.')
        ticket=_Ticket(kind,task,loop.create_future());queue.append(ticket);self._dispatch();return ticket
    def _finish(self,ticket):
        # No await: cancellation cannot interrupt release after a grant or body error.
        if self.active is ticket:self.active=None
        else:
            try:self.waiters[ticket.kind].remove(ticket)
            except ValueError:pass
        if not ticket.ready.done():ticket.ready.cancel()
        elif not ticket.ready.cancelled():ticket.ready.exception()
        self._dispatch()
    @asynccontextmanager
    async def hold(self,kind):
        ticket=self._request(kind)
        try:
            await ticket.ready
            yield
        finally:self._finish(ticket)
    @asynccontextmanager
    async def replay_file(self,lease_factory,revalidate):
        """Factory is called only AFTER permit grant and final fail-closed recheck."""
        if not callable(lease_factory) or not callable(revalidate):raise ValueError('Rivalidazione e lease richieste.')
        async with self.hold('replay'):
            if _synchronous(revalidate()) is not True:raise ValueError('Ripasso non piu consentito.')
            with _synchronous(lease_factory()) as path:yield path
    def close(self):
        """Reject queued/new work; do not revoke or overlap an active worker."""
        self._loop();self.closed=True
        for queue in self.waiters.values():
            while queue:
                ticket=queue.popleft()
                if not ticket.ready.done():ticket.ready.set_exception(PermitClosed('Permesso OCR chiuso.'))
    def snapshot(self):
        self._loop()
        return {'active':self.active.kind if self.active else None,'ordinary_waiting':len(self.waiters['ordinary']),'replay_waiting':len(self.waiters['replay']),'closed':self.closed}
