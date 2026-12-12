"""Small async response fixture for HTTPX's streaming context manager."""
import json


class ProviderResponse:
    def __init__(self, chunks=(), status_code=200):
        self.chunks = chunks
        self.status_code = status_code
        self.close_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.close_calls += 1

    async def aiter_bytes(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


def make_ollama_response(payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    response = ProviderResponse([body])
    response.content = body
    return response
