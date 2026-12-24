import os
from pathlib import Path

# --- Project Paths ---
# The absolute path to the 'dashboard' folder
BASE_DIR = Path(__file__).resolve().parent.parent

# The path where the SQLite database will be stored
DB_PATH = BASE_DIR / "bahai_works.db"

# --- Source Directories ---
# The crawler will look recursively into these folders
SOURCE_DIRECTORIES = [
    Path("/home/sarah/Desktop/Projects/Bahai.works/German/1.Incoming/"),
    Path("/home/sarah/Desktop/Projects/Bahai.works/English/1.Donated/"),
    Path("/home/sarah/Desktop/Projects/Bahai.works/English/3.Miscbahai/1.incoming/"),
]

# --- File Filtering ---
# Extensions we care about. 
# We ignore .txt or .doc for now if you only want scanned sources (PDF/Images).
VALID_EXTENSIONS = {".pdf"}

# --- Media Transcription Studio (bahai.media <-> bahai.works) ---
TRANSCRIPTION_GEMINI_MODEL = os.getenv("TRANSCRIPTION_GEMINI_MODEL", "gemini-transcribe-1").strip() or "gemini-transcribe-1"
TRANSCRIPTION_CHUNK_DURATION_SEC = max(120, min(840, int(os.getenv("TRANSCRIPTION_CHUNK_DURATION_SEC", "600"))))
TRANSCRIPTION_MAX_MEDIA_BYTES = max(10_000_000, int(os.getenv("TRANSCRIPTION_MAX_MEDIA_BYTES", str(1500 * 1024 * 1024))))
TRANSCRIPTION_MAX_DURATION_SEC = max(300, int(os.getenv("TRANSCRIPTION_MAX_DURATION_SEC", str(4 * 3600))))
TRANSCRIPTION_TMP_DIR = Path(os.getenv("TRANSCRIPTION_TMP_DIR", str(BASE_DIR / "transcription_tmp")))
TRANSCRIPTION_MODEL_PRICING = {
    "gemini-transcribe-1": {
        "input": 1.25 / 1_000_000,
        "output": 7.50 / 1_000_000,
    },
}
