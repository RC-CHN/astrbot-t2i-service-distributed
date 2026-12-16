import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

    import uvicorn

    port = os.getenv("PORT", 8999)

    uvicorn.run("t2i_service.api:app", host="0.0.0.0", port=int(port))
