"""Run separately on the storage server with FastAPI and Uvicorn.

Set PHOTO_PUSH_DIR to the allowed storage root, then run from the project root:
uvicorn api.photo_receiver:app --host <server-lan-ip> --port 8080
"""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import Body, FastAPI, HTTPException


app = FastAPI(title="Photo receiver")


@app.put("/api/v1/photos/{filename}")
def save_photo(filename: str, directory: str, photo: bytes = Body(..., media_type="image/jpeg")):
    if not filename.endswith(".jpg") or any(c in filename for c in ("/", "\\", ":", "\x00")):
        raise HTTPException(400, "Invalid photo filename")
    if not photo.startswith(b"\xff\xd8\xff") or not photo.endswith(b"\xff\xd9"):
        raise HTTPException(400, "Invalid JPEG")

    # Only the receiver can set the storage root. The sender can select a subdirectory.
    root = Path(os.getenv("PHOTO_PUSH_DIR") or "/data/photos").resolve()
    folder = (root / directory).resolve()
    if not folder.is_relative_to(root):
        raise HTTPException(403, "Directory outside photo storage")

    folder.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=folder, delete=False)
    try:
        with temp:
            temp.write(photo)
        os.replace(temp.name, folder / filename)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return {"saved": True, "filename": filename}
