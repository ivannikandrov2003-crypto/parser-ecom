"""Request progress for the single, serial Telegram publication worker."""

from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import TraceConfig


def error_chain(error):
    # Exception messages can contain bot tokens, proxy credentials and request URLs.
    causes = []
    while error is not None and len(causes) < 8:
        causes.append(type(error).__name__)
        error = error.__cause__ or error.__context__
    return " -> ".join(causes)


class ProxySession(AiohttpSession):
    started = False
    needs_check = True

    async def create_session(self):
        session = await super().create_session()
        if session is not getattr(self, "_traced_session", None):
            trace = TraceConfig()
            trace.on_request_start.append(self.request_start)
            trace.on_request_headers_sent.append(self.headers_sent)
            trace.freeze()
            session.trace_configs.append(trace)
            self._traced_session = session
        return session

    async def request_start(self, session, context, params):
        self.started = False

    async def headers_sent(self, session, context, params):
        # A disconnect from here onward does not prove that the post failed.
        self.started = True
