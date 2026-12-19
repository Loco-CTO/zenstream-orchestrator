from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

INDEXING_DIRECTIVES = "noindex, nofollow, noarchive, nosnippet, noimageindex"


class DeploymentFastAPI(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        # Wrap Starlette's ServerErrorMiddleware as well as the router.
        stack = super().build_middleware_stack()

        async def with_privacy_headers(
            scope: Scope, receive: Receive, send: Send
        ) -> None:
            if scope["type"] != "http":
                await stack(scope, receive, send)
                return

            async def send_response(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = MutableHeaders(scope=message)
                    headers["X-Robots-Tag"] = INDEXING_DIRECTIVES
                    headers["Referrer-Policy"] = "no-referrer"
                await send(message)

            await stack(scope, receive, send_response)

        return with_privacy_headers
