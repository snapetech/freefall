"""A model that reads text only cannot plan from pictures of the screen, and
the task says so in plain words.

Many popular models take no images, above all small local ones. The server
refuses the first picture, each in its own words. The person read those, or
for OpenRouter to pick a model the server has, although it has this one.
Offline: the servers' own words in made-up replies.
"""

import asyncio

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.base import ProviderError, next_step
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from test_model_blip_retry import run

SAYS = "This model cannot see your screen: it reads text only. Pick a model that takes images."
REFUSALS = {
    "OpenRouter": (404, "No endpoints found that support image input"),
    "OpenAI": (400, "Invalid content type. image_url is only supported by certain models."),
    "a gateway": (400, "image_url is not supported for this model."),
    "DeepSeek": (
        400,
        "Failed to deserialize the JSON body into the target type: messages[1]: unknown variant `image_url`, "
        "expected `text` at line 1 column 4242",
    ),
    "Ollama": (500, "this model is missing data required for image input"),
    "llama.cpp": (
        500,
        "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj",
    ),
    "vLLM": (400, "At most 0 image(s) may be provided in one request."),
    "vLLM, older": (400, "some-org/some-model is not a multimodal model"),
    # The words in LM Studio's own window (lmstudio-bug-tracker #362); its API was not seen.
    "LM Studio": (400, "Model does not support images. Please use a model that does."),
    "another gateway": (400, "Image inputs are not supported by this model"),
}


def refused(status, message):
    """What the adapter raises for this reply."""

    def handler(request):
        return httpx.Response(status, json={"error": {"message": message, "code": status}})

    async def go():
        base = "https://models.example.com/v1"
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        _http._clients[base] = (asyncio.get_running_loop(), c)
        try:
            async for _ in OpenAICompatibleProvider("some-model", "made-up", base).stream([]):
                pass
        except ProviderError as exc:
            return exc
        finally:
            await c.aclose()
            _http._clients.pop(base, None)

    return asyncio.run(go())


@pytest.mark.parametrize("name", REFUSALS)
def test_the_person_reads_why_and_what_to_do(name):
    exc = refused(*REFUSALS[name])
    result, *_ = run(exc, exc)
    assert result.status == "error" and result.error.startswith(SAYS), result.error
    assert "Pick a model the server has" not in str(exc)


def test_another_missing_model_still_says_where_the_name_is_set():
    exc = refused(404, "model 'some-model' not found, try pulling it first")
    assert "Pick a model the server has" in str(exc) and next_step(exc) is None


@pytest.mark.parametrize(
    "message",
    [
        "image too large: at most 20 images",
        "At most 10 image(s) may be provided in one request.",
        "Unsupported image format",
        "Could not process image",
        "This endpoint does not support images larger than 20 MB",
        "This model does not support images in GIF format",
    ],
)
def test_a_model_that_takes_images_is_not_called_blind(message):
    assert next_step(refused(400, message)) is None


def test_only_the_servers_words_count():
    assert next_step(ValueError("image input is not supported")) is None
