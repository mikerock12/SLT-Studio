"""Reconstrói respostas de chat em SSE sem executar ferramentas incompletas."""
import json


class ChatStream:
    def __init__(self, on_partial):
        self.on_partial = on_partial
        # Opcional: recebe cada pedaço que o modelo produziu, para contar o andamento real.
        self.tick = getattr(on_partial, "tick", None) or (lambda kind: None)
        self.text = ""
        self.reasoning = ""
        self.tools = {}
        self.usage = {}
        self.done = False
        self.error = False

    def feed(self, line):
        if not line.startswith("data:"):
            return
        data = line[5:].strip()
        if data == "[DONE]":
            self.done = True
            return
        try:
            event = json.loads(data)
            if event.get("error"):
                raise ValueError()
            if event.get("usage"):
                self.usage = event["usage"]
            for choice in event.get("choices", []):
                if choice.get("index", 0) != 0:
                    continue
                if choice.get("finish_reason") in ("length", "content_filter", "error"):
                    self.error = True
                delta = choice.get("delta") or {}
                if delta.get("reasoning") or delta.get("reasoning_content"):
                    self.tick("reasoning")
                    self.reasoning += delta.get("reasoning") or delta.get("reasoning_content")
                if delta.get("content"):
                    self.text += delta["content"]
                    self.tick("content")
                    self.on_partial(self.text)
                if delta.get("tool_calls"):
                    self.tick("tool")
                for i, part in enumerate(delta.get("tool_calls") or []):
                    tool = self.tools.setdefault(part.get("index", i), {
                        "type": "function", "id": "", "function": {"name": "", "arguments": ""}})
                    tool["id"] = part.get("id") or tool["id"]
                    for key in ("name", "arguments"):
                        tool["function"][key] += (part.get("function") or {}).get(key) or ""
        except Exception:
            self.error = True
            raise

    def finish(self):
        if self.text:
            self.on_partial(self.text, force=True)
        if self.error or not self.done or not (self.text or self.tools):
            raise RuntimeError("A resposta foi interrompida antes do fim.")
        for tool in self.tools.values():
            fn = tool["function"]
            if not fn["name"] or not isinstance(json.loads(fn["arguments"]), dict):
                raise ValueError("Chamada de ferramenta incompleta.")
        msg = {"role": "assistant", "content": self.text, "tool_calls": list(self.tools.values())}
        if self.reasoning:
            msg["reasoning"] = self.reasoning
        return {"choices": [{"message": msg}], "usage": self.usage}


def streaming_body(body):
    """Pede também o total real de tokens no último evento."""
    return {**body, "stream": True, "stream_options": {"include_usage": True}}


async def stream_chat(client, url, body, headers, on_partial, cancelled):
    stream = ChatStream(on_partial)
    async with client.stream("POST", url, json=streaming_body(body), headers=headers) as resp:
        if resp.status_code != 200 or "text/event-stream" not in resp.headers.get("content-type", ""):
            await resp.aread()
            return resp.status_code, resp.json()
        try:
            async for line in resp.aiter_lines():
                if cancelled and cancelled():
                    return 499, {}
                stream.feed(line)
        finally:
            if not stream.done and stream.text:
                on_partial(stream.text, force=True)
    return 200, stream.finish()
