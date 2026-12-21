from aihub.providers.chat_stream import ChatStream
import pytest
import json


def test_incomplete_stream_never_runs_a_tool():
    received = []
    stream = ChatStream(lambda text, **kw: received.append(text))
    stream.feed('data: {"choices":[{"delta":{"content":"Olá"}}]}')
    with pytest.raises(RuntimeError):
        stream.finish()
    assert received[-1] == "Olá"


def test_sse_reassembles_split_arguments():
    stream = ChatStream(lambda text, **kw: None)
    for fn in [{"name":"ler", "arguments":'{"x":'}, {"arguments":"1}"}]:
        part = {"index":0, "function":fn}
        stream.feed("data: "+json.dumps({"choices":[{"delta":{"tool_calls":[part]}}]}))
    stream.feed("data: [DONE]")
    fn = stream.finish()["choices"][0]["message"]["tool_calls"][0]["function"]
    assert fn == {"name":"ler", "arguments":'{"x":1}'}
