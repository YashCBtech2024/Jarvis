

# -- KV cache quantisation ------------------------------------------------

def test_the_server_command_has_no_cache_flags_by_default(tmp_path):
    """Default stays f16: quantising the cache costs fidelity, so it is opt-in."""
    from jarvis.providers.llamacpp import LlamaCppProvider
    model = tmp_path / "m.gguf"
    model.write_bytes(b"GGUF")
    server = tmp_path / "llama-server.exe"
    server.write_bytes(b"x")
    p = LlamaCppProvider(model_path=model, server_path=server, n_ctx=8192)
    assert p.cache_type is None


def test_a_quantised_cache_is_passed_to_the_server(tmp_path):
    from jarvis.providers.llamacpp import LlamaCppProvider
    model = tmp_path / "m.gguf"
    model.write_bytes(b"GGUF")
    server = tmp_path / "llama-server.exe"
    server.write_bytes(b"x")
    p = LlamaCppProvider(model_path=model, server_path=server, n_ctx=32768,
                         cache_type="q8_0")
    assert p.cache_type == "q8_0"


def test_local_prompt_count_uses_the_rendered_template_and_model_tokenizer():
    from jarvis.providers.openai_compat import OpenAICompatProvider

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class FakeSession:
        def __init__(self):
            self.calls = []

        def post(self, url, **kwargs):
            self.calls.append((url, kwargs["json"]))
            if url.endswith("/apply-template"):
                return Response({"prompt": "<|im_start|>user\nhello<|im_end|>"})
            return Response({"tokens": [1, 2, 3, 4, 5]})

    provider = OpenAICompatProvider("http://127.0.0.1:8123/v1", "local-model")
    fake = FakeSession()
    provider._session = fake
    messages = [{"role": "user", "content": "hello"}]
    tools = [{"type": "function", "function": {"name": "read_file"}}]

    assert provider.count_prompt_tokens(messages, tools) == 5
    assert fake.calls[0][0] == "http://127.0.0.1:8123/apply-template"
    assert fake.calls[0][1]["tools"] == tools
    assert fake.calls[1][0] == "http://127.0.0.1:8123/tokenize"
    assert fake.calls[1][1]["parse_special"] is True


def test_local_prompt_count_falls_back_when_server_lacks_tokenize():
    from requests import ConnectionError
    from jarvis.providers.openai_compat import OpenAICompatProvider

    class OfflineSession:
        def post(self, *args, **kwargs):
            raise ConnectionError("endpoint unavailable")

    provider = OpenAICompatProvider("http://127.0.0.1:8123/v1")
    provider._session = OfflineSession()
    assert provider.count_prompt_tokens([{"role": "user", "content": "hi"}]) is None


def test_local_prompt_count_rejects_empty_tokenizer_result():
    from jarvis.providers.openai_compat import OpenAICompatProvider

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"prompt": "rendered"} if not hasattr(self, "tokenize") else {"tokens": []}

    class FakeSession:
        def post(self, url, **kwargs):
            response = Response()
            if url.endswith("/tokenize"):
                response.tokenize = True
            return response

    provider = OpenAICompatProvider("http://127.0.0.1:8123/v1")
    provider._session = FakeSession()

    assert provider.count_prompt_tokens([{"role": "user", "content": "hello"}]) is None
