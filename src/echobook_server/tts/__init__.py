"""Audiobook generation: text to speech through OpenAI-compatible endpoints (ARCHITECTURE §2.10).

A library: the job queue runs it. See ``engine.AudiobookGenerator`` for how a job drives it.
"""

from echobook_server.tts.client import (
    OpenAISpeechClient,
    SpeechClient,
    SpeechRequest,
    TTSError,
    TTSRequestError,
)
from echobook_server.tts.engine import (
    ALIGNMENT_FILE,
    AudiobookGenerator,
    BookMetadata,
    BookResult,
    ChapterResult,
    GenerationOptions,
    Progress,
    ProgressCallback,
    Segment,
    VoiceSettings,
)
from echobook_server.tts.estimate import Estimate, estimate
from echobook_server.tts.ffmpeg import FFmpeg, FFmpegError, FFmpegNotFoundError
from echobook_server.tts.text import Chapter, Chunk, normalize, prepare_chapter, split_into_chunks

__all__ = [
    "ALIGNMENT_FILE",
    "AudiobookGenerator",
    "BookMetadata",
    "BookResult",
    "Chapter",
    "ChapterResult",
    "Chunk",
    "Estimate",
    "FFmpeg",
    "FFmpegError",
    "FFmpegNotFoundError",
    "GenerationOptions",
    "OpenAISpeechClient",
    "Progress",
    "ProgressCallback",
    "Segment",
    "SpeechClient",
    "SpeechRequest",
    "TTSError",
    "TTSRequestError",
    "VoiceSettings",
    "estimate",
    "normalize",
    "prepare_chapter",
    "split_into_chunks",
]
