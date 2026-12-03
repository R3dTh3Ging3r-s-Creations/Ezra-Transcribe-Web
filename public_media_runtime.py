"""Configuration for the standalone web worker's local media runtime."""
from dataclasses import dataclass
from pathlib import Path
import subprocess


@dataclass(frozen=True)
class MediaRuntime:
    ffmpeg: Path
    ffprobe: Path
    whisper: Path
    model: Path
    sandbox: Path
    gpu: str
    max_duration: int = 7200
    disk_reserve: int = 256 * (2**20)
    whisper_timeout: int = 14400


def gpu_idle(config):
    """Do not start inference while a CUDA compute process is present."""
    check = subprocess.run(["/usr/bin/nvidia-smi", "-i", config.gpu,
                            "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
                           capture_output=True, timeout=5, check=True)
    return check.stdout.strip() in (b"", b"No running processes found")
