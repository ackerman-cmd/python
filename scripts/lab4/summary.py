import argparse
import asyncio
import json
import os
from uuid import UUID

from school_lab.adapters.database import PostgresJobs


async def read(job_id: UUID | None) -> None:
    store = PostgresJobs.connect(os.environ["LAB3_DATABASE_URL"])
    try:
        result = await store.summary() if job_id is None else await store.history(job_id)
        print(json.dumps(result, default=str, ensure_ascii=False, indent=2))
    finally:
        await store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сводка заданий или история попыток одного job")
    parser.add_argument("--job", type=UUID)
    asyncio.run(read(parser.parse_args().job))
