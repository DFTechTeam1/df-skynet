MAX_SEND_BYTES = 3_000_000  # a bigger image is sent to the provider as a smaller copy (its base64 limit is 5 MiB)
"""Compare with the stored `size`. Base64 adds a third, so a 3.9 MB file is already the provider's 5 MiB limit."""
QUALITY = 75
TEMP_DIR_NAME = "temp-compressed"
COMPRESSIBLE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
"""Anything else (gif, avif, video...) keeps its udin URL."""
MAX_PARALLEL_COMPRESSIONS = 2
DOWNLOAD_TIMEOUT_SECONDS = 60

SWEEP_MIN_AGE_SECONDS = 3600
"""Leftovers of a worker that died mid-request. Files younger than this may still be in use."""
SWEEP_BATCH_SIZE = 500
SWEEP_NEXT_BATCH_DELAY = 5
