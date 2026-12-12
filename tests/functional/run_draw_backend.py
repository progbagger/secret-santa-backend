import os
from random import Random

import uvicorn

from secret_santa_backend.web.app import create_app

if __name__ == "__main__":
    uvicorn.run(
        create_app(draw_randbelow=Random(42).randrange),
        host=os.environ["BACKEND_HOST"],
        port=int(os.environ["BACKEND_PORT"]),
    )
