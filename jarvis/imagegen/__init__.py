"""Local image generation (stable-diffusion.cpp), separate from code generation."""

from .backend import (  # noqa: F401
    DEFAULT_NEGATIVE, GenRequest, GenResult, ImageGenCancelled, ImageGenError, ImageServer,
    find_models, find_runtime, get_server, pick_model, shutdown, status,
)
