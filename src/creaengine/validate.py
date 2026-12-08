"""Compatibility import: media validation now lives in `creaengine.video.media`."""
from .validation import Validation
from .video.media import (EXT_MIME, RASTER, decode_audio, decode_raster, inspect_file, parse_size,
                          validate_artifact, video_size)

__all__ = ["EXT_MIME", "RASTER", "Validation", "decode_audio", "decode_raster", "inspect_file",
           "parse_size", "validate_artifact", "video_size"]
